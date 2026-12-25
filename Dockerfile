FROM python:3.15-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.12.15 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock config.example.yaml ./
COPY src/ src/
# The stylesheet: the Tailwind standalone CLI (one binary, pinned and checked
# by sha256 in the script) compiles static/src/app.css. Built here so neither
# the CLI nor curl reaches the final image, and before `pip install` so the
# wheel carries the result.
COPY scripts/build-css.sh scripts/build-css.sh
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && TAILWIND_CACHE=/tmp/tailwind sh scripts/build-css.sh \
    && rm -rf /tmp/tailwind
# --prefix keeps the install apart from the base image, so the final stage
# copies it without naming the Python minor version (a 3.14 path broke the
# 3.15 bump). Dependencies come from uv.lock with hashes; the project itself
# installs with --no-deps so nothing unpinned enters the image.
RUN uv export --locked --no-dev --no-emit-project -o /tmp/requirements.txt \
    && pip install --no-cache-dir --require-hashes --prefix=/install -r /tmp/requirements.txt \
    && pip install --no-cache-dir --no-deps --prefix=/install . \
    && rm -f /tmp/requirements.txt

FROM python:3.15-slim

# --only-upgrade ca-certificates: the base image's 20250419 still trusts the
# compromised eMudhra intermediates; trixie-security distrusts them.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libxml2 libxslt1.1 \
    && apt-get install -y --only-upgrade ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /install /usr/local
COPY --from=builder /app/src /app/src
COPY alembic.ini /app/alembic.ini
COPY config.example.yaml /app/config.example.yaml
COPY alembic/ /app/alembic/

WORKDIR /app
ENV PYTHONPATH=/app/src
ENV PYTHONUNBUFFERED=1
ENV CONFIG_PATH=/data/config.yaml

VOLUME ["/data/sessions", "/data/torrents"]
EXPOSE 4850

CMD ["python", "-m", "vettarr"]
