#!/usr/bin/env bash
# Start the app as the README's quick start does, and check that it answers.
#
#   scripts/smoke.sh --build       # builds the image first
#   scripts/smoke.sh --no-build    # the image docker-compose.yml names is there
#
# An image can build and still not start, or start without its stylesheet or
# its migrations. Run it in a folder with docker-compose.yml and
# config.example.yaml: it writes .env, data/ and postgres/ there.
set -euo pipefail

mkdir -p data && cp config.example.yaml data/config.yaml
[ -f .env ] || printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 16)" > .env

# Compose would download a missing image, and the check would pass on that one.
if [ "$1" = --no-build ]; then
  image=$(docker compose config --images | grep /vettarr:)
  docker image inspect "$image" > /dev/null
fi
docker compose up -d "$1"

# Up to 60 seconds, then / and the stylesheet must both answer 200.
status() { curl -s -m 5 -o /dev/null -w '%{http_code}' "http://127.0.0.1:4850$1" || true; }
SECONDS=0
until [ "$(status /)" = 200 ] || [ "$SECONDS" -ge 60 ]; do sleep 1; done
for path in / /static/app.css; do
  code=$(status "$path")
  echo "$path $code"
  [ "$code" = 200 ]
done

# An image without alembic/ logs a warning and starts all the same.
revision=$(docker compose exec -T app alembic current) || true
echo "$revision"
grep -q '(head)' <<< "$revision"
