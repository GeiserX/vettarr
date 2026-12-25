<p align="center">
  <img src="https://raw.githubusercontent.com/GeiserX/vettarr/main/docs/images/banner.svg" alt="vettarr banner" width="900">
</p>

<h1 align="center">vettarr</h1>

<p align="center">
  <a href="https://github.com/GeiserX/vettarr/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--or--later-blue?style=flat-square" alt="License: AGPL-3.0-or-later"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-%3E%3D3.12-blue?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+"></a>
  <a href="https://owndata.club/projects/jellyfin/"><img src="https://owndata.club/assets/badge/member.svg" alt="Member of OwnDataClub"></a>
</p>

<p align="center"><strong>Your rules decide which Seerr requests get approved.</strong></p>

Someone at home asks for a film in Seerr. vettarr looks it up and checks it against the rules you wrote: the age rating in your country, genres, keywords, and whether you already have it. Then it approves the request, declines it, or asks you first. It always shows the reason. The kids' accounts can have stricter rules. vettarr can also check the films and series already in your Jellyfin library, and it changes nothing there.

It does not hide titles in Seerr or Jellyfin. It decides what gets approved. For what each person can watch, use Jellyfin's own parental controls.

<table>
  <tr>
    <td><img src="https://raw.githubusercontent.com/GeiserX/vettarr/main/docs/images/ui/item-1280-dark.png" alt="An item: the verdict, every reason tagged by the rule that gave it, and the releases found"></td>
    <td><img src="https://raw.githubusercontent.com/GeiserX/vettarr/main/docs/images/ui/policy-1280-dark.png" alt="The Policy page: rules as sentences, with a preview of what a change would do"></td>
  </tr>
  <tr>
    <td><img src="https://raw.githubusercontent.com/GeiserX/vettarr/main/docs/images/ui/inbox-1280-dark.png" alt="The Inbox: items grouped by what they need, with the policy's verdict on each"></td>
    <td><img src="https://raw.githubusercontent.com/GeiserX/vettarr/main/docs/images/ui/stats-1280-dark.png" alt="Stats: decisions per day and the reasons behind them"></td>
  </tr>
</table>

## Try it with invented data

You need Docker with Compose. No account, no key and no config:

```sh
curl -O https://raw.githubusercontent.com/GeiserX/vettarr/main/docker-compose.demo.yml
docker compose -f docker-compose.demo.yml up
```

Open http://localhost:4850. The screenshots above show the same data. The demo runs the web UI alone: nothing starts by itself and nothing is downloaded. Each start puts the invented data and settings back.

## What it does

- **Decides by rules you write.** A rule checks one thing or combines several. It can read the age rating by country, genre, keyword, size, resolution, seeders, book subject, IMDb parents-guide severity and more. Each rule says what a hit does: approve, hold for you, or reject.
- **Has other rules for other people.** A scope gives some Seerr accounts, or some sources, a stricter or looser policy.
- **Shows its reasons.** Every decision keeps the rules that made it. Shadow mode decides and records without acting, so you can watch it before you trust it. The Policy page shows what a change would have done to the last 200 items before you save it.
- **Checks what you already have.** `vettarr library-check` compares your Jellyfin library with the same rules.
- **Works from a phone.** The web UI has an Inbox, a one-at-a-time Review with keys and swipes, Policy, Setup and Stats, in light and dark. A Telegram bot can send you each item that needs you, with the same actions.

**Other ways in.** Send the bot a link to IMDb or TMDB, a plain title, a magnet or a `.torrent`. vettarr can also follow a Telegram group, and it can decide the audiobooks asked for in AudioBookRequest. Films, series, books, audiobooks, comics and magazines each have their own mode.

**Where it goes.** A Seerr or AudioBookRequest request is approved or declined there. Anything else goes to Radarr, Sonarr, Seerr or qBittorrent. For qBittorrent, vettarr adds the exact torrent of the post, or the first search result that is the title it checked.

## Quick start

You need Docker with Compose.

```sh
git clone https://github.com/GeiserX/vettarr.git && cd vettarr
mkdir -p data && cp config.example.yaml data/config.yaml
printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 16)" > .env
docker compose up -d
```

Compose downloads the released image. `docker compose up -d --build` builds it from your checkout instead, under the same name. `docker compose pull` brings the released one back.

Open http://localhost:4850. The example config starts the web UI, the policy in shadow mode, and the IMDb guide (asked only once `tmdb` is on), and nothing else: no source reads anything and nothing downloads until you turn it on. The database starts empty; the app creates its schema on the first start.

Then edit `data/config.yaml`:

1. Set a password: `docker compose run --rm app vettarr web hash-password`, put the line it prints in `.env` as `WEB_PASSWORD_HASH=...`, and uncomment `web.auth` in the file.
2. Add a source, the integrations you run (Prowlarr, qBittorrent, Radarr, Sonarr, Seerr, AudioBookRequest, TMDB) and where each media type goes (`deliver`).
3. Check it: `docker compose run --rm app vettarr config check /data/config.yaml` validates the file and lists what would start.
4. Apply it: `docker compose up -d --force-recreate app`. Use this rather than `docker compose restart`, which keeps the container's old environment and never reads the new `.env` line.

The compose file publishes the UI on this machine only, because the example config has no password. To open it to your network, set the password first (step 1), then change the port line in `docker-compose.yml` to `"4850:4850"` and run `docker compose up -d`.

Secrets stay in the environment: any value in the file can be `${VAR}`, read at start from the container's environment (the compose file passes `.env`). `dry_run: true` turns every outside write into a recorded "would have", which is a safe way to try a new setup on real posts.

[docs/CONFIG.md](https://github.com/GeiserX/vettarr/blob/main/docs/CONFIG.md) is the full reference for `config.yaml`. [docs/DEV.md](https://github.com/GeiserX/vettarr/blob/main/docs/DEV.md) covers running the web UI with demo data, the browser checks and the screenshots.

### Rules for Seerr requests

This is a whole `data/config.yaml`. Everybody's requests are checked. The two kids' accounts get stricter rules: a film rated PG-13 or a series rated TV-14 waits for you, and one rated R, TV-MA or higher is declined. For the kids, a title with no US rating waits for you too; for everybody else it is approved.

```yaml
sources:
  - {key: requests, kind: seerr}
integrations:
  seerr: {url: http://seerr:5055, api_key: "${SEERR_API_KEY}"}
  tmdb: {api_key: "${TMDB_API_KEY}"}
  jellyfin: {url: http://jellyfin:8096, api_key: "${JELLYFIN_API_KEY}"}   # for library-check
web: {auth: {password_hash: "${WEB_PASSWORD_HASH}"}}
policy:
  auto_approve: shadow        # decides and records, does nothing in Seerr; then: on
  types:
    movie: {mode: rules, when_data_missing: review}
    series: {mode: rules, when_data_missing: review}
  rules:
    - {id: adults-only, check: certification, any_of: [US:NC-17, US:X], on_hit: reject}
  scopes:
    - id: kids
      when: {check: sender, any_of: [17, 23]}   # the kids' user ids in Seerr
      rules:
        - {id: kids-no, check: certification, at_least: US:R, on_hit: reject}        # and TV-MA
        - {id: kids-ask, check: certification, at_least: US:PG-13, on_hit: review}   # and TV-14
```

1. Put `SEERR_API_KEY` (Seerr: Settings, General), `TMDB_API_KEY`, `JELLYFIN_API_KEY` and `WEB_PASSWORD_HASH` in `.env`. Leave the `jellyfin` line out if you do not use it. Replace the two `http://` addresses with ones the vettarr container can reach, such as `http://my-server:5055`, and `17, 23` with your kids' user ids: the number at the end of the address of their page in Seerr.
   `config check` warns that books, comics, magazines and music have no rule. That is expected here: only films and series come from Seerr.
2. In Seerr, take the Auto-Approve permissions away from the accounts vettarr should decide for. Seerr approves their requests at once otherwise, and vettarr never sees them.
3. Read the decisions for a few days. Then change `shadow` to `on`.

vettarr reads Seerr's pending requests every five minutes. A webhook makes it immediate: [Seerr requests](https://github.com/GeiserX/vettarr/blob/main/docs/CONFIG.md#seerr-requests).

### Check the library you already have

```sh
docker compose run --rm app vettarr library-check --scope kids
```

It puts each film and series in one group: refused, ask you, could not be checked, or clear. It only reads. Without `--scope` it uses the rules for everybody. [What it checks](https://github.com/GeiserX/vettarr/blob/main/docs/CONFIG.md#library-check).

### The IMDb parents guide

The IMDb signals (`imdb.violence`, `imdb.nudity`, `imdb.profanity`, `imdb.frightening`, `imdb.alcohol`) come from IMDb's undocumented website API. IMDb's terms forbid automated access without its consent. Use them on a private, single-user instance only, at your own risk; they can stop working without notice. vettarr never proxies or redistributes IMDb data. A severity voted by fewer than `min_votes` people counts as missing. TMDB certifications by country are the licensed alternative, and the example config ships a rule on them.

## What it does not do

- **No hiding of titles.** A child still sees them in Seerr. A request for one is what gets stopped.
- **No check on titles added in Radarr or Sonarr themselves.** vettarr decides what comes through it.
- **No download client but qBittorrent.** For Transmission, Deluge or anything else, deliver through Radarr, Sonarr or Seerr and let them hand the download over.
- **No writes to a Jellyfin or Plex library.** Jellyfin is read only, to tell whether you already have a title and to check the ones you have.
- **No public tracker presets.** The example config has commented templates per tracker software (xbtit, NexusPHP, UNIT3D), never per tracker. Some trackers forbid automation, including thanking uploaders and keeping a session alive; both are off unless you turn them on. Read your tracker's rules first.
- **No Telegram account management.** A userbot source logs in as your account. Telegram may limit accounts that automate too much.

## Other tools for this

- **[Redirecterr](https://github.com/varthe/Redirecterr)** filters Seerr requests by rating, keyword and user from one small container with no database, and routes them to several Radarr or Sonarr servers. Choose it when you need routing and no review page.
- **[SeerrNG](https://github.com/snapetech-org/seerrng)** is a fork of Seerr with rating limits per account that also hides titles. Choose it when the kids should not see them at all.
- **vettarr** sits beside the Seerr you have. It adds the third answer, "ask me", keeps the reason for every decision, can run in shadow mode first, and checks the library with the same rules.

## Commands

```text
vettarr                              run everything the config switches on
vettarr config check [path]          validate a config and list what would start
vettarr config import-env [-o path]  print a config made from the environment variables of an older setup, or write it to path
vettarr config example               print config.example.yaml
vettarr web hash-password            print the line for web.auth.password_hash
vettarr web serve                    run the web UI alone
vettarr rerun                        re-decide what the policy held only for a setting
vettarr library-check                print which titles already in Jellyfin your rules would stop
vettarr demo-seed [--serve]          fill an empty database with fake items; --serve shows them
```

`media-triage`, the command's old name, still runs the same program and says it has been renamed.

### Database and upgrades

Postgres 17 (the compose file runs one). The schema is managed with Alembic and upgraded on every start; migrations only add columns and tables. `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB` come from the environment and default to `localhost`, `5432` and `vettarr`.

A setup that predates `config.yaml` and ran from environment variables alone still starts, in a degraded mode that says so in its log: `vettarr config import-env -o config.yaml` writes the file to move it to.

## Contributing

See [CONTRIBUTING.md](https://github.com/GeiserX/vettarr/blob/main/CONTRIBUTING.md). Tests: `python scripts/run_tests.py`.

## Useful tools & discounts

If you want somewhere for approved downloads to land, or a server for vettarr and your download stack, these fit well with vettarr:

- **[RapidSeedbox](https://members.rapidseedbox.com/aff.php?aff=2342)** — a managed seedbox with qBittorrent and Jellyfin/Plex streaming, as a delivery target for the downloads vettarr approves.
- **[Hostinger VPS](https://www.hostinger.com/vps-hosting?REFERRALCODE=ZETQINFOOMAB)** — a Linux VPS for vettarr, its Postgres and your download stack; up to 20% off your first 12+ month plan (code `ZETQINFOOMAB`).
- **[CashPilot](https://github.com/GeiserX/CashPilot)** — another project by the same author: a self-hosted dashboard that puts idle homelab hardware to work.
- More tools and discounts across GeiserX projects: **[geiserx.github.io/referrals](https://geiserx.github.io/referrals/)**.

<sub>Some links above may be affiliate links — if you use them, the author may earn a small commission at no extra cost to you, which helps keep this project maintained. Direct support: [GitHub Sponsors](https://github.com/sponsors/geiserx) · [Buy Me a Coffee](https://www.buymeacoffee.com/geiser).</sub>

## Licence

vettarr is free software: you can redistribute it and modify it under the terms of the GNU Affero General Public License as published by the Free Software Foundation, version 3 or any later version. If you run a modified copy as a network service, its users are entitled to its source.
