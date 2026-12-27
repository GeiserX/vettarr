# config.yaml

**Schema frozen 2026-10-11.** From here on the schema only grows: new optional fields and new blocks are fine, renaming or removing a field or changing its meaning is not. Every later milestone builds against this file.

One file, `config.yaml`, says everything the app does: where posts come from, how they are read, which trackers and services it talks to, where approved items go, and the policy that decides. The models are in [`schema.py`](../src/vettarr/config/schema.py), the policy signals in [`signals.py`](../src/vettarr/config/signals.py), and a commented starting point in [`config.example.yaml`](../config.example.yaml).

Status: the app boots from this file. At start it loads `CONFIG_PATH` when that file exists. When it does not, it builds the same config in memory from the environment variables, through the mapping `config import-env` uses, and writes nothing. One log line says which source it used (`Config: /data/config.yaml` or `Config: environment, no config file`), never a value. Without the file, a warning before that names the path it looked for (`No config file at /data/config.yaml: booting from the environment variables`), so a boot that then stops on a missing variable still says which file it did not find.

**An environment boot is not the setup a deployment had before `config.yaml`.** What used to live in code lives only in the file now, and the environment carries none of it: the card format (labels, type headers, media words, ignored hosts), tracker link patterns, download-client categories and save paths, the [release words](#release_words) of any language but English, and the keyword, genre and subject lists. With no file the app reads every post as a scene release name. A card post lands in `parse_failed`, and no message is ignored for being a note, because no format lists any [`media_words`](#formats). Every download is added with no category and no save path, so it lands in the download client's default folder. A tracker named by `TRACKER_N_*` becomes a provider with `thank` and `keep_alive` off. The environment has no variable that turns them on, so the app thanks no uploader and keeps no session alive until a file says so. Languages, subtitles and whole seasons are read with the English release words only. A post that names them in another language's words reads as naming none, so a rule on `audio_language`, `subtitles` or `season_complete` sees missing data where the release before read a value. `Temporada 2` is still read as a season. A tracker with only `TRACKER_N_URL` takes its session from Prowlarr, has no link pattern and no direct search, and so is never contacted. The policy is the public default, not the one the deployment decided with: the four rules of `config.example.yaml`, with the switch, the type list, the vote threshold and the wait from the environment. It has no keyword, genre or subject rule and no certification rule for the operator's own country. So a film that only one of those held for review is approved, and a book type on `AUTO_APPROVE_TYPES`, which only subject rules ever checked, has no rule left and is held for a person. TMDB is asked in `es-ES`, as before. The start logs this as a warning right after the `Config:` line. Before moving a running deployment to this version, write its `config.yaml` (`config import-env` starts one), add those blocks, and boot from the file.

- An invalid file stops the start: its anchored errors on stderr, exit code 1.
- With no file, a variable the app has always needed (`TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_PHONE`, `TELEGRAM_GROUP_ID`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_OWNER_ID`, `TMDB_API_KEY`, `PROWLARR_URL`, `PROWLARR_API_KEY`, `QBITTORRENT_URL`) stops it with `Missing required environment variable: NAME`, as before.
- The userbot, the bot and the web UI start as [What starts](#what-starts) says; the scheduler always runs. Each start is logged with its reason.
- A component that fails stops the app. When the userbot, the bot, the web UI, the scheduler or the download worker raises, or ends while nobody asked for a stop, the log names it and says why, the others get 30 seconds to stop their own way, and the process exits with code 1, so a restart policy acts. A stop by signal exits 0. Give the container a restart policy and a stop timeout longer than those 30 seconds: Docker's default of 10 kills the app in the middle of its stop. The repo's `docker-compose.yml` sets `restart: unless-stopped` and `stop_grace_period: 40s`.
- An empty database gets its schema at the first start. A database an older release built is migrated; one a newer release migrated is used as it is.
- An item that was read and not decided yet when the app stopped is decided after the next start. An item whose processing fails is tried again after 10 seconds, 1 minute and 3 minutes; after that it is held for review with the reason. An error never undoes a decision that was written, and a person's rejection in the meantime stands.
- Sources are read as [`sources`](#sources) says: every `userbot` source's chat, with its `backfill`; every `bot` source's chat (`drop_pending_updates` is off while one exists, so messages sent while the app was down still arrive); `allowed_senders`; `on_download` and `on_reject` on the item's own chat; `notify_on_review`; every `seerr` source's pending requests, by its webhook and its poll ([Seerr requests](#seerr-requests)); every `abreq` source's requests, the same way ([AudioBookRequest requests](#audiobookrequest-requests)). The bot answers every id in `telegram.reviewers`, and an update with no sender (a channel post, an anonymous admin) only where `allowed_senders` is `anyone`, never for a command or a button. A bot source with `delete` where the bot is not an admin allowed to delete leaves the post and logs that once. Rows written before sources existed have no source and belong to the source on their chat, or else to the first `userbot` source.
- The app's modules read the config through `settings` in [`env.py`](../src/vettarr/config/env.py), a view over [`runtime.get_config()`](../src/vettarr/config/runtime.py), resolved on first use. Until later work reads the blocks directly, the app sees the file through the fields it had before, so a provider's `key` is the tracker's name. The `policy` block is read whole by the policy engine ([How a decision is made](#how-a-decision-is-made)).

## The rules of the file

- **A component starts only when its block exists.** No `web:` block, no web UI. No source of kind `userbot`, no Telethon session. An integration block is on unless it says `enabled: false`. With an empty file the app opens its database, reads nothing and decides nothing. `config check` lists what would start.
- **Unknown keys are errors.** A typo (`bnid:` for `bind:`) stops the load with the line number, instead of being ignored.
- **`${VAR}` in any string is read from the environment at load.** Use it for every secret. A variable that is not set, or is empty, is an error naming the variable and the line; the message never carries a value, and no validation message echoes a value either. `$${` writes a literal `${`. In a block with `enabled: false`, every setting that holds a `${VAR}` is dropped before validation, so a disabled integration can reference a variable that does not exist yet. `enabled` may itself be `${VAR}`; it is read first, so `enabled: ${TMDB_ON}` with `TMDB_ON=false` needs none of the block's other variables.
- **Secrets are never printed.** Secret fields are `SecretStr`: a printed or dumped config shows `**********`. In the log, every handler masks the value of each secret field as `***`, and anything shaped like a Telegram bot token whether or not it is in the file, because a library can name the token it was refused with. A secret is recognised as written, as a URL encodes it, and as JSON or a Python `repr` escapes it; in any other encoding, base64 for one, it is not. A secret shorter than four characters is not masked, and one of four or five characters is masked wherever those characters appear, inside an ordinary word or a number too.
- **Every error is anchored**: `config.yaml:12: providers[0].links[1].pattern: pattern does not compile: ...`. For a missing field the line is its parent block's.
- **YAML 1.2.** `on`, `off`, `yes` and `no` are strings, not booleans. Fields that take a boolean accept them anyway, and `auto_approve` accepts `true`/`false` as `on`/`off`.

## Where the file lives, and who may write it

| Variable | Default | Meaning |
|---|---|---|
| `CONFIG_PATH` | `config.yaml` (working directory); the image sets `/data/config.yaml` | The file the app boots from, and the one `load()` and `config check` read. |
| `CONFIG_READONLY` | unset | `1`, `true`, `yes` or `on`: every writer refuses (`ConfigReadOnly`). Use it when the file is managed in git and deployed; the UI then shows the config as managed by file. |
| `DRY_RUN` | unset | `1`, `true`, `yes` or `on`: [`dry_run`](#dry_run) is on, whatever the file says. |

The web UI's Policy and Setup pages write the file through the same writer: validated first, `config.yaml.bak` kept, comments and `${VAR}` references left as they were. The pages take no new `${VAR}`: write it in the file. They also refuse to move an integration to another scheme, host or port with its stored secret: enter the secret again, or clear it. When the secret comes from a `${VAR}`, move the integration in the file. The app reads the file once, at start, so a change saved there takes effect at the next restart, and the pages say so until then. Under `CONFIG_READONLY`, with no file (an environment boot), or with a file that does not load, the two pages show the config and change nothing. A secret is never shown: a page says whether one is set, and which `${VAR}` it comes from when the file names one. One thing those pages write is not the config file and works under `CONFIG_READONLY` too: a provider's cookie file, from a pasted browser export. Under [`dry_run`](#dry_run) that write is refused.

These stay environment variables and are not in the file: `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `LOG_LEVEL`, `TZ`.

## Commands

```
vettarr config check [path]      # validate, list what would start, print warnings
vettarr config import-env [-o path]   # today's environment variables -> config.yaml
vettarr config example           # print config.example.yaml
```

`python -m vettarr.config ...` runs the same commands. Neither needs an environment variable for `example`, nor for `check` unless the file references one.

- `check` exits 0 when valid, 1 when not (errors on stderr, one per line), 2 on bad usage. Warnings are things that are valid but probably unintended: a rule reading TMDB data with `tmdb` off, a type in mode `rules` that no rule applies to (not while `auto_approve` is `off`), a rule that points at an empty list, a rating or a resolution that can never match, a rule that reviews or rejects placed after an `approve` rule for the same type in the same list, a web UI with no auth, a source limited to reviewers with no reviewers, a seerr source that can take no request (`integrations.tmdb` off, or `allowed_senders: reviewers`), a `webhook_secret` with no `web` block to serve the webhook, more than one seerr source, more than one abreq source, a keep-alive whose jitter is not below its interval, an empty `deliver` while the download client, Radarr or Sonarr is on, a `deliver` that leaves media types out, a delivery to Radarr or Sonarr with no `root_folder` or `quality_profile`, `google_books` on without an `api_key`. The two `deliver` warnings are also logged when the app starts.
- `import-env` reads `TELEGRAM_*`, `TMDB_API_KEY`, `PROWLARR_*`, `QBITTORRENT_*`, `TRACKER_N_*`, `AUTO_APPROVE_*`, `MIN_GUIDE_VOTES`, `GOOGLE_BOOKS_API_KEY`, `WEB_PORT` and `SESSION_DIR`. Secrets become `${VAR}` references, never values; so does a URL that carries a password, a query string or a fragment, since any of those can hold a token. A tracker `username` is written as a value. With `-o` it writes through the writer (refused under `CONFIG_READONLY`, validated first, `.bak` kept); without it, it prints. What lived in code rather than in the environment is not imported, and the file says where it goes: the card format, tracker link patterns, qBittorrent categories and save paths, keyword, genre and subject lists, and the release words, written as their English defaults. Each tracker's `thank` and `keep_alive` are written with `enabled: false` and UNIT3D's path, ready to turn on.
- The policy `import-env` writes is the public default (the four rules in `config.example.yaml`), with the type modes and thresholds from the environment. Those rules read films and series only, so a book type the environment allowed is written in mode `rules` with no rule that applies to it, and is held for a person until the file gives it one. With a `TMDB_API_KEY`, `integrations.tmdb.language` is written as `es-ES`, the language the app asked TMDB in before the setting existed.

### `library-check`

```
vettarr library-check [--scope NAME] [--type movie|series] [--with-guide] [--json]
```

Checks the films and series already in Jellyfin against the [`policy`](#policy), prints the result and exits. It needs `integrations.jellyfin` and `integrations.tmdb`. It only reads: it sends Jellyfin nothing but GET, and it writes to no database and no file. The app does not have to run.

| Option | What it does |
|---|---|
| `--scope NAME` | Checks against this [scope](#scopes), by its `id` or its `name`. Without it, the base policy. |
| `--type` | Only films (`movie`) or only `series`. |
| `--with-guide` | Reads the IMDb parents guide too, for each title with an IMDb id and a rule that reads it. That is one title every two seconds at most. Without it, a rule on an `imdb.*` signal is not checked, and a title that only lacks the guide is clear so far, not clear. |
| `--json` | Prints only JSON on stdout. |

Each title that a rule can check is read from TMDB by the id Jellyfin has for it, and every title lands in one group. The number of titles in each is the first line and the last.

1. **Would be refused.** A `reject` rule hits.
2. **Would be asked about.** A `review` rule hits, the type's mode is `never`, or no rule applies to the type.
3. **Could not be checked.** Jellyfin has no TMDB id for it, the id is another title's, TMDB did not answer, or a rule lacks its data. A type in mode `always` is here too, because no rule is checked for it.
4. **Clear so far.** Only the parents guide is missing, and `--with-guide` was not given.
5. **Clear.** Every rule that can be checked here had its data, and none hit.

Missing data is read more strictly than in a [decision](#how-a-decision-is-made). `when_missing: approve` clears nothing here. Nor does an empty list, or a title with no rating in any country that an `any_of` rule names.

Only `review` and `reject` rules are checked, and only when every condition is a title signal or an `imdb.*` signal. The other rules are named once as "not checked here": size, seeders, sender, `in_library` and so on. `approve` rules are among them, so a title that one of them would let through can still be listed.

A title with no rating in Jellyfin is marked, because a rating limit there may not hide it.

The id can be wrong, and then TMDB answers for another title. So the title and the year have to match the record, by the same check a post has to pass: titles that are nearly the same, and years at most one apart. When Jellyfin has no year, the titles have to be equal. Jellyfin's title or its original title may match TMDB's title or its original title, so a translated library is fine. If none matches, set `integrations.tmdb.language` to the language of the library. When a title that matches is written in another way at TMDB, both are printed.

The exit code is 0 when every title was looked at, whatever was found. It is 1 when Jellyfin or TMDB is not configured, when a lookup got no answer, when the run stopped halfway (`stopped after N of M`), or when the output was cut short (`| head`). Three lookups in a row with no answer stop it. The library is read in one request. If that fails, or the list is not as long as Jellyfin says, no title is checked. It is 2 for an option or a scope that does not exist.

## The Python API

```python
from vettarr.config.loader import load, check, read_document, ConfigError
from vettarr.config.writer import write_document, ConfigReadOnly
from vettarr.config.components import components

cfg = load()                         # CONFIG_PATH; raises ConfigError (.errors: list[str])
cfg, warnings = check("config.yaml")
doc = read_document("config.yaml")   # round-trip document: comments, order, ${VAR} kept
doc["web"]["port"] = 8080
write_document("config.yaml", doc)   # refuses under CONFIG_READONLY; validates; writes config.yaml.bak first
```

The writer works on the round-trip document, never on a loaded `Config`, so it can never write the value a `${VAR}` stands for. A write that would not validate is refused before anything touches disk. The new file replaces the old one atomically and keeps its permissions.

## Blocks

### `dry_run`

A top-level switch, not a block: `dry_run: true`. Default `false`.

With it on, nothing outside this database is changed, whoever asks: the policy, the worker, a person clicking Approve or Reject in the web UI or the bot. `auto_approve: shadow` stops only the policy's own actions; `dry_run` stops every write. It is meant for a preview that runs beside a live instance against the same services and a copy of its database.

Every write to the outside world is not sent, and becomes a `would_have` event for the item, whose payload carries `dry_run: true`, the target, the action, and the method and path of an HTTP call; never a secret, a cookie or a message's text:

- the download client: adds (magnet, `.torrent`, link), deletes, and the `.torrent` it would fetch from an indexer link;
- Radarr, Sonarr, Seerr and AudioBookRequest: every POST, PUT and DELETE (adds, monitoring changes, searches, requests, approve, decline, withdraw, auto-download, delete);
- Telegram, through the userbot and the bot: sending (review cards, `notify_on_review` pushes, failed deliveries, replies), editing, deleting, reacting, answering a button;
- a tracker: the thank, the keep-alive visit, any request with a body (a login), the cookie file the session would save, and a `.torrent` fetched from it (`download.php`, a post's linked torrent). That fetch is read-only HTTP, but a private tracker counts it as a download. The item gets the reason `dry run: torrent not fetched`, the file signals (`file_count`, `file_extensions`) that need it read as unavailable for that reason, and a release only the tracker's own search found is not added;
- the Setup page's cookie upload, which writes nothing;
- the `notify` POST.

Reads stay real: the messages of the Telegram sources, the Prowlarr search, TMDB, the IMDb guide, Google Books, Jellyfin, the GET routes of Radarr, Sonarr, Seerr and AudioBookRequest, the session check and the search pages of a tracker. The config file stays writable from the UI as `CONFIG_READONLY` says: that file is the instance's own.

The item still moves as if the write had happened: approved, delivered by would-have, and completed at the next download check (a delivery a dry run made reports its files at once). An item whose torrent has to come from a tracker stops there instead, as an error or with No release. Every page shows a `dry run` badge in the header, every toast carries one, approving says "Would have queued ... for download", and Activity and the item's history list each would-have as "Dry run: Radarr: POST /api/v3/movie, not sent". Shadow agreement on Stats counts the policy's would-haves only.

`DRY_RUN=1` (or `true`, `yes`, `on`) in the environment turns it on whatever the file says, an environment boot included; it cannot turn it off. `config check` lists it first among what would start, as `dry run: nothing outside this database is changed`, and the start logs it as a warning.

### `telegram`

Needed by `userbot` and `bot` sources.

| Field | Type | Default | Notes |
|---|---|---|---|
| `api_id` | int | none | From my.telegram.org. Usually `${TELEGRAM_API_ID}`. |
| `api_hash` | secret | none | |
| `phone` | secret | none | Only asked for when the userbot session has to log in again. |
| `session_path` | string | `/data/sessions/vettarr` | Telethon session file, without `.session`. |
| `bot_token` | secret | none | From @BotFather. Its presence starts the bot. |
| `reviewers` | list of int | `[]` | Telegram user ids allowed to approve, reject and use the bot. |

### `sources`

A list. Each entry is one place posts come from.

| Field | Type | Default | Notes |
|---|---|---|---|
| `key` | key | required | 1 to 64 lowercase letters, digits, `-` and `_`, the first a letter or a digit. Unique. Every other `key` in this file, and the `id` of a rule or a scope, is written the same way. |
| `kind` | `userbot` \| `bot` \| `seerr` \| `abreq` | required | |
| `chat` | int \| `@username` \| `private` | required for userbot and bot | `private` (bot only) means direct messages to the bot. A quoted number is read as a number. A seerr or abreq source has no chat. |
| `backfill` | `off` \| `since_last` \| `full` | userbot `since_last`, others `off` | Only a userbot can read history. `since_last` reads what came after the last message ingested from that chat (everything, on a first run); `full` re-reads from the first message at every start, at the cost of one database query for each message that is already an item. |
| `formats` | list of format keys | `[]` = every profile, in file order | |
| `allowed_senders` | `reviewers` \| `anyone` \| list of user ids | bot `reviewers`, others `anyone` | For a seerr source the ids are Seerr user ids. An abreq source takes `anyone` only: its requesters are usernames. |
| `direct_adds` | `reviewers` \| `anyone` \| `off` | userbot and bot `reviewers`, seerr and abreq `off` | Whose own torrent (a `.torrent` attachment, a magnet) is downloaded as it is. See [Direct adds](#direct-adds). |
| `on_download` | `delete` \| `react` \| `none` | `none` | What happens to the post when the download client confirms the torrent or Radarr, Sonarr or Seerr has the files. A seerr or abreq source must use `none`. |
| `on_reject` | `delete` \| `react` \| `none` | `none` | Same, on reject. The web UI and the bot answer a rejection with what was done to the post. |
| `notify_on_review` | bool | `false` | Push each item held for review to the reviewers. |
| `poll_minutes` | int ≥ 1 | seerr and abreq `5` | Seerr and AudioBookRequest only: how often the requests are polled besides the webhook. |
| `webhook_secret` | secret | none | Seerr and AudioBookRequest only: what their webhook sends as its `Authorization` header. At least 16 characters of plain ASCII, with no space at either end and not starting with `Bearer `; use `${VAR}`. Without it the source has no webhook route, and the poll alone reads it. See [Seerr requests](#seerr-requests) and [AudioBookRequest requests](#audiobookrequest-requests). |

Cross-checks: a userbot source needs `telegram.api_id` and `telegram.api_hash`; a bot source needs `telegram.bot_token`; a seerr source needs `integrations.seerr`; an abreq source needs `integrations.abreq`; every name in `formats` must exist. `poll_minutes` and `webhook_secret` on a source of another kind are errors.

#### What a source reads

Every message of a userbot or bot source that `allowed_senders` lets in is read as the first of these it fits:

| The message | What becomes of it |
|---|---|
| A `.torrent` attachment, up to 20 MB | An item named by the torrent's name. A [direct add](#direct-adds) when `direct_adds` allows its sender. A file that is not a torrent is not read. One Telegram does not hand over is not replaced by its caption: the userbot tries the message again, and the bot asks for the file again in a private chat. One too large to check (over 1,500,000 entries, or a name over 4,096 characters) is held for review, with the reason, and the policy never decides it. So is one a post links to (a rule that rejects without reading the files still can), when the link is all there is or a rule asks for its files. When not even the name of a linked one can be read, there is no title to approve: send the title and its year on their own, without the link, or reject the item. An `approve` rule that hits before that rule still approves, as it does for any file. |
| A `magnet:` link anywhere in the text | An item named by the magnet's display name (`dn`). A direct add when `direct_adds` allows its sender. |
| A post one of the source's formats reads | Stored as written, and the parser reads it. |
| A link to IMDb, TMDB or TVDB | TMDB names the title and the type. This needs [`integrations.tmdb`](#integrations). Without it the parser reads the message. An id in the link is kept: every content check reads that record and never searches by name, so no other title of the same name is judged. A TVDB address with a name in place of an id is a title search. When TMDB does not answer, see [Links that got no answer](#links-that-got-no-answer). |
| A link a provider's [`links`](#providers) pattern reads | The app fetches the linked `.torrent` with the provider's session, and its name is the title. When the tracker does not hand it over, see [Links that got no answer](#links-that-got-no-answer). |
| One short line with no link, at most 8 words and 120 characters | Looked up on TMDB as a title. TMDB must know a film or a series by exactly that name, and within a year of the year written. In a group the line needs a year (`Some Film 2024`). In the bot's private chat every short line is looked up, so `Yes` typed there asks for a title called *Yes*. |
| Anything else | Stored as written. The parser reads it, and it lands in `parse_failed` or is ignored as a note. |

A message with no text and no `.torrent`, or one that is only an Instagram link, is not an item.

<a id="links-that-got-no-answer"></a>**Links that got no answer.** A link the app reads can fail for a moment: TMDB limits the rate or is down, or the provider's session is. The message then becomes an item in `parse_failed` that says so. `/reparse` in the bot resolves the link again. An id TMDB does not know, and a link nothing reads, are not kept this way.

Before it downloads or looks up anything, the app asks its database whether the message is already an item. Reading a history again therefore sends nothing to TMDB or to a tracker for the messages already read.

**Forwards.** A forwarded channel post stands for the original. When the original is already an item, read by another source or forwarded before, the forward is not a second one. A forward belongs to whoever forwarded it. That is the sender `allowed_senders`, `direct_adds` and the `sender` signal see.

**New messages and history.** The userbot takes new messages from the moment the app starts. Each waits until the app has read the history of its own chat, and the app ingests a chat's messages one at a time, in order. It tries a message it cannot read three times, a minute apart, then logs it and skips it. One bad message does not stop the history read or the app.

**Photos.** The app keeps a post's photo in `/data/photos` for the review card and the web UI.

**Basic groups.** In a basic group (not a supergroup) the userbot and the bot number messages differently. Read a basic group through one source only, a userbot source or a bot source. Supergroups and channels have one numbering and can be read by both.

#### Direct adds

A `.torrent` attachment or a magnet is the one case where the download does not come from the operator's own indexers and trackers. The policy judges the name the sender gave the torrent, and the download client receives whatever that torrent holds. `direct_adds` says whose torrents the app takes that way:

- `reviewers` (the default): one sent by an id in [`telegram.reviewers`](#telegram).
- `anyone`: one sent by any sender the source lets in.
- `off`: none.

From anyone else the message is still an item, under the same name, and the app searches for it like any post. An item with no recorded sender (a channel post, an anonymous admin, a row from before the sender was stored) counts only under `anyone`.

Nothing reaches the download client before the item is approved, by the policy or by a person. The bot's review card says when approving will add the post's own torrent instead of a search result.

Only the download client takes a torrent as it is. For a type [`deliver`](#deliver) sends to Radarr, Sonarr or Seerr, the item is delivered by its title and the post's own torrent is not used: see [Direct adds and linked torrents](#direct-adds-and-linked-torrents).

A `.torrent` waits in `/data/torrents/<item id>.torrent` until the item is added or a person rejects it, and the app then removes it. The app keeps the file only for a sender `direct_adds` allows, and keeps it after a policy rejection, which a person can overrule. Mount `/data/torrents` as a volume. When the file is gone, the app searches for the item instead, unless [a file rule read it](#file-rules). The file rules (`file_count`, `file_extensions`) read that file. A magnet names a torrent without listing its files, so those two signals are missing for a magnet.

#### Seerr requests

Seerr has users who ask and admins who approve, and no rule that approves. A source of kind `seerr` makes the app the one who decides. Each request that waits for approval in Seerr becomes an item, the [policy](#policy) decides it like any other item, and the app carries the decision out in Seerr.

```yaml
sources:
  - key: requests
    kind: seerr
    webhook_secret: ${SEERR_WEBHOOK_SECRET}
    poll_minutes: 5
integrations:
  seerr: {url: http://seerr:5055, api_key: ${SEERR_API_KEY}}
  tmdb: {api_key: ${TMDB_API_KEY}}
```

**Which requests reach it.** Only a request Seerr creates as pending. Seerr approves a request at once when its user has an Auto-Approve permission or Manage Requests, and that request never waits for anyone. So take the Auto-Approve permissions away from the users whose requests the policy should decide. `allowed_senders` narrows it further. A list of Seerr user ids takes only those users' requests and leaves the rest pending for a person in Seerr. `reviewers` names Telegram users, so it takes nothing, and `config check` warns. A request the app made itself for [`deliver: seerr`](#deliver), which it asks as `integrations.seerr.user_id`, is not taken, because its own item already waits on it. Give `user_id` a Seerr user of its own.

**The API key.** `integrations.seerr.api_key` is Seerr's own key (Settings, General, API Key). Seerr treats a call with it as its admin, who has Manage Requests, the permission that approving and declining need. The app reads the pending list, and approves and declines, with the key alone. It still creates the requests of `deliver: seerr` as `user_id`, sent as `X-API-User`.

**What to paste in Seerr.** Settings, Notifications, Webhook:

| Seerr's field | Value |
|---|---|
| Webhook URL | `https://<the app's address>/hooks/seerr/<source key>`, so `/hooks/seerr/requests` for the source above |
| Authorization Header | The value of `webhook_secret`, as it is. `Bearer <secret>` works too. |
| JSON Payload | The template below. Seerr's default template works unchanged as well. |
| Notification Types | Request Pending Approval. Add Request Available, Request Declined and Request Processing Failed, and the item follows its request at once instead of at the next check. |

```json
{
  "notification_type": "{{notification_type}}",
  "request_id": "{{request_id}}"
}
```

The app reads two things from the body. One is the notification type. The other is the request's id, at the top as above or under `request.request_id`, where Seerr's default template puts it. Everything else it reads from Seerr's API by that id: the title's TMDB id, the seasons, whether the request is 4K, and who asked. The webhook has no variable for the requester's id, which the `sender` signals need. Reading the request back also means a call can only point at a request that really is pending in Seerr.

The route is outside the login, because Seerr has no session to show. `webhook_secret` is what lets a call in, and the app compares it in constant time against the `Authorization` header. A wrong or missing header gets 401. A source with no `webhook_secret` has no route at all and answers 404, so a hook is never open without a secret, and the poll alone reads that source. Write at least 16 random characters and keep them in an environment variable. The web UI serves the route, so it needs a [`web`](#web) block; without one `config check` warns.

| Notification | What the app does |
|---|---|
| `MEDIA_PENDING` | Makes the item of the request, unless it is one already. |
| `MEDIA_AVAILABLE`, `MEDIA_DECLINED`, `MEDIA_FAILED` | For a request the app holds, it asks Seerr about the request and updates the item now. It has Seerr try a failed request again ([below](#seerr-requests)). When Seerr cannot be asked, the answer says `deferred` and the next check does it. For any other request, nothing. |
| `TEST_NOTIFICATION` (Seerr's Test button) | Answers 200 and writes one `webhook_test` event. |
| Anything else | Answers 200 and does nothing. |

**The poll.** Every `poll_minutes` the app reads `GET /api/v1/request?filter=pending`, page after page, and takes every pending request for a film or a series that is not an item yet. One TMDB cannot name at that moment is tried again at the next poll. A request is one item whichever way it arrived, so the webhook and the poll never make two. The first poll runs 20 seconds after the start. The poll also hands back to the pipeline an item that was written and never decided, because the web UI running on its own took the webhook. So a request the source takes is never left without a decision.

**What the item is.** The title, the year and the type come from TMDB by the request's TMDB id, so this needs [`integrations.tmdb`](#integrations). The content check reads the same record by that id and never searches by name. The requester's Seerr user id is the item's sender. That is what `sender` and `per_sender_per_week` see, so a `sender` rule that lists `7` names Seerr user 7. The source's key is what the `source` signal sees. A series request carries its seasons. The item's text names the requester by that id and never by display name. Seerr users write their own display name, and the policy reads an item's text for release signals, so a name must not be able to set one.

**What the decision does.** [`deliver`](#deliver) is not read for these items. Their delivery is Seerr itself.

| The policy says | The call to Seerr | The item |
|---|---|---|
| approve | `POST /api/v1/request/<id>/approve` | Waits for Seerr's files exactly as a delivery to Seerr does. It completes when Seerr says the title is available, or each season asked for, or the 4K copy for a 4K request. |
| reject | `POST /api/v1/request/<id>/decline` | Rejected. |
| review | None. The request stays pending. | Held in the Inbox like any other. A reviewer's Approve or Reject makes the same two calls. |
| wait | None. The request stays pending. | Waits for data, and the hourly re-check decides it again. |

Under `auto_approve: shadow` the policy decides, writes a `would_have` event and calls nothing in Seerr. The item is held for a person, whose own Approve or Reject does reach Seerr. Under `off` every request is held.

**Decided in Seerr.** When somebody approves, declines or deletes the request in Seerr, the app does not argue. The item takes that decision, with a reason that starts `decided in Seerr`. A declined or deleted request rejects the item, which then shows as Declined in Seerr, and for an approved one the item waits for Seerr's files. The app sends nothing to Seerr in either case. It notices at the next poll. With the Request Declined notification on it notices a decline at once. An approval made in Seerr is not acted on from the webhook, and Seerr sends no notification for a deleted request, so both wait for the poll.

The app reads a request before it declines it, and declines only a pending one. So rejecting an item whose request is already approved leaves the request as it is, and the answer says so. Seerr 3.5.0 and later refuse such a decline themselves. Older versions carry it out, which is why the app reads first; with one of those, an approval made in Seerr in the instant between the read and the decline can still be overwritten. Seerr does not approve a declined request either, so the user has to ask again. For the same reason a request the policy rejected is not run through the policy again: Rerun policy is not offered for it.

**When Seerr's ids start again.** Seerr numbers its requests from 1 again after a reinstall, after an older backup is put back, or when `integrations.seerr.url` points at another Seerr. An item is its request by the id, the title's TMDB id and the request's date together. When a pending request has the id of an item that was made from another request, the app takes it as a new item and decides it on its own. The old item approves and declines nothing in Seerr any more. If it still waited for a person, it is rejected with the reason `decided in Seerr: its request was removed there`.

**When Seerr does not answer.** An approval that only this app knows of is not one. The item stays `approved` and says that Seerr could not be told, and the app tries again after 30 seconds, then 60, doubling up to 30 minutes, for as long as it takes. The app never marks the item as on its way and never drops it. The app writes at most one `delivery_failed` event per waiting item in an outage. The next poll that reaches Seerr makes a decline that could not be sent, because it finds the request still pending beside a rejected item. A decline that keeps failing is sent again at every poll, and writes one `delivery_failed` event per problem, not one per poll. A refused API key and a certificate the app does not accept are not outages. That item comes back to a person with the reason, and the request stays pending.

**When Seerr could not hand the request on.** Seerr marks a request failed when its own Radarr or Sonarr did not take it. The app then asks Seerr to try again (`POST /api/v1/request/<id>/retry`, as the admin): at once, an hour later and 6 hours after that. When the request is still failed 15 minutes after the last try, the item comes back to a person. A Seerr that does not answer uses up no try. Approving the item again asks Seerr again. When the item is rejected at the moment Seerr is asked, Seerr has approved the request again by then. The app deletes the request only when the item made it itself. A request that a person made in Seerr stays there. In both cases a download may have started, and the item says so.

A 404 for a request counts as removed only when Seerr itself then answers and still has no such request. A reverse proxy that answers 404 for every path while Seerr restarts is an outage like any other, and no item is rejected for it.

**Two traps.**

1. With the API key alone Seerr acts as its admin, and an admin's own request is approved at once. So the app never creates a request without `X-API-User`, and it approves and declines without it. The first would skip approval, and the second needs the admin's permission.
2. Seerr sends each webhook once, ignores the answer and never sends it again. A call that did not arrive is lost. The poll is what guarantees a request is seen, and the webhook only makes it sooner, so do not raise `poll_minutes` because the webhook is on.

#### AudioBookRequest requests

AudioBookRequest (ABR) lets its users ask for audiobooks from Audible's catalogue. A user it does not trust can only ask. A source of kind `abreq` makes the app the one who decides. Each book that waits in ABR becomes an item, the [policy](#policy) decides it like any other audiobook, and the app carries the decision out in ABR: an approved book is downloaded by ABR, and a rejected request is deleted there.

```yaml
sources:
  - key: audiobooks
    kind: abreq
    webhook_secret: ${ABREQ_WEBHOOK_SECRET}
    poll_minutes: 5
integrations:
  abreq: {url: http://audiobookrequest:8000, api_key: ${ABREQ_API_KEY}}
```

ABR has no pending, approved or declined state. A book waits while at least one user asks for it and it is not downloaded. One item stands for one book, however many users asked for it. Only Audible books are taken; ABR's manual requests (books not on Audible) are not.

**What to set up in ABR.**

1. Make the users whose requests the policy should decide `untrusted`, and leave ABR's own auto download setting off. A trusted user's request with auto download on downloads at once, and an item that exists by then only records that it was decided in ABR. A book already downloaded when the app first sees the request makes no item.
2. Create an API key as an admin (Settings, Account) and put it in `integrations.abreq.api_key`. Only an admin sees every user's requests and deletes them, and only a trusted user or an admin can start a download. Test connection on the Setup page says whether the key's user is an admin.
3. Add a notification (Settings, Notifications), so a new request arrives at once instead of at the next poll:

| ABR's field | Value |
|---|---|
| Event | `onNewRequest` |
| URL | `http://<the app's address>/hooks/abreq/<source key>`, so `/hooks/abreq/audiobooks` for the source above |
| Headers | `Authorization` set to the value of `webhook_secret`, as it is. `Bearer <secret>` works too. |
| Body type | JSON |
| Body | `{"event":"{eventType}","asin":"{bookASIN}","user":"{eventUser}"}` |

ABR writes a notification's headers, the secret with them, to its own log at info level. Keep that log private, or leave the notification out and let the poll alone read ABR.

The body names the event and the book. Everything else the app reads from ABR's list: the title, the authors, the narrators, the release date and whether the book is downloaded. So a call can only point at a book that really waits in ABR. The user is there only to tell ABR's Test button from a manual request: both send `{bookASIN}` unfilled, and only a manual request fills in the user. The app does not keep or log it. Use this body and no other: ABR does not escape what it puts in a JSON body, so a title with a `"` in it would break a body that carries the title. For the same reason, no ABR username may hold a `"` or a `\`.

The route is outside the login, behind `webhook_secret`, as for [Seerr](#seerr-requests): a wrong or missing header gets 401, and a source with no secret has no route and answers 404. ABR runs its notifications one after another and stops at the first that fails, so the route answers at once and reads the book after it has answered.

| The call | What the app does |
|---|---|
| `onNewRequest` with an ASIN | Answers `queued`, then makes the item of the book, unless it is one already. |
| ABR's Test button | ABR fills in only the event. A literal `{bookASIN}` beside a literal `{eventUser}` answers `test` and writes one `webhook_test` event. |
| A manual request | A literal `{bookASIN}` with a user filled in. Answers `ignored`. |
| Anything else | Answers `ignored` and does nothing. |

**The poll.** Every `poll_minutes` the app reads `GET /api/requests?filter=all` once and takes every waiting book that is not an item yet. One call a poll: ABR checks an API key against every key it stores and writes when it was last used, on every call. The first poll runs 20 seconds after the start.

**What the item is.** An audiobook titled `<title> - <first author>`, which is what the book lookup needs to find it in Open Library or Google Books for the `book.*` signals; with no author it matches nothing. The year is the release year. When it was asked for is the earliest date ABR has on a request. The item's text has the title, the subtitle, the authors, the narrators and the Audible link, and never a username: users write their own names, and the policy reads an item's text for release signals. An abreq item has no sender, so `allowed_senders` must be `anyone`, and a rule on a `sender` signal sees missing data.

**What the decision does.** [`deliver`](#deliver) is not read for these items. Their delivery is ABR itself.

| The policy says | The call to ABR | The item |
|---|---|---|
| approve | `POST /api/requests/<asin>/auto-download`, then the list is read again | ABR searches its Prowlarr, ranks the releases with its own rules and starts the best. The item completes at the next download check. When the book is still not downloaded after the call (ABR found no release, or was already searching for it), the item shows as No release and the app asks ABR again once a day, 30 times in all, with the [hourly limit](#deliver) all items share. Before each ask it reads whether the book was downloaded meanwhile. Approving the item asks at once. When ABR answers with an error of its own, the app tries again as it does for any [target](#deliver) that does not answer. |
| reject | `DELETE /api/requests/<asin>` | Rejected. ABR removes every user's request for the book and tells none of them. |
| review | None. The book keeps waiting. | Held in the Inbox like any other. A reviewer's Approve or Reject makes the same calls. |
| wait | None. The book keeps waiting. | Waits for data, and the hourly re-check decides it again. |

ABR calls a book downloaded when it hands it to its download client. The app does not track the book's arrival. ABR answers the download call the same whether it started a download or found nothing, which is why the app reads the book again after it. The call can take a minute while ABR searches. An ABR with no Prowlarr set up answers it with a redirect, which comes back to a person as an error.

**Decided in ABR.** A book somebody downloaded in ABR approves its item, also one in error (ABR may grab the book in a search of its own after it answered the app's call with nothing done), with the reason `decided in AudioBookRequest: the book was downloaded there`. A book nobody asks for any more rejects it. The app sends nothing to ABR in either case, and notices at the next poll. A downloaded book is never deleted: rejecting its item leaves it as it is, and the answer says so. Rerun policy is not offered for a book the policy rejected, because its request was deleted.

**When a user asks again.** Once a book's request has left ABR, a user can ask for the same book again. It left when a rejection deleted it, or when its user or an ABR admin removed it there. The poll sees the book waiting beside a rejected item whose request left, so it is a new request: the old item is kept as it was, and the request becomes a new item that the policy decides on its own. A rejection whose delete did not reach ABR is sent again at the next poll instead.

**When ABR does not answer.** As for Seerr: the item stays `approved`, says that ABR could not be told, and is tried again after 30 seconds, doubling up to 30 minutes. A certificate the app does not accept comes back to a person at once. A delete that could not be sent is sent at the next poll that reaches ABR.

### `formats`

A list of post formats, as word lists. The app compiles the words into patterns once, at load; nothing about any group's wording lives in code. Words match case-insensitively, anywhere in the post, and a space inside a word matches any run of whitespace. A word never matches inside a longer word: `Title` does not match `Subtitle`. A word written between slashes, `'/Films?\s*WEB/'`, is a regular expression, taken as written, for the shapes a list of words cannot write; one that does not compile is an error anchored to its line. So is a list whose words compile one by one but not together, which happens when two words write the same group name, and so is a group named like one of the app's own (`cat`, `rest`, `quality`, `source`, `size`, `value`). An inline flag such as `(?i)` is an error too, and never needed, because every word already matches case-insensitively. Any other group inside a word is fine and changes nothing about what is read.

Three ways a literal word fails to match:

- Glued to a letter, a digit or an underscore. A label wrapped in single underscores (`_Title:_`) is not found, so write that shape as a regular expression.
- Written with its colon. A label is `Title`, not `Title:`, because the app reads the colon itself.
- Spelled another way. A word matches its exact spelling only, so for a word with an accent, list the spelling without it as a second word when posts carry both.

| Field | Type | Default | Notes |
|---|---|---|---|
| `key` | key | required | Unique. |
| `kind` | `card` \| `scene` | `card` | `card`: labelled lines (`Title: ...`). `scene`: a release name on the first line (`Some.Film.2024.1080p.WEB-DL.x264-GROUP`), read by the built-in scene parser (quality, source, size, group, SxxEyy, year, `[PACK]`). |
| `type_headers` | media type → words | `{}` | A line holding one of these decides the media type outright. |
| `type_hints` | media type → words | `{}` | Weaker evidence: phrases that suggest a type anywhere in the post. |
| `category_words` | media type → words | `{}` | Category names as written in a header or a type line. A category that opens a line, after nothing but symbols, a header marker or a type label, and is followed by an arrow or a dash (`Movies ->`, `Type: Series -`) also hints its type. The same word inside a title (`Some Show - 1998`) hints nothing. |
| `header_markers` | words | `[]` | Markers that open a header line: `<marker> <category> -> <source>`. The category gives the type and what follows the arrow is the release source (`WEB-DL`); the title comes from the release name, which is on a line of its own. A line that opens with a marker is metadata, never the title. |
| `fields.title` / `fields.link` / `fields.year` / `fields.type` | words | `[]` | Labels of the lines a card carries. A type line reads `<category> - <quality> - <source> - <size>`, on a card with a title line as well as under a release name. |
| `ignore_line_prefixes` | words | `[]` | Lines starting with one of these are metadata, never the title. A header marker need not be repeated here. |
| `ignore_hosts` | words | `[]` | A post whose only link is to one of these hosts is not media. A message that is nothing but an Instagram link is dropped at intake by the app itself, whatever this list says. |
| `media_words` | words | `[]` | Whole words that name a kind of media (`film`, `book`). A message with no release structure that holds one is a request in plain words: it stays reviewable instead of being ignored. When no format of a source lists any, the app cannot tell a request from a note, so every message with words in it stays reviewable and only a lone link is ignored. |

`kind: scene` reads `type_headers`, `type_hints`, `ignore_line_prefixes`, `ignore_hosts` and `media_words`; the card-only settings (`fields`, `header_markers`, `category_words`) are ignored there.

How a post is read: it is tried against each format of its source in order, and the first format that reads a title and a media type wins. A source's formats are the profiles its `formats` lists, in that order; a source that lists none uses every profile in file order. When none does, the item lands in `parse_failed` with what the first format read. So does a post whose only candidate for a title is a size or a freeleech line. Within one format the type is decided in this order: a `type_headers` word (the non-video types only when the post carries no quality plus source); the category on a type line; a series signal (`SxxEyy`, `[PACK]`, a series hint, or `S2`, `T02` or `2x05` in a release name); the other hints, film first; the category on a header line; a season in words, a day or a numbered episode in a release name (a series); a release name with none of these (a film); a short line in two parts joined by ` - ` (an ebook; write `Title - Author`, because the book lookup takes what follows the last ` - ` as the author). Quality, source, size, release group, `SxxEyy`, `(YYYY)` and `[PACK]` are read by the app for every format. In a line of a post, one tag between spaces is not enough for a release name: *I watched it in 4K* stays unread, as does a line that ends in a question mark or joins two tags with a word (*the 1080p BluRay of Season 2*), and so does `Some Film 2024 1080p` with no source, which a person then looks at.

A video's release name is read the same way in every format, in a torrent's name and in a magnet's, with dots, underscores or spaces between its words. A quality, a source or a codec makes it one; for a torrent with no such tag, so do its video files. A quality may be written as the picture's size (`1920x1080`). These are the rules:

- The title ends at the last year before the first quality, source, codec, season or day. With no year there, it ends at that tag. `Wonder.Woman.1984.2020.1080p.WEB-DL` is *Wonder Woman 1984*, 2020. A year in round or square brackets wins over a bare one. Anything else in square brackets is never the title, but a season there counts (`Some.Show.[S04].1080p`).
- The first word is always the title's: *1917*, *2012*. So is a year more than two years ahead: `Blade.Runner.2049.1080p` is *Blade Runner 2049* with no year. With no other year after it, any other year-like word is taken as the year.
- `WEB`, `PACK`, `PROPER`, `DUAL`, `COMPLETE` and other tags that are also words end the title only after its year: `The.Pack.2015.1080p` is *The Pack*. With no year, such a word ends the title only in capitals right before the quality or the season, when the rest of the title is not all in capitals: `Some.Film.PROPER.1080p` is *Some Film*, `The.Pack.1080p` is *The Pack*.
- `S02`, `S2`, `T02`, `2x05`, `Season 2`, `Season Two`, `2nd Season`, `Second Season` and the same in Spanish (`Temporada 2`, `Segunda Temporada`) name a season, so the release is a series. A picture's size (`1920x1080`) or shape (`16x09`, `16x10`, `21x09`) does not. `04x03` is an episode, but right after a year it may be the shape of an old film: see below.
- A day before the tags (`Some.Show.2024.03.15.1080p`) is a daily show's: one episode of a series with no season, and the day's year is not the show's.
- `[Group] Some Show - 05 [1080p]` is episode 5 of a series: the name opens with a bracket, and its title ends in a dash and a number of two or three digits. A year may follow the number (`- 05 (2023)`), not stand before it. `[Group] Some Show S2 - 05` is episode 5 of season 2. What a series' post of one episode is taken for is under [One episode](#one-episode). A size in round brackets is never the title.
- A season in words may also end a film's title. When a year follows it (`Open.Season.2.2008.1080p`), the name reads as a series, and every check of the item asks TMDB whether it knows a film by exactly that title, within a year of that year, and no series. If so, the item becomes that film. `Some.Film.1955.04x03.1080p` is asked about in the same way, and there the year must be exact. If TMDB gives no answer, no rule settles the item: it waits as for missing data, asked again every hour, and after `max_wait_hours` a person gets it with that reason. A post whose format's words say it is a film is that film without asking.

A name with a book's tag (`EPUB`, `PDF`, `CBZ` and the like), a torrent whose files are books, a title typed on its own and a card's title line are not read by these rules. A book is never a film for a video word in its title: `Mastering.4K.Video.2023.PDF` is an ebook, *Mastering 4K Video*. Its files give its type, and then its tag.

Media types everywhere in this file: `movie`, `series`, `audiobook`, `ebook`, `magazine`, `comic`, `music`.

### `providers`

A list of trackers the operator has an account on. Each entry starts the provider: its session guard, and its thank and keep-alive jobs when those are on.

| Field | Type | Default | Notes |
|---|---|---|---|
| `key` | key | required | Unique. |
| `base_url` | http(s) URL | required | |
| `aliases` | list of hosts | `[]` | Other hosts of the same site, as `host` or `host:port`. Credentials and cookies are only ever sent to `base_url`'s host and these. |
| `auth.from` | `prowlarr` \| `cookie_file` \| `login` | `prowlarr` without an `auth` block, else required | `prowlarr`: use the cookie in the matching Prowlarr indexer (needs `integrations.prowlarr`). `cookie_file`: a Netscape cookie file. `login`: log in with username and password, keeping the session in `cookie_file` when given, and in memory until the next restart when not. One login serves every later request until the session dies. |
| `auth.cookie_file` | path | none | Required for `cookie_file`. The app saves it readable by its own user only, and replaces the file when it saves. A tool of yours that writes new cookies into this file must run as the same user as the app, or as root. |
| `auth.username` / `auth.password` | string / secret | none | Required for `login`. |
| `links` | list | `[]` | Turns a details link in a post into the exact torrent. When the link gives none, the app searches for the title instead, with the exceptions under **Links**. |
| `links[].pattern` | regex | required | Must compile and have a named group `(?P<id>...)`. An id is up to 128 letters, digits, `-` and `_`. The id goes into the download URL and the thank request as it is, so a link whose `id` reads as anything else (a slash, a dot, a `?`) is ignored. Write the group as narrowly as the tracker's ids are (`\d+`, `[0-9a-f]{40}`). |
| `links[].download_url` | template | required | Knows `{base}` and `{id}`; `{id}` is required. |
| `links[].examples` | list of `{url, id}` | at least one | Checked at load: the pattern must match each `url` and read exactly `id`, and `id` must be letters, digits, `-` and `_`. |
| `search` | `none` \| `unit3d` \| `xbtit` \| `nexusphp` | `none` | The tracker's software. Direct search on the tracker after Prowlarr finds nothing, and the login form `auth.from: login` fills in. Works with every `auth.from`; with `prowlarr` it uses the cookie Prowlarr holds. `login` with `none` is valid, and `config check` warns: there is no login form to fill in. |
| `logged_out_marker` | string | `name="password"` | Text that appears on a page only when the session is logged out. The default is the login form's password field, the same in every language. |
| `thank.enabled` | bool | `false` | Thank the uploader once a download this app added starts. |
| `thank.path` | template | none | Required when enabled; starts with `/`; `{id}` is the torrent id. |
| `thank.method` | `GET` \| `POST` \| `PUT` \| `LIVEWIRE` | `POST` | A `POST` or `PUT` carries the CSRF token of the page the session check read, as `X-CSRF-TOKEN`, when it has one. `LIVEWIRE` loads `path` and presses its Livewire `store` button: UNIT3D thanks only that way. |
| `thank.body` | string or mapping | none | Request body, sent as a form; `{id}` is substituted. |
| `keep_alive.enabled` | bool | `false` | Visit the site on an interval to keep the session alive; the first visit is a minute after start. |
| `keep_alive.every_minutes` | int ≥ 5 | `360` | |
| `keep_alive.jitter_minutes` | int ≥ 0 | `0` | Each wait is `every_minutes` plus or minus a uniform random value up to this, never below 1 minute. `0` is the fixed interval. Keep it below `every_minutes`: with a wider jitter many waits are cut to that minute and the visits come back to back, and `config check` warns. |
| `keep_alive.path` | string | `/` | Starts with `/`. |
| `guard.error_limit` | int ≥ 1 | `3` | Consecutive error responses (400 and above, not 429) that stop all contact with the tracker for a while. A failed login or a 429 stops it at once. |
| `guard.backoff_minutes` | int ≥ 1 | `15` | The first pause; each further failure doubles it. |
| `guard.max_backoff_minutes` | int ≥ 1 | `360` | The longest pause, and the cap on a `Retry-After`. |

How a provider is used:

- **Hosts.** A link is the provider's when its host is `base_url`'s or one of the `aliases`, compared exactly. The scheme is ignored and a subdomain is another host. The session (cookie file, login, or Prowlarr's cookie) travels less far. The app sends it only to those hosts, on the port `base_url` or the alias names (the scheme's own port when none is written), and over https unless `base_url` itself is `http://`. A redirect to another host, to `http://` or to another port leaves without the cookie and without the CSRF token. A request that carries a body (the login form, a thank) is not sent there at all, and the login or the thank fails instead. With `auth.from: prowlarr`, the cookie is the one of the Prowlarr indexer whose base URL is on one of those hosts, and the app sends it to all of them.
- **Links.** A post link on one of the provider's hosts that a `links` pattern reads becomes `download_url` with `{base}` and `{id}` filled in, fetched with the provider's session and added as a file. Nothing is searched then. When the link gives no torrent (the tracker has no session or answers with something else), the app searches for the title, and what it finds has to be that title too. A dry run fetches nothing from a tracker and does not search in its place. Every name the torrent carries has to be the title that was checked, by the comparison under **Which release**, and its files may not be too small to be real. When it is another title, or the name cannot be read, nothing is added: the item goes to the review queue with the name, the torrent's hash and the reason, and approving it there adds that torrent. If the link has another torrent by then, the app asks again. Once a person approved that torrent, nothing else is searched for in its place: a tracker that is down is asked again like any other outage, and any other failure is an error on the item that says so. When a [file rule](#file-rules) read it, nothing else is searched for either: the app tries again, and then holds the item for a person. Any other link is ignored.
- **Search.** Prowlarr is asked first when `integrations.prowlarr` is on. When no release it finds for the item's title is the one that was checked, it is asked for TMDB's title, if that differs. When there is still none, each provider with a `search` is asked in file order, with the item's IMDb and TMDB ids when it has them, until one has it. The worker, the web UI and the bot run this one search with the same input. With no Prowlarr and no provider that searches, the item shows `No search is configured`. A request for several seasons is searched by its title alone. When the policy doubts the TMDB match, the search uses the post's own title and no TMDB title or id.
- **Which release.** The app adds the first release whose name is the title that was checked: the item's title, TMDB's title or TMDB's original title, with nothing after it but a year, a season and release tags. A word the app does not know, before the year or between the year and the tags, makes it another title. One word is let through: when a hyphen joins it to the year and it has two capitals or more, as in `Some.Film.2024-KiTE`, it is read as who made the release. Accents, case, punctuation and `&` or `and` do not count.
  - A `The`, `A`, `El` or `La` in front may be missing on one side when the year is the same, or when the name has the season asked for.
  - In `One name AKA Another name`, both have to be names of the title when TMDB knows it by another name than the post does. When it does not, the year has to agree.
  - The file has to be of the right kind: an `.epub` is not a movie, and an `.mkv` is not a book. A program (`.exe`, `.scr`, `.js` and the like) is never the title. A sample, a trailer, a soundtrack, a parody or a fan edit is not the title.
  - Years at most one apart are the same.
  - For a series the name has to hold every season asked for. An episode is not a season, unless the post asked for that episode. When no season was asked for, the name has to say that it is a series: a season, `Complete`, `Series`, `Batch` or all its episodes as `(01-26)`, which is also season 1.
  - For a daily show, a post whose first line has the day (`Some.Show.2024.03.15`, `Some Show 2024-03-15`) asks for that day, and no other day is taken. A post that names the day in another way does not say which day to compare, so a release of one day goes to a person.
  - A book may leave its author out, but not name another one. A magazine or a comic has to be the same issue.
  - A release too small to be real is listed last and never added by itself: under 50 MiB for a movie, 15 MiB for a series, 5 MiB for an audiobook.
  - When releases were found and none fits, the item goes to the review queue. Its reason names what was found and why it was not taken. The releases are there to pick from, and none is offered as the best one. The best release of an older search is compared again before it is offered or added. An empty search is still `no_match`.
  - The app does not compare a torrent the sender attached, or a release a person picked.
- **Thank.** After a download this app added, from a post link, a direct search, or a Prowlarr release whose details link is on the provider's hosts and read by a `links` pattern.
- **Cooldown.** The app leaves a tracker whose session failed alone for `guard.backoff_minutes`, doubling on each further failure. A new session lifts that at once. That is a cookie file whose contents changed or, with `auth.from: prowlarr`, a different cookie in the Prowlarr indexer (the app re-reads the indexer list every five minutes). A pause the tracker asked for with a 429 is never shortened.
- Every request to a tracker says `User-Agent: vettarr/<version> (+https://github.com/GeiserX/vettarr)`.

`config.example.yaml` carries commented templates for xbtit, NexusPHP and UNIT3D, named by software. Some trackers forbid automation; thank and keep-alive are off unless turned on.

### `integrations`

Services the operator runs. Each block is optional; a block that exists is on unless `enabled: false`. Required fields are only required while the block is on.

| Block | Fields (default) | Required when on | Starts |
|---|---|---|---|
| `prowlarr` | `url`, `api_key`, `categories` (media type → list of Prowlarr category ids, `{}`; a type not listed sends its standard Newznab category, `[]` sends none and searches all) | `url`, `api_key` | Search through Prowlarr; cookies for `auth.from: prowlarr`. |
| `qbittorrent` | `url`, `username` (`admin`), `password`, `categories` (media type → category, `{}`), `save_paths` (media type → path, `{}`); a type not listed is added with no category or save path | `url` | Delivery to qBittorrent, download progress, duplicate check. |
| `radarr` | `url`, `api_key`, `root_folder`, `quality_profile` (name or id) | `url`, `api_key` | Delivery of movies to Radarr. Adding a movie needs `root_folder` and `quality_profile` too; `config check` warns when `deliver` uses the block without them. A profile name is looked up in Radarr without case. |
| `sonarr` | same as radarr | `url`, `api_key` | Delivery of series to Sonarr, version 4. The series is found by its TVDB id, which TMDB gives, so it needs `tmdb` on. |
| `seerr` | `url`, `api_key`, `user_id` (the Seerr user requests are made as, sent as `X-API-User`) | `url`, `api_key`; `user_id` when `deliver` uses seerr | Delivery to Seerr and [`seerr` sources](#seerr-requests). Without `user_id` a request made with the API key would be approved as the admin. A seerr source needs no `user_id`. |
| `abreq` | `url`, `api_key` (an admin's, sent as `Authorization: Bearer`) | `url`, `api_key` | [`abreq` sources](#audiobookrequest-requests). Never a `deliver` target. |
| `tmdb` | `api_key`, `language` (`en-US`) | `api_key` | Title metadata: the `title` signals. TMDB answers in `language`: the title the post is compared with, and the genre names a `genre` rule can name. |
| `imdb_guide` | `min_votes` (`20`) | none | The parents guide: the `imdb.*` signals. On without a block, because it needs no key; it runs only while a rule reads an `imdb.*` signal. A severity voted by fewer than `min_votes` people counts as missing. |
| `google_books` | `api_key` | none | Book catalogue lookups. Without a key the shared anonymous quota is usually spent, and Google Books answers `http 429`. A free key fixes it. See [when a catalogue limits requests](#release_words). `config check` warns when the block is on without one. With `enabled: false` Google Books is never asked; with no block at all it is asked without a key. |
| `jellyfin` | `url`, `api_key` | `url`, `api_key` | Library lookups (`in_library`). |

The IMDb parents guide comes from IMDb's undocumented website API. IMDb's terms forbid automated use without its consent: it is for a private, single-user instance at the operator's own risk, and it can stop working without notice. The app never proxies or redistributes it. It sends no browser User-Agent, Origin or Referer, only the client-name header the API needs, and asks at most once every two seconds.

`in_library` asks Jellyfin for items named like the title and counts one only when its TMDB provider id is the matched record's TMDB id; a name alone never counts. Only a film or a series has a TMDB id, so the signal applies to those two types. When the type is delivered to Radarr or Sonarr, that library is asked as well: Radarr for the movie with a file, Sonarr for every episode file of the seasons the post names. Either library saying yes is a yes, and Jellyfin need not be on.

The API key of Radarr, Sonarr and Seerr travels in the `X-Api-Key` header, never in an address, so it is in no URL the app logs. AudioBookRequest's travels in the `Authorization` header, for the same reason.

### `deliver`

Where an approved item goes, per media type: `qbittorrent`, `radarr` (movie only), `sonarr` (series only), `seerr` (movie and series), or `none`. A type that is not listed is not delivered. The target integration must be on.

List every type you receive. `none` is a decision: the app records the approval and fetches nothing. A type the map leaves out is treated as a gap in the file: an approved item of that type comes back to a person in status `error` with the reason, and can be approved again once the type is listed. `config check` and the start of the app both warn about the types a map leaves out, and about an empty map while the download client, Radarr or Sonarr is on.

```yaml
deliver:
  movie: radarr
  series: sonarr
  ebook: qbittorrent
```

The app hands an item to its target once the policy or a person approves it.

| Target | What approving does | Completed when |
|---|---|---|
| `qbittorrent` | The app adds one torrent to the download client: the post's own ([direct add](#direct-adds)), else the one the post links to, else the first release of the [search](#providers) that is the title that was checked. It thanks the uploader where the provider says so. | The client reports 100%. Without a torrent hash, the app assumes completion after two hours and records why. |
| `radarr` | The app looks the movie up by its TMDB id and adds it to `root_folder` with `quality_profile`, monitored. Radarr then runs its own search. | Radarr says the movie has a file (`hasFile`). |
| `sonarr` | The app looks the series up by its TVDB id and adds it with the seasons the post names monitored. `S02` names season 2, and so does `S02E05`; `S00` names the specials. Sonarr then searches for the missing episodes. A post that names no season monitors every season but the specials, unless it is [one episode](#one-episode). | Every aired episode of those seasons has a file, by Sonarr's season statistics. |
| `seerr` | The app asks Seerr for the TMDB id as `integrations.seerr.user_id`, with the seasons the post names, or all of them ([one episode](#one-episode) is held first). Seerr does the rest with its own approval and its own Radarr or Sonarr. | Seerr says the title is available (media status 5), or each season asked for is. |
| `none` | Nothing is fetched or added. The app records the decision and completes the item with the reason `not delivered`. | At once. |

<a id="one-episode"></a>
- **One episode.** A post of one episode is `season_complete: false`, and in the download client's search only a release with that episode fits. With a known season (`S02E05`), a pack of that season fits too. Sonarr and Seerr take at least a season. When approval orders the whole season for one episode, or for a few, the item says so. With no season (`[Group] Some Show - 05`, or a daily show's day), they would fetch the whole series for it. Whatever the rules say, the policy sends this item to a person. The reason says the season is unknown and approval orders the whole series. If the card did not say this, the app shows the reason and asks again. Approving several items at once leaves such an item out. For the download client nothing is held: `- 05` asks for a release named the same way, and never for a pack.
- **Already there.** The app does not deliver a movie Radarr holds with a file, a series whose seasons Sonarr holds complete, or a title Seerr calls available. It completes the item with the reason `already in the library`. A movie or series that is there without its files counts as delivered. The item waits on the entry that exists, and the app turns its monitoring on and starts a search when it was off. When Seerr already has an open request (pending or approved) for the title, or for the seasons the post names, the item waits on that one. When Seerr takes no request and has no open one, the item comes back to a person: Seerr refuses a series whose seasons all have a status there already, partly available included.
- **No guessing.** The app completes a delivery to Radarr, Sonarr or Seerr only when the target says the files are there, however long that takes. It asks every five minutes, after it has read the download client's torrents. A target that does not answer, or refuses the API key, is asked again at the next check, once per check however many items wait on it. After 12 checks in a row without an answer, which is an hour, the item comes back to a person. The app keeps asking after that. The counts for silence and missing torrents survive a restart. A healthy answer clears both.
- **When the target does not answer.** A timeout, a refused connection, a rate limit (429) or a server error (5xx) from Radarr, Sonarr, Seerr, the download client, Prowlarr or a tracker keeps the item `approved`, and the app tries again after 30 seconds, then 60, doubling up to 30 minutes. It waits longer, up to a day, when the service asks for that with `Retry-After`, and up to a tenth longer at random, so that waiting items do not all come back at once. After 8 tries without success the item comes back to a person. While a service is known to be down, one item at a time tries it, and the others wait without using up a try. Approving an item tries at once. The wait and the count are kept in the database, so a restart does not start them again. A certificate the app does not accept is not an outage: the item comes back to a person at once, and the message names the certificate. The approval of a [Seerr](#seerr-requests) or [AudioBookRequest](#audiobookrequest-requests) request is the exception: the app keeps trying to tell Seerr or ABR for as long as it takes.
- **Never twice.** The app writes down what it is about to add before it adds it. When the answer to an add is lost, it looks whether the torrent, the movie or the series arrived, and goes on with that one instead of searching again. A request to Seerr whose answer was lost is found again by the user it was made as (`integrations.seerr.user_id`). A link that does not say which torrent it is cannot be looked up. When qBittorrent may have taken it (a lost answer, a 500, 502 or 504, or a 202 with no torrent listed after it), the item comes back to a person, who is asked to look in qBittorrent. A refused connection, a 429 and a 503 are tried again. When `deliver` sends the type elsewhere before the next try, the item says that the earlier target may have the title. When a person picks another release after such a loss, the app removes the torrent the earlier try left, or says on the item that it could not.
- **When there is no release.** An approved item for the download client that no search finds a release for shows as No release. The app searches again once a day, 30 times in all, and for at most 10 items an hour, the longest waiting first. It never does this for an item that nobody approved.
- **When a copy is approved meanwhile.** A title downloads once. A magazine is the exception: no issue is compared with another. An item that shows as No release does not hold back another post of the title: that one can have a release now, and nobody is asked about it. Before the app searches again for the item that waits, it looks for a [copy](#how-a-decision-is-made) that is approved, on its way or downloaded. While the copy is on its way, the item is left for another day, which counts as one of the 30. When the copy fails, is rejected or finds no release, the item is searched for again. When the copy is downloaded, the item is no longer searched for by itself. Its page says so, and approving the item asks for it all the same. When the copy is only a part of what the item asks for (an episode of its season), the item goes to a person as a duplicate. The app keeps searching for an item that a person approved with such a copy in sight.
<a id="file-rules"></a>
- **The files that were checked are the files that download.** A rule on `file_count` or `file_extensions` reads the torrent a post carries or links to. The app then adds that same torrent, known by its info hash. When the link serves another one, the same rules judge its files: the app adds it when they let it through, and holds the item for a person, with the reason, when they do not. When the tracker does not hand the torrent over, the app does not search for another release. It tries again as for a target that does not answer, and after 8 tries a person decides. A `.torrent` file that is gone goes to a person at once. Approving the item then takes another release, whose files are not checked. After a person's approval the app asks again only about a torrent whose files that person did not see. For a release a search found, or a magnet, no file list is known before it is added, so the rule's `when_missing` decides. Radarr, Sonarr, Seerr and AudioBookRequest pick their own release. In these cases the item gets a reason that names the file rules that were not checked. A release a person picks gets no such reason. A type in mode `always` reads no files, so nothing here applies to it.
- **When a torrent is lost.** A torrent that is missing from the download client for 3 checks in a row, or that stops there with an error or missing files before it is complete, brings its item back to a person. A complete torrent whose files were moved away counts as finished. A missing torrent may also have finished and been removed by the client's seeding rule. So for a film the app first asks Jellyfin, when `integrations.jellyfin` is on, and completes the item when the library has it. It asks a person instead when the library had the film before, when the policy doubts the match, and for every other type, because Jellyfin does not say which seasons it has.
- **When the target says no.** The item comes back to a person in status `error` with the reason on it, and the app writes a `delivery_failed` or `declined` event and a `needs_you` event. That covers a refused API key, a target that did not answer in 8 tries, a TMDB or TVDB id the target does not know, a missing `root_folder` or `quality_profile`, an entry removed or unmonitored there before its files arrived, an entry whose id now belongs to another title, a Seerr request that was declined or removed, or that failed [each time it was asked again](#seerr-requests), and a target that stopped answering for an hour. A request that came from Seerr or AudioBookRequest and is declined or removed there is not such a failure: its item is rejected. Approving the item again delivers it again. An item that never reached the target needs that approval. When the target had taken the item and the delivery failed after that, you do not have to: the app keeps asking the target every five minutes. When the target works on the title again or has the files, the app clears the error by itself, and the item goes back to downloading or completes. For a torrent this happens only after qBittorrent stopped answering, not when the torrent is broken or gone. It leaves the error alone when a later approval failed for another reason, or when `deliver` now sends the type to another target. The bot tells every reviewer of a failure the app does not try again by itself. When Telegram does not answer, the bot waits five minutes before the next message. The log names each item that not every reviewer was told of.
- **The title must be known.** Radarr, Sonarr and Seerr take an id, not a name. The app does not deliver an item with no TMDB match to them. When the policy doubts the match, for example because the year differs or it is a sequel or a remake, the policy's own approval is not enough: the item comes back to a person, and the review card and the item page say that approving sends that match. A person's approval then sends it, and the item carries the reason `sent on a person's approval`.
- **A type that could not be read** is `unknown` and has no entry of its own. A person can still approve such an item. It goes to the download client when at least one type is delivered there. Otherwise it is not delivered and comes back to a person, as a type the map leaves out does.
- **Picking a release by hand**, from the release list on the item page or in the bot, adds that torrent to the download client. So it works only for a type delivered to `qbittorrent`. For any other target the app refuses and says why.

[`on_download`](#sources) acts once when the download client confirms the torrent. For a release you pick by hand, the next five-minute check looks for it. The same checks catch a late confirmation, even after a restart. The app records the action before it calls Telegram. If it stops between those steps, the post stays in place. An older version may already have acted on a torrent, so the app leaves those posts alone on upgrade.

For Radarr, Sonarr and Seerr, the post stays until the target has the files. The target can still decline the title or fail to find a release. With `none` or `dry_run`, the app leaves the post alone. A simulated delivery also leaves it alone after you turn off `dry_run`. In `auto_approve: shadow`, a person can still approve a real download. Its post action runs as usual.

#### Direct adds and linked torrents

Radarr, Sonarr and Seerr take a title and find their own release. For a type delivered to one of them, a [direct add](#direct-adds) and a torrent the post links to cannot arrive as they are. The app delivers the item by its title instead, writes the reason `delivered by title` on it, and removes the kept `.torrent` once the target has the files. The review card and the item page say so before anyone approves the item. To download exactly what a post carries, deliver that type to `qbittorrent`.

#### Rejecting a delivered item

A person can reject an item until its files are there. The target then sees this:

| Target | On reject |
|---|---|
| `qbittorrent` | The app removes the torrent this item added, with its files, unless another torrent shares those files. It leaves a torrent the download client already held, and one that another approved item still downloads: that item removes it if it is rejected too. When qBittorrent cannot be told, the answer and the item say that the torrent may still be there. |
| `radarr` | The app stops monitoring the movie if it added it or turned monitoring on. It cancels its running downloads in Radarr and its download client. The entry and library files stay. |
| `sonarr` | The app turns off only the series and season monitoring it turned on. It cancels downloads of those seasons. A pack that also brings another season stays. The entry and library files stay. |
| `seerr` | The app deletes its own request while it is still pending. An approved request or one someone else made stays, and the answer says so. |

When Radarr or Sonarr confirms a change, vettarr records it, with the ID the title was added by: the TMDB ID in Radarr, the TVDB ID in Sonarr. On rejection it undoes only those changes. This still works after you correct the item's match. If the entry now has another title's ID, vettarr leaves it alone and says so on the item. Deliveries from 1.6 have no recorded ID, so vettarr undoes them without this check. A series you already monitored stays monitored. So do the seasons you had turned on.

When adding a title, vettarr tries to attach the same `vettarr` tag to each new entry. If it cannot read or create the tag, it still adds the title. The tag matters only if the answer to the add never arrives. Then vettarr needs the tag it sent and a matching title ID to stop the download. Every item uses the same tag, so the tag does not say which item added the title. Vettarr also checks the other items that are not rejected. If one of them was delivered to the same entry, or also has an unanswered add for the same title, nothing proves who added it. It cannot see the items of a second vettarr. So give each vettarr its own Radarr and Sonarr, and do not put this tag on titles yourself. A date proves nothing either. Without proof, vettarr leaves the entry and its downloads alone and says so on the item. This includes unanswered adds from older versions.

You can reject an item while the app waits to try again. Once retries end or you approve the item again, vettarr leaves any unconfirmed entry alone and says so.

The answer to the rejection says what happened at the target, on the web as in the bot, and the item page keeps the sentence. When the target could not be told, it still has the title and keeps fetching it: the answer says so and the app writes a `delivery_failed` event.

Each integration but the IMDb guide has a connection test on the Setup page. It reads the saved file, so it tests a change before the restart. Radarr and Sonarr answer `GET /api/v3/system/status` and Seerr answers `GET /api/v1/settings/about`, each only to a valid key.

### `policy`

| Field | Type | Default | Notes |
|---|---|---|---|
| `auto_approve` | `off` \| `shadow` \| `on` | `off` | `off`: every item waits for a person. `shadow`: decides and records what it would have done, acts on nothing. `on`: acts. |
| `min_votes` | int | unset | Default minimum votes for voted rules. Unset falls back to `integrations.imdb_guide.min_votes`. A rule's own `min_votes` wins over both. |
| `types` | media type → type policy | `{}` | A type not listed gets the defaults below. |
| `types.<t>.mode` | `rules` \| `always` \| `never` | `rules` | `always`: approve without rules. `never`: always held for a person. `rules` with no rule that applies to the type holds it for a person too: nothing was checked, and `config check` warns. |
| `types.<t>.when_data_missing` | `wait` \| `review` \| `approve` | `wait` | What happens while a rule's data is not in yet, unless the rule's own `when_missing` says. A wait on IMDb votes alone runs from the day after the title came out (see the decision order). |
| `types.<t>.max_wait_hours` | int | `24` | After this long waiting, the item goes to review. |
| `lists` | name → words | `{}` | Named lists for `matches_any`, `any_of` and `none_of`. A check on an empty list is never true, so a rule that makes only that check never hits. A `not` around such a check holds for every item whose data is in. `config check` warns, and says which of these you have. It also warns about a listed rating without its country and a listed resolution not written as below. |
| `rules` | list | `[]` | Evaluated in order. |
| `scopes` | list | `[]` | A different policy for the items from some sources, senders or hours. See [Scopes](#scopes). |

A **rule** checks one signal with one operator against one value, or combines several such checks (see [Combining conditions](#combining-conditions)). It *hits* when its condition is true, and then `on_hit` applies.

| Field | Type | Default | Notes |
|---|---|---|---|
| `id` | key | required | Unique; shown as the reason. |
| `name` | string | none | Human label. |
| `types` | media types | `[]` = every type the signal applies to | A type the signal does not apply to is an error. A combined rule applies to the types all its signals share. |
| `check` | signal name | required unless the rule is a group (`all`, `any`, `not`) | Must be in the catalogue below. An unknown name is an error that lists every known signal. A title signal may be written with a `tmdb.` prefix (`tmdb.keyword`) and a books signal with `book.` (`book.subject`). |
| one operator | see below | required | Exactly one, and one the signal takes. |
| `on_hit` | `approve` \| `review` \| `reject` \| `notify` | `review` | `reject` never deletes the post. |
| `when_missing` | `wait` \| `review` \| `approve` | the type's `when_data_missing` | What this rule's missing data does to the item: `review` holds it for a person now, `wait` waits for the data, `approve` holds nothing (the missing data is recorded as a reason when no other rule reviews or rejects the item). On a combined rule it covers the whole rule. |
| `empty_is_missing` | bool | `false` | For a rule that checks `genre`, `keyword`, `cast`, `crew` or `studio`. TMDB often lists none for a title it knows little about, and such a list does not hold the value a rule looks for, so the title passes. With `true`, an empty list is missing data for this rule, and `when_missing` decides. On a combined rule it covers all of its checks on those five. An empty `keyword` list is missing data either way. Versions before 1.7 refuse to start on a file with this key too. |
| `split_vote` | 0 < x ≤ 1 | none | Voted signals only: also hit when this share of the votes sits at or above an `at_least` threshold, or at or below an `at_most` one, even if another label won. |
| `fallback` | list of `COUNTRY:rating` | none | `certification` with `at_least` only: the thresholds of other countries, e.g. `at_least: US:R` with `fallback: [GB:15, DE:16]`. They are tried in order when the title has no rating of the check's own country that the app can order. The first country whose rating can be ordered decides, and the reason names it. When none can, the data is missing. Name each country once. Versions before 1.7 refuse to start on a file with this key, so remove it before you go back to one. |
| `min_votes` | int | none | Voted signals only. |
| `all`, `any`, `not` | conditions | none | In place of `check` and its operator: the rule combines conditions. See below. |

Operators: `at_least`, `at_most`, `between` (`[low, high]`), `is` (true/false), `any_of`, `none_of`, `matches_any`. The last three take a list, or the name of a list under `policy.lists`. `any_of` and `none_of` compare whole values, without case or accents. `matches_any` finds a listed word or phrase inside a value as whole words, and reads punctuation as a space, so `sea monster` matches `sea-monster`. Words may be in any script. Accents are ignored on Latin and Greek letters only: elsewhere a mark makes another letter, so `й` is not `и`. A script written without spaces is one word up to the next space, punctuation, digit or Latin letter, so list the whole word. An entry with no letter or number in it is ignored.

#### Combining conditions

A rule may combine conditions instead of making one check. `all` takes a list and holds when every condition in it holds; `any` takes a list and holds when one does; `not` takes one condition and holds when it does not. A condition is a check (`check`, one operator, and `split_vote` or `min_votes` on a voted signal) or another `all`, `any` or `not`, nested as deep as needed. `id`, `name`, `types`, `on_hit` and `when_missing` stay on the rule; `split_vote` and `min_votes` go on the voted check they belong to, never on the rule itself.

```yaml
rules:
  - id: old-and-rough
    name: Pre-2000 films with rough content
    all:
      - check: year
        at_most: 1999
      - any:
          - check: imdb.violence
            at_least: moderate
            split_vote: 0.4
          - check: imdb.nudity
            at_least: moderate
    on_hit: review
  - id: not-english-and-big
    all:
      - not: {check: original_language, any_of: [en]}
      - check: size_gb
        at_least: 20
    on_hit: reject
```

A condition whose data is missing is neither true nor false. A combined condition is settled whenever its known parts settle it:

| | True | False | Missing |
|---|---|---|---|
| `all` | every condition is true | any condition is false | otherwise |
| `any` | any condition is true | every condition is false | otherwise |
| `not` | its condition is false | its condition is true | its condition is missing |

A combined rule that is missing is treated as any rule whose data is missing: its `when_missing`, else the type's `when_data_missing`, decides. Its reason names the checks that hit, joined with `;`, or the first check whose data is missing. It applies to the media types all its checks share; a rule whose checks share none is an error, and so is `types` naming a type outside them. The Policy page shows a combined rule's YAML as it loads (its comments left out), moves and removes it, and keeps it as written when it saves; its conditions are edited in the file. The content check's keyword and genre flags read single-check rules only.

#### Scopes

A scope decides some items with other settings: strict for the kids' Seerr accounts, looser for a group you trust. The first scope whose `when` is true decides the item; an item no scope takes is decided by the policy above, the base policy.

```yaml
policy:
  auto_approve: on
  types: {movie: {mode: rules, when_data_missing: wait, max_wait_hours: 24}}
  rules: [...]                          # the base policy
  scopes:
    - id: kids
      name: The kids' Seerr accounts
      when:
        all:
          - {check: source, any_of: [requests]}
          - {check: sender, any_of: [17, 23]}
      types:
        movie: {when_data_missing: review}       # only the fields given change
      rules:                                     # checked before the base rules
        - id: kids-rating
          check: certification
          at_least: US:PG-13
          on_hit: reject
      skip: [trusted-approve]                    # base rule ids left out
```

| Field | Type | Default | Notes |
|---|---|---|---|
| `id` | key | required | Unique among scopes; shown as the reason. |
| `name` | string | none | Human label. |
| `when` | condition | required | One check, or `all`, `any`, `not` over checks, as in a rule. It reads only what is known before any lookup: `source`, `sender`, `time_window`, `post_age_hours`. A `when` whose data is missing (an item that does not record its sender) does not pick its scope. |
| `types` | media type → `mode`, `when_data_missing`, `max_wait_hours` | `{}` | Changes only the fields it gives; the rest are the base type's. |
| `rules` | list | `[]` | Rules checked before the base rules, with their own ids (not one a base rule has). They read `policy.lists` and carry their own `min_votes`. |
| `skip` | base rule ids | `[]` | Base rules this scope does not check. Every id must be a base rule's. |

A scope's own `approve` rule runs before the base rules, so it can end the walk before them: that is how a scope is looser. A scope's `reject` or `review` rule is collected with the base ones: that is how it is stricter. To replace the base rules entirely, `skip` all of them. `sender` is the Telegram user id of a post, or the Seerr user id of a request. A `source` value in `when`, like one in a rule, must be the key of a configured source, so a source a scope names cannot be removed from the setup page.

A worked case: Telegram posts with no data are approved, while Seerr requests still wait for it.

```yaml
scopes:
  - id: telegram
    name: Telegram posts with no data are approved
    when: {check: source, any_of: [group, inbox]}
    types:
      movie: {when_data_missing: approve}
      series: {when_data_missing: approve}
```

A concert posted to the `group` source matches on TMDB but has no IMDb parents guide votes: every `imdb.*` rule lacks its data, nothing hits, and under this scope missing data approves, so the item is approved at once with the missing data and the scope as its reasons. A hit (severe violence with enough votes, an adult certification) still reviews or rejects, and a duplicate, a post with no title or a wrong TMDB match still goes to a person: those are findings, not missing data. A Seerr request matches no scope and waits as the base policy says. To let only some rules' data be missing, give those rules `when_missing: approve` instead.

Every decision made under a scope ends with a reason of kind `scope` naming it. The Policy page shows the `scopes` block as it loads (comments left out) and keeps it as written when it saves; scopes are edited in the file. The content check's keyword and genre flags read the base rules only.

Value shapes:

- severity: `none` < `mild` < `moderate` < `severe` (case-insensitive)
- certification: `COUNTRY:rating`, e.g. `US:NC-17`, `GB:18`. A title with no rating in any country the check names is missing data, not a pass, whatever the operator: `when_missing`, else the type's `when_data_missing`, decides. `NR`, `Not Rated`, `Unrated` and `N/A` alone rate nothing, so they count as no rating too. Two things still read them: a list that names one (`any_of: [US:NR]`) hits, and a rule that keeps out whatever is not on its list (`none_of: [US:G, US:PG]` that reviews, rejects or notifies) stops them. `at_least` orders the ratings of one country, and the app knows the order for US, GB, ES, DE, FR, IT, NL, BR, CA, AU, SE, NO, DK and FI. `config check` warns about a threshold the app cannot order. When TMDB lists several ratings for a country, a mild one never hides a strict one. `at_least` takes the strictest it can order. In a rule that reviews, rejects or notifies, `any_of` hits when any of them is listed, and `none_of` hits unless the strictest is listed. In a rule that approves, `any_of` needs the strictest to be listed, and `none_of` needs none to be. `not` swaps the two readings. A rating the app cannot order, such as `Unrated`, counts beside one it can: a title with `PG-13` and `Unrated` does not pass a list that names only `PG-13`, and is missing data for `at_least: US:R`. `NR` and `Not Rated` beside a real rating do not hold a title back, but a rule that names them still finds them. The title section on the item page and the bot show the strictest rating per country, or the last one listed when the app can order none, and the bot's review card shows only ES, US, GB and DE; the item page's rule lines show the ratings that matched or were read for each rule.
- resolution: `480p`, `576p`, `720p`, `1080p`, `2160p` (case-insensitive)
- time: `HH:MM`; `between` may cross midnight (`['23:00', '06:00']`)
- number: int or float

**Signal catalogue.** Fixed in code; each signal is a fetch or a field the app reads. The schema accepts the whole catalogue so the file format does not change as each fetch lands.

| Group (fed by) | Signal | Kind | Operators | Types |
|---|---|---|---|---|
| title (`tmdb`) | `certification` | certification | at_least, any_of, none_of | movie, series |
| | `genre` (TMDB genre ids, or names in `integrations.tmdb.language`) | terms | any_of, none_of | movie, series |
| | `keyword`, `cast`, `crew`, `studio` | terms | any_of, none_of, matches_any | movie, series |
| | `original_language`, `country` | terms | any_of, none_of | movie, series |
| | `year` | number | at_least, at_most, between | all |
| | `runtime_minutes` | number | at_least, at_most, between | movie, series |
| | `rating`, `vote_count` | number | at_least, at_most | movie, series |
| | `adult`, `collection` | bool | is | movie, series |
| | `released` (out somewhere on or before today) | bool | is | movie, series |
| parents guide (`imdb_guide`), voted | `imdb.violence`, `imdb.nudity`, `imdb.profanity`, `imdb.frightening`, `imdb.alcohol` | severity | at_least, at_most | movie, series |
| release | `size_gb` | number | at_least, at_most, between | all |
| | `resolution` | resolution | at_least, at_most, any_of, none_of | movie, series |
| | `release_source` (CAM, TS, WEB-DL, ...), `codec`, `audio_language`, `subtitles` | terms | any_of, none_of | movie, series |
| | `hdr` | bool | is | movie, series |
| | `release_group` | terms | any_of, none_of, matches_any | all |
| | `seeders`, `file_count` | number | at_least, at_most | all |
| | `freeleech` | bool | is | all |
| | `file_extensions` | terms | any_of, none_of | all |
| library | `in_library` | bool | is | movie, series |
| | `already_requested`, `in_download_client` | bool | is | all |
| | `disk_free_gb` | number | at_least, at_most | all |
| context | `source` (source key) | terms | any_of, none_of | all |
| | `sender` | terms | any_of, none_of, matches_any | all |
| | `per_sender_per_week`, `max_active_downloads`, `post_age_hours` | number | at_least, at_most | all |
| | `time_window` | time | between | all |
| books | `subject`, `publisher` | terms | any_of, none_of, matches_any | audiobook, ebook, magazine, comic |
| | `language`, `format` (epub, pdf, cbz, ...) | terms | any_of, none_of | audiobook, ebook, magazine, comic |
| | `pages` | number | at_least, at_most, between | audiobook, ebook, magazine, comic |
| | `issue_newer_than_owned` | bool | is | magazine |
| series | `season_complete` | bool | is | series |
| | `status` (ended, returning) | terms | any_of, none_of | series |
| | `episode_count` | number | at_least, at_most | series |

`release_source` is the release's origin (CAM, WEB-DL); `source` is which configured source the post came from, so every value of a `source` rule must be the `key` of a configured source, or the load fails.

The public default policy, as shipped in `config.example.yaml`: violence at least severe, nudity at least moderate, frightening at least severe (each with `split_vote: 0.40`), and adult certifications (`US:NC-17`, `US:X`, `GB:R18`, `GB:18`), all `on_hit: review`; `auto_approve: shadow`. A film or series that neither the US nor the UK rated is missing data. With `auto_approve: on` it waits 24 hours for a rating and then goes to a person. In shadow mode nothing waits: it goes to a person at once.

#### How a decision is made

The engine is [`checker/policy.py`](../src/vettarr/checker/policy.py), a pure function of the item, its signals and this block. In order:

1. The scope: the first entry of `scopes` whose `when` is true for the item's source, sender and clock gives the type settings and rules below; otherwise the base policy does. Every reason list of a decision made under a scope ends with that scope.
2. A TMDB match a person set on the item's page goes to a person when the post seems to name another title and approving would download the post's own torrent. This holds in every mode. Then a duplicate of something already approved, being searched for after an approval, downloading or done, or a second post of a title still being worked out, goes to a person. Magazines are not compared. The app's own items are asked about once more at the moment an approval is written, for a waiting item too, so of two copies decided at the same time only one is approved: the one that arrived first, unless the other is approved already. Only the same kind counts: a series is compared with series, and in qBittorrent only with the torrents in its own `categories` entry, so the novel a series is based on is not its duplicate. A type with no `categories` entry is compared with every torrent. A title that looks alike is held, because a missed copy is downloaded twice; it passes only when both sides state something that makes them two works:
   - TMDB ids that differ. An id counts when a link or a Seerr request named it, or when its match was confirmed as the title asked for. The same id is the same work, whatever the titles, unless the seasons or episodes differ.
   - For series, seasons that do not overlap. A pack counts with every season it names; a season that is not certain counts as any. Or, when both name single episodes only, no episode in common.
   - For films, years more than one apart.
   - For anything but series, another sequel, part or volume number. `2` and `II` are one number, and a title without one is a first part.
   - For books, authors with no name in common.
3. The type's `mode`: `always` approves, `never` goes to a person. A type in mode `rules` that no rule applies to goes to a person as well.
4. An item with no title goes to a person. When a rule reads the TMDB record or IMDb data (a title signal, an `imdb.*` signal, `status`, `episode_count` or `in_library`), a TMDB match that is not the title the post asked for (another year, a sequel, a remake) goes to a person too: that data would be another title's. Of TMDB's results, an exact title in the post's year comes first, then an exact title one year away, then TMDB's own first result. When two or more exact titles fit the year equally, the item goes to a person, unless one has at least 100 votes on TMDB and every other has fewer than 10. A post with no year needs its exact title to be on one record only. An exact title with fewer than 100 votes also goes to a person when a film or series with 100 or more could be the one meant: the same title one year away, or a longer title that contains it (`Lumo` and `Lumo: The Movie`). For a post with no year, the longer title can be of any year. A title the post's link named by its id is not a match, so it is never doubted.
5. The rules that apply to the type: the scope's own first, then the base rules it does not skip, each in file order. `reject` and `review` hits are all collected; a `notify` hit is recorded and changes nothing; the first `approve` hit ends the walk, but only when no earlier rule reviewed, rejected or lacked its data. A rule that combines conditions (`all`, `any`, `not`) hits when the combination is true; it lacks its data when the combination cannot be settled without a missing part.
6. Any `reject` hit rejects. Otherwise any `review` hit reviews. Otherwise an `approve` hit approves.
7. Otherwise, a rule whose data is missing, or whose integration is off (`unavailable`), holds the item as its `when_missing` says, by default the type's `when_data_missing`: any such rule saying `review` reviews; otherwise any saying `wait` waits, re-checked hourly (every waiting item, each once an hour) until `max_wait_hours` have passed since the item arrived, and then reviews; a rule saying `approve` holds nothing, and its missing data is recorded as a reason. IMDb votes count only from the day after the title came out (the first theatrical, digital, physical or TV release in any country, or the first air date, from TMDB): before that day every `imdb.*` signal is missing, however many votes it has, so the item waits for its first full day out. When everything an item waits for is votes on `imdb.*` signals, in a guide the app could read, and TMDB gives that date, `max_wait_hours` runs from that day instead of from the item's arrival: a film out for years with too few votes goes to a person at once, and a new one gets its first day out plus `max_wait_hours` to gather `min_votes`.
8. Otherwise nothing holds the item: approve.
9. Two things hold whatever the steps above say. While TMDB has not said whether the item is a [film or a series](#formats), it is neither approved nor rejected: it waits until `max_wait_hours`, or goes to a person at once when the type's `when_data_missing` is `review` or a rule sends it there. And [one episode](#one-episode) for which the target would order a whole series is not approved: it goes to a person.

The data a type waits for is exactly what its rules read, under the scope that decides the item: the scope is settled from the item's source, sender and clock before anything is fetched. A policy with no `keyword` rule never waits for TMDB keywords, and the IMDb guide is fetched only while a rule reads an `imdb.*` signal. Lookups that cost a request (Jellyfin, qBittorrent, a search, the linked `.torrent`) run only for the signals a rule of the item's type reads, and never while `auto_approve` is `off`. TMDB for a film or a series, the IMDb guide a rule reads and the check for a copy run under `off` too. A lookup that fails leaves its own signals missing and no other's. An item that waits is decided again every hour, so the costly answers are kept between decisions: a `.torrent`'s file list for good, a search for six hours, the download client's free space for five minutes.

An `approve` rule ends the walk, so a rule after it is not checked when it hits. Put the rules that review or reject first; `config check` warns when one comes after an `approve` rule for the same type.

The item page lists every rule that applied: its limit, what was found, and whether it hit, was clear, had nothing to read, or was not reached. It works that out again from the stored signals, and shows it only when the result is the stored decision. When the rules have changed since, or the item is from a version that did not keep all it needs, the page shows the stored reasons and says so.

What `auto_approve` does with the decision:

| Mode | Approve | Review | Reject | Wait |
|---|---|---|---|---|
| `on` | approved, the search starts | review queue | status `rejected`; the post is never deleted | waits for data |
| `shadow` | review queue, first reason "shadow mode: would have approved" | review queue | review queue ("would have rejected") | review queue ("would have waited") |
| `off` | review queue, first reason "auto-approval is switched off" | review queue | review queue | review queue |

Every decision made in `shadow` raises a `would_have` event, whatever it was. A wait in `shadow` is held for a person at once and is not decided again when the data arrives. Under `off` the lookups that cost a request do not run, so a review that rests only on data nobody fetched (`when_data_missing: review`) also leads with "auto-approval is switched off".

**A policy rejection can be overruled, a person's cannot.** An item the policy rejected never enters the review queue. It shows in the web UI's Inbox under the Decided tab (set the policy outcome filter to `reject` to see only these), and its row and its page have an *Approve anyway* button until a person decides it. Its page also has *Rerun policy*, which decides it again under the rules as they are now. An item that is a request from Seerr or AudioBookRequest has no *Rerun policy*. Once the request was declined or removed there, *Approve anyway* cannot bring it back: the item is rejected again, and says why. With `split_vote` on a rule that rejects, a minority of the votes is enough to reject. Nobody is told about a rejection beyond its `decision` event, so a rule that should not act on a minority belongs on `on_hit: review`.

**A wrong TMDB match can be corrected.** The page of a film or a series that no person has decided (held, waiting for data, or rejected by the policy) has *Wrong TMDB match? Set another*, which takes the address of the title's page on themoviedb.org or a bare id. The item takes that title's id, name, year, ratings, parents guide and poster, its old searches are dropped, and the policy decides it again, duplicates included. Setting a match approves nothing by itself: what the rules say of the new title is what happens, so under `auto_approve: on` a title they clear is approved. Later re-checks, the search and the delivery use the title that was set. The page says that a person set it, to what, and what the post was read as, because the post may still be about another title. When it seems to be, and approving would download the torrent the post itself carries or links to, the item is held for a person, in every `mode`, `always` included. When it is held only now, the reviewers are told, as of any other item. A review card already in a chat approves only the title it showed: after another match is set, it says so and the bot sends the card again. A link of the other kind, an id TMDB does not know and a TMDB that does not answer change nothing. It is not offered for a Seerr request, which names its title itself.

`vettarr rerun` (and the bot's `/rerun`) re-decides the reviews whose first reason is a setting (`off`, `shadow`, a type held by its mode), never one a rule sent to review, and only where the setting has moved since. A review that only `shadow` made counts, also when it says that a rule would have rejected the item. It does nothing while `auto_approve` is `off`. In `shadow` it leaves the shadow reviews this same policy made, and in any mode it leaves an item whose type is still held by its mode, under the base policy and under every scope. Each of those would land where it is. An item it leaves in the queue is not pushed to the reviewers again and raises no second `needs_you` event.

#### What a decision records

Each decided item keeps, beside the 0.11 columns (`auto_decision`, `auto_reasons` as plain text):

- `reasons`: a list of `{kind, rule, text}`. Kinds: `rule` (a rule hit; `rule` is its id), `missing` and `unavailable` (a rule that could not be checked; `unavailable` with no rule is an item whose processing kept failing), `notify`, `duplicate`, `identity`, `type`, `setting`, `shadow`, `expired` (waited `max_wait_hours`), `clear` (what an approval rested on), `scope` (the scope the decision was made under, last among the decision's reasons, with `delivery` reasons added later after it; `rule` is the scope's id), `delivery` (added after the decision: `not delivered`, `already in the library`, `delivered by title`, `sent on a person's approval`, an assumed completion without a torrent hash, and `rejected:` with what the rejection did at the target), `episode` ([one episode](#one-episode) of an unknown season), `unread` (the item's `.torrent` was too large to check, at intake or while deciding, so only a person decides it, whatever `when_data_missing` says).
- `policy_version`: the first 12 hex characters of a SHA-256 over the `policy` block. A release that makes the rules of a policy read the same data otherwise also changes its version. Version 1.7 did so for a policy with a `certification` rule that a title with no age rating used to pass, and for one whose resolution rule reads a list that says `1080P`, which used to match nothing. Learning to order one more rating does not change a version.
- `policy_outcome`: what the policy decided (`approve`, `review`, `reject`, `wait`), which under `shadow` or `off` is not what was done.
- `signals`: the snapshot the decision read, including the per-severity vote breakdown, genre ids, certifications by country (the strictest in `certification`, every one in `_certifications`), the book verdict, and in `_match_set` the TMDB title a person set, with the id matched before and the title the post gave.

Rows decided before this have none of these. Their `auto_reasons` read as reasons of kind `legacy`, which the re-run never takes. Two of them it does take, the two reviews 0.11 made for a setting alone: "auto-approval is switched off" reads as `setting`, and "<type> is not in the auto-approve list" as `type`.

#### Preview impact

`vettarr.checker.policy.preview_impact(candidate, limit=200)` re-evaluates the last 200 items from their stored `signals` under a candidate `policy` block and returns the count per outcome and every item whose outcome would change, with the new reasons. It makes no TMDB, IMDb or catalogue request. Each item is decided as of the moment it was decided, so an item that was waiting then still waits under an unchanged policy, however long ago that was. Rows without stored signals (decided before the policy engine) are counted as not comparable. Each item's scope is picked from its stored snapshot, which holds `source`, `sender`, `time_window` and `post_age_hours`; a snapshot without them matches no scope.

#### Where each signal comes from

| Signals | Read from | Missing when |
|---|---|---|
| title signals | the TMDB record (`/movie` with `release_dates`, `keywords`, `credits`; `/tv` with `content_ratings`, `keywords`, `credits`). `genre` holds the ids and the localised names; `crew` is directors, writers, producers, composer and creators; `cast` the first 20 | no TMDB match, or TMDB did not answer (the reason says which; a request that fails in passing is asked once more); `keyword` also when TMDB lists none, which is silence, not a clean answer |
| `released` | the TMDB record: the earliest theatrical, digital, physical or TV release in any country, against today's date (a festival premiere does not count); the first air date for a series | TMDB lists no such date |
| `year` | the TMDB record, else the post | neither has one |
| `imdb.*` | the parents guide, with the vote breakdown | no IMDb id, not fetched, fewer votes than `min_votes`, or before the title's first full day out |
| `size_gb`, `resolution`, `release_source`, `codec`, `hdr`, `audio_language`, `subtitles`, `release_group`, `freeleech` | the post and the release name in it. `size_gb` counts 1 GB as 1024 MB; `freeleech` is true for "100% Free" or "freeleech"; `hdr` is false for a release name with no HDR tag. `release_source`, `codec` and `audio_language` are read from the post without its title, so the film *Cam* is not a cam copy. `audio_language` and `subtitles` know the words of [`release_words`](#release_words) | the post does not say |
| `seeders` (and `size_gb` the post did not state) | the item's stored search when it is less than six hours old, else the search an approval runs: Prowlarr, then each provider's own search. The numbers are those of the release that would be added. The answer is kept for six hours | the search finds nothing; no release it found is the title that was checked, at a size such a release can have; the post carries or links its own torrent, which is what downloads and which no search describes; no search is configured (`unavailable`) |
| `file_count`, `file_extensions` | the file list of the item's own `.torrent` when it is a [direct add](#direct-adds), else of the `.torrent` the post links to, fetched once with its provider's session | the post links no torrent, the linked torrent could not be fetched, or the direct add is a magnet |
| `in_library` | Jellyfin, by TMDB id (films and series), and Radarr or Sonarr when the type is delivered there | no TMDB match, TMDB did not answer, or a library that was asked does not answer while none says yes |
| `already_requested` | another post of the same title waiting, held for review, approved or on its way | |
| `in_download_client`, `disk_free_gb` | qBittorrent's torrent names; its `free_space_on_disk`, each read at most once in five minutes. A film, series or book already in the download client is a duplicate at step 2 and goes to a person before any rule is read, so an `in_download_client` rule decides magazines only | qBittorrent does not answer |
| `max_active_downloads` | the downloads in progress | |
| `source` | the configured source whose chat the post came from | |
| `sender`, `per_sender_per_week` | the Telegram user id of whoever sent the message; for a forward, who forwarded it; for a [Seerr request](#seerr-requests), the Seerr user id of whoever asked. An audiobook request has none. `per_sender_per_week` counts that sender's items of the last seven days, this one included | nobody sent it (a channel post, an anonymous admin), or the item was read before the sender was stored |
| `post_age_hours` | the time Telegram dates the message, or Seerr or AudioBookRequest the request, against the clock | the item was read before the post time was stored |
| `time_window` | the clock, in the container's time zone | |
| `subject`, `language`, `publisher`, `pages` | the catalogue record (Open Library, then Google Books). Fewer than 3 subjects can match a rule but never show that a subject is absent. See [which record is the book](#release_words) | no confident match, or the lookup failed (the reason names the catalogue) |
| `format` | the post, e.g. `(EPUB, PDF)` | |
| `issue_newer_than_owned` | the issue number, or month and year, against the issues of the same magazine already approved, downloading or done; true when none is owned | the title names no issue |
| `season_complete`, `status`, `episode_count` | the post (`S01E03`, `T01E03` or `1x03` is one episode, with dots, underscores or spaces around it, and so is a daily show's day or `[Group] Some Show - 05`; `S01`, `[PACK]` or a [`release_words.full_season`](#release_words) phrase a season) and the TMDB series record | |

### `release_words`

How a post or a release name says a language, subtitles or a whole season, which brackets in a book's title only name its file format or its edition, and which words make a book's title another work. Three signals read it: `audio_language`, `subtitles` and `season_complete`; the book lookup reads `format_tags`, `edition_tags` and `companion_words`. The block is optional and its defaults are English (`companion_words` has Spanish words too); no group's wording is in code. A list written in the file replaces its default whole, so write the English words too when posts carry both. The word rules are those of [`formats`](#formats): case-insensitive, never inside a longer word, a space matches any run of whitespace, `/.../` is a regular expression. A regular expression here may not capture: write a group as `(?:...)`, with no name, and a flag as `(?i:...)`, never `(?i)`. `config check` refuses the others, because the words of a list run joined into one pattern.

The block is outside `policy`, so changing it does not change `policy_version`: under `auto_approve: shadow`, `rerun` leaves a shadow review this policy made even when new words would read its post differently.

| Field | Type | Default | Notes |
|---|---|---|---|
| `languages` | language code → words | `es: [spanish, spa, esp]`, `en: [english, eng]`, `fr: [french, truefrench, vff, vfq]`, `de: [german, ger]`, `it: [italian, ita]`, `pt: [portuguese]`, `ja: [japanese, jap, jpn]`, `ko: [korean, kor]`, `ca: [catalan]` | The words that name each language. The code (two or three lowercase letters) is what a rule compares: `audio_language: any_of: [es]`. |
| `subtitles` | words | `[sub, subs, subtitle, subtitles]` | A word that opens a list of subtitle languages (`Subs: English, French`). The languages on the rest of that line are the `subtitles` signal and are not counted as audio. |
| `subtitle_tags` | language code → words | `{}` | A tag that alone says the release is subtitled in that language. |
| `full_season` | words | `[complete, '/\bseason\s+\d+\b/']` | A phrase that says the post is a whole season. `[PACK]` and a bare `S01` say so whatever this list holds, and `S01E03` is always one episode. |
| `format_tags` | words | `[mp3, m4a, m4b, epub, pdf, mobi, azw, azw3, cbr, cbz]` | The words a bracket of file formats is made of: `(MP3)`, `[EPUB, PDF]`, `(MP3 - Full Cast)` once `full cast` is listed. A book's title is looked up in the catalogues without such a bracket. A bracket with any other word in it is part of the title. |
| `edition_tags` | words | `['/(?:english\|spanish\|french\|german\|italian\|portuguese\|japanese\|korean\|catalan)\s+edition/', '/(?:\d+(?:st\|nd\|rd\|th)\|first\|second\|third\|fourth\|fifth)\s+edition/', '/(?:revised\|updated\|expanded\|unabridged)(?:\s+edition)?/']` | The words a bracket that names an edition is made of: `(Spanish Edition)`, `(2nd Edition)`, `(Revised and Updated Edition)`, `(Unabridged)`. When Open Library has no record under the whole title, it is asked once more without such a bracket. Titles are compared without it on both sides, but `(2nd Edition)` is not `(3rd Edition)`. Add the words of other languages, e.g. `edición española`. Any other bracket, such as `(Study Guide)`, is part of the title. |
| `companion_words` | words | `[study guide, summary, analysis, workbook, companion, key takeaways, trivia, parody, coloring book, graphic novel, manga, screenplay, abridged, young readers, box set, boxed set, omnibus, trilogy, collection, sequel, guía, resumen, análisis, cuaderno, parodia, novela gráfica, guion, edición infantil, trilogía, edición integral, colección]` | The words that make a title another work than the one it names: `X: A Study Guide` is not `X`. When one full title has such a word and the other does not, there is no match, wherever the word stands. An exact title still matches. Accents, case and punctuation do not count: a regular expression here reads the title in lower case, with spaces for punctuation. `[]` turns the rule off. |

A book's signals come from a catalogue record, so the record must be the same book. When in doubt, there is no match, and the signals are missing:

- The author must agree. A name made only of words shorter than four letters agrees when the catalogue lists the same whole name, of two words or more.
- The numbers in both full titles must agree, subtitle included: `Part Two` is not `Part One`, and it is not a title with no number. `2`, `two`, `second` and `II` are one number, in English and Spanish. A Roman numeral counts after a word such as `Volume`, at the end of a title or of a clause, or in capitals of its own. A year counts only when both titles state one.
- When both titles have a subtitle, the subtitles must agree: `X: The Red Dawn` is not `X: The Black Night`.
- A bracket that only one title has makes it another book: `(Study Guide)`, `(Graphic Novel)`. The exceptions are a number, which the rule above reads, an edition, and words the other title has as its subtitle.
- The exact title comes first. Next comes the exact title without its edition, or one side of `Título = Title`, which states one title in two languages. `X / Another book` is two books, so it is not `X`. Last comes a similar title, and only when no other similar title is left.
- An exact record without subjects never takes those of a record with a subtitle, which can be a study guide. Google Books is asked instead, and only its record of that same title counts. Without subjects there, a `subject` rule has no data.
- Two edition numbers that differ make two books. When the post and the record otherwise each name an edition, and not the same one, the subjects still count, because they describe the work. The language, the publisher and the pages are missing, because they describe the other edition.

Each catalogue has its own request limit. A burst of books can reach it, and the catalogue then answers `http 429`:

- That catalogue gets no request for as long as its `Retry-After` asks. Without a valid one, the pause is 60 seconds. The shortest pause is 2 seconds, and the longest is 24 hours.
- The other catalogue is asked at once, with the same rules for the title and the author. Google Books that is off is never asked.
- When both are paused, the lookup waits for the first one to be back, if that takes 30 seconds or less, and asks it once more.
- When neither can be read, the signals are missing. When both limit requests the reason names both and says so, so it is not about the book.
- An `http 403` from Open Library still ends the lookup. Google Books is not asked.

### `notify`

| Field | Type | Notes |
|---|---|---|
| `url` | secret | An Apprise API `/notify` endpoint or a plain http(s) webhook. Receives every event: decisions, items that need a person, deliveries and tracker session changes. Its presence starts the notifier. |

Every event is a row in the `events` table (`id`, `at`, `kind`, `item_id`, `payload`), whether or not `notify` exists. Kinds: `decision`, `would_have` (shadow mode, or with `dry_run: true` in the payload a write [`dry_run`](#dry_run) did not send), `needs_you` (an item went to the review queue), `guard` (a tracker's session guard opened or closed its cooldown), `cookie_expired` (a tracker session could not be established; a run of 5xx answers opens the same cooldown without it), `bot_added` (an item arrived through a `bot` source), `bot_chat` (a reviewer added the bot to a chat, or the bot left a chat a reviewer added it to or a `bot` source reads; the Setup page offers a chat it joined as a source), `delivered` (an approved item was handed to its target; the payload names the target and, for every target but the download client, the id there), `completed` (the target has the files, completion was assumed without a torrent hash, ABR handed the book to its client, or `deliver` says `none` for the type), `delivery_failed` (the target would not take the item, lost it or stopped answering, no release was found, `deliver` lists no target for its type, or a rejection could not be passed on to the target), `declined` (a Seerr request was declined or removed), `match_set` (a person set an item's TMDB match; the payload has the new and the old title and id), `webhook_test` (Seerr's or AudioBookRequest's test notification reached a seerr or abreq source's webhook). A payload never carries a secret, a cookie or a message's text. Events are written every five seconds, once more when the app stops and at the end of `vettarr rerun`; a batch the database refused is kept and written with the next. The queue is in memory and holds 10,000 events: more than that, or a stop while the database is down, loses events.

With `notify`, each row is POSTed as JSON (under `dry_run` it is a would-have instead, and a would-have of the dry run itself is not reported): the row's fields plus `title`, `body` and `type`, the three fields an Apprise API server reads, so one URL works for both. One attempt per event, 5 s timeout, never retried; a failure is logged at most once an hour, without the URL. After a receiver fails to answer at all (a timeout, a refused connection) nothing is sent for five minutes, so a dead URL does not hold up the event writer; the events of those minutes are in the table and are not sent later. A URL that is not http(s) (an Apprise scheme such as `tgram://`) needs an Apprise API server in between: point `url` at its `/notify/<key>` endpoint.

### `web`

| Field | Type | Default | Notes |
|---|---|---|---|
| `bind` | string | `0.0.0.0` | |
| `port` | 1-65535 | `4850` | |
| `auth.password_hash` | secret | none | Exactly one of `password_hash` or `trusted_header`. The line `vettarr web hash-password` prints; anything else is an error at load. |
| `auth.trusted_header` | string, not empty | none | Header a trusted reverse proxy sets to the signed-in user, e.g. `Remote-User`. |
| `base_url` | http(s) URL | none | The address a reviewer's phone reaches the UI at. With it, every review card the bot sends links to the item's page (`<base_url>/item/<id>`), as a link in the text and as an "Open in vettarr" button. Telegram refuses a button to `localhost` or to a host without a dot, so for such an address the card carries the text link only. When it is `https`, the session cookie is `Secure`. |
| `frame_ancestors` | list of origins | empty | The sites that may show these pages in a frame, e.g. `["https://dashboard.example"]`. Empty: no site may. See [Frames](#frames). |

No `auth` block is valid, and `config check` warns: anyone who reaches the port can approve, reject and change the settings. The app logs the same warning at start and every page shows an `unprotected` badge. Running the UI for development is in [DEV.md](DEV.md).

**A password.** `vettarr web hash-password` asks for the password twice without echo (or reads one line from stdin) and prints one line, `scrypt:<n>:<r>:<p>:<salt>:<key>`. Put it in an environment variable and reference it: `password_hash: ${WEB_PASSWORD_HASH}`. The line has no `$` in it, so a compose `.env` file leaves it alone. The password needs at least 8 characters.

Every page, `/photos` included, then asks for a session. The login page sets a cookie that is `HttpOnly` and `SameSite=Lax`. It is Lax and not Strict so that a link the bot sends, opened from another app, arrives signed in. A session lasts 12 hours and ends with the browser, or 30 days with "Remember this device". The server stores no sessions. It signs the cookie with a key made from two things: the password hash, and a random secret the app writes once to `/data/sessions/web-session.key`, readable by its own user only. So the hash line alone cannot make a cookie, a new password signs every device out, and so does deleting that file. `/data/sessions` is a volume in the image, so the secret outlives an upgrade; when the file cannot be written the secret lives in memory, the start logs a warning, and a restart signs everyone out. Signing out clears the cookie on that device only. Pages behind the sign-in are sent with `Cache-Control: no-store`, so Back after signing out shows nothing.

Five wrong passwords from one address lock that address for 15 minutes, and the page says so; a correct password during the lock is refused too. A try counts when it arrives, before the password is checked, so of many logins sent at once five are checked and the rest are refused. The locks are in memory and a restart forgets them. Behind a reverse proxy every request comes from the proxy's address, so one person's wrong passwords lock the login for everyone, while open sessions keep working. Set the environment variable `FORWARDED_ALLOW_IPS` to the proxy's address and the app reads each client's own address from `X-Forwarded-For`.

**Webhooks are outside the login.** `POST /hooks/seerr/<source key>` and `POST /hooks/abreq/<source key>` ask for no session and no proxy header, in every mode: Seerr and AudioBookRequest call them, not a browser. Each asks for the source's `webhook_secret` instead ([Seerr requests](#seerr-requests), [AudioBookRequest requests](#audiobookrequest-requests)). A reverse proxy that signs people in has to let those paths through without a login.

**A proxy that signs people in.** With `trusted_header`, a request that carries the header comes in as that user and one that does not gets a 401. There is no login page. The app believes whoever reaches the port, so `bind` it where only the proxy can reach it, and have the proxy remove the header from what clients send.

**Requests from other sites.** In every mode, with or without `auth`, the app answers 403 to a POST, PUT, PATCH or DELETE that a browser says another site sent. `Sec-Fetch-Site` must be `same-origin` or `none`. A browser sends no such header over plain http on a LAN address, and there `Origin` must name the host the request went to. A request with neither header did not come from another site's page in a current browser, and passes. A proxy that rewrites `Host` breaks that second comparison, so set `base_url` to the public address and the app accepts that origin as well. This check does not stop DNS rebinding, where a page points its own name at the app's address and so sends a `Host` and an `Origin` that agree. With a password that page has no session cookie and gets nowhere. With no `auth` block nothing stops it, which is one more reason an instance without sign-in belongs where only its operator's machines reach it.

<a id="frames"></a>**Pages in another site's frame.** A site that shows vettarr in a frame can hide it under its own page and make you click Approve without knowing. So every answer says that no site may do that: `Content-Security-Policy: frame-ancestors 'none'` and `X-Frame-Options: DENY`.

**If a dashboard shows vettarr in a frame today, it needs a line in `config.yaml` after the upgrade to 1.7.** Until then the frame stays empty. A plain link from a dashboard needs nothing. Name the dashboard's address, not vettarr's:

```yaml
web:
  frame_ancestors: ["https://dashboard.example"]
```

- Each entry is an origin: `http://` or `https://`, a host name or an IPv4 address, and the port when the address has one. A path, a slash at the end, a `*`, an IPv6 address or anything else is an error at load.
- Only the origins in the list may show the pages. Name only sites you trust: they could trick a click.
- An `http://` entry also lets in the `https://` page of the same host. Browsers read the entry that way. An `https://` entry lets in only `https://`.
- Versions before 1.7 refuse to start on a file with this key. Remove the line before you go back to one. An empty list is not enough.
- With a list, `X-Frame-Options` is not sent, because it cannot name a site.
- With a password, the sign-in works in a frame only when the dashboard is on the same site as vettarr, such as two names under one domain. The browser keeps the session cookie from any other site's frame.
- An instance that runs on environment variables alone has no such list, so no site may show it. Write a `config.yaml` to change that (`config import-env` starts one).

## What starts

| Component | Starts when |
|---|---|
| dry run | `dry_run: true`, or `DRY_RUN=1`; listed first |
| userbot | at least one source of kind `userbot` |
| bot | `telegram.bot_token` is set (it serves reviewers even with no bot source) |
| seerr source | each source of kind `seerr`: its poll always, its webhook when it has a `webhook_secret` and a `web` block exists |
| abreq source | each source of kind `abreq`: its poll always, its webhook when it has a `webhook_secret` and a `web` block exists |
| web | a `web` block exists |
| prowlarr, qbittorrent, radarr, sonarr, seerr, abreq, tmdb, google_books, jellyfin | the block exists and is not `enabled: false`. Without a `google_books` block, Google Books is still asked, without a key |
| imdb_guide | not `enabled: false`, and at least one rule reads an `imdb.*` signal |
| provider `<key>` | each provider; its thank and keep-alive only when enabled |
| delivery | `deliver` maps at least one type to something other than `none` |
| policy | `auto_approve` is `shadow` or `on` |
| notify | a `notify` block exists |

`vettarr.config.components.components(cfg)` returns this list; `config check` prints it.

## Not enforced yet

Nothing today: the code acts on every key the schema accepts. When a key is added before the milestone that implements it, it is listed here until that milestone lands.
