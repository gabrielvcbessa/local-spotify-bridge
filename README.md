# Local Spotify Bridge

Local Spotify Bridge is a small LAN service for devices that should not talk to Spotify directly.
It keeps Spotify credentials in one plugged-in container, polls and caches playback state, emits
updates only when something meaningful changes, and exposes simple local REST and WebSocket APIs.
It can also publish the latest state to MQTT for Home Assistant, knobs, displays, and other local
listeners.

AI coding agents should start with `AGENTS.md`. Cursor, Codex, and Claude Code
adapters are included at `.cursor/rules/repository-guide.mdc`, `AGENTS.md`, and
`CLAUDE.md`; they map the service architecture, MQTT contract ownership, test
gates, security boundaries, and live deployment verification.

## What It Provides

- `GET /v1/state` for passive or active clients that want the cached state.
- `GET /v1/state?refresh=true` to actively query Spotify and update the cache.
- `GET /v1/ws` as a WebSocket stream for local listeners.
- MQTT retained knob snapshots/config and inbound knob commands when enabled.
- Active-device capability metadata, including whether Spotify says volume can be controlled.
- A persisted target Spotify device so knob commands can omit device IDs.
- Compact library endpoints shaped for tiny clients.
- Album art proxy/resizer endpoints, including RGB565 output.
- Playback controls: play, pause, next, previous, seek, volume, and output-device transfer.
- Library endpoints for devices, playlists, playlist songs, and saved songs.

## Spotify Setup

Create a Spotify developer app, set a local redirect URI while generating a refresh token, then put
the long-lived credentials in `.env`:

```bash
cp .env.example .env
```

Required variables:

```dotenv
SPOTIFY_CLIENT_ID=...
SPOTIFY_CLIENT_SECRET=...
SPOTIFY_REDIRECT_URI=http://localhost:8090/v1/auth/callback
PUBLIC_BASE_URL=http://YOUR_SERVER_IP:8090
```

`SPOTIFY_REFRESH_TOKEN` is optional. The bridge can save it into its runtime store after
`/v1/auth/callback`, and the Docker setup persists that store in the `bridge-data` volume.

The refresh token needs scopes for the bridge features you want:

```text
user-read-playback-state
user-modify-playback-state
playlist-read-private
playlist-read-collaborative
user-library-read
user-library-modify
user-read-recently-played   # optional: the recent songs, and going back after a restart
```

## Access Key

Without a key, everyone on the network can control the music, remove the Spotify login and read the
debug pages. The bridge logs one warning about that at startup. To close it, set a long random value:

```dotenv
BRIDGE_API_KEY=...   # for example the output of: openssl rand -hex 32
```

- Needs the key: all `POST` and `DELETE` endpoints, `/debug`, `/v1/debug/*`, and `/v1/auth/login`, because
  whoever finishes a login replaces the stored Spotify account.
- Stays open: `/health`, the read-only state, library and device endpoints, artwork, the knob firmware
  package, and `/v1/ws` (which only sends). The knob keeps working without a key.
- Open endpoints that ask Spotify share a limit for requests without the key: 20 at once, then one every two
  seconds. Above it, states and devices come from memory, and the others answer `429` with `Retry-After`.
- Send it as `X-API-Key: <key>` or `Authorization: Bearer <key>`. A key in a URL is never accepted.
- `/debug` and `/v1/auth/login` show a form for the key in the browser, and then continue. It sets an HttpOnly, SameSite=Strict cookie for 12 hours
  that does not contain the key. Changing the key ends all sessions.

The key does not protect MQTT. Anyone who may publish on the MQTT server can send commands, so use
MQTT accounts as well. The key travels unencrypted over plain HTTP.

Covers are only loaded over https from Spotify's image hosts, by default `scdn.co`, `spotifycdn.com` and
all names below them. Redirects are checked too, and an image may have at most 10 MB. If covers of
some playlists are missing, add their host to `IMAGE_ALLOWED_HOSTS`. That setting replaces the default list,
so repeat the two names.

The Spotify login uses a one-time `state` value. A login has to start at `/v1/auth/login` of this
bridge and finish within 15 minutes, without a bridge restart in between.

### Getting The Refresh Token

1. Create an app at the Spotify Developer Dashboard.
2. Add this redirect URI to the Spotify app settings:

```text
http://localhost:8090/v1/auth/callback
```

3. Start the bridge without `SPOTIFY_REFRESH_TOKEN` set:

```bash
docker compose up --build
```

4. Open this endpoint:

```text
http://localhost:8090/v1/auth/login
```

5. Browser requests redirect to Spotify automatically. API callers still receive JSON with
   `authorize_url`, `redirect_uri`, and `scopes`.
6. Spotify redirects back to `/v1/auth/callback`; the bridge saves the returned runtime credential
   and the callback response reports only token-free metadata.
7. `/health` should show `spotify_configured: true` and
   `spotify_refresh_token_source: runtime` without a restart.

If the bridge runs on another machine, keep the loopback redirect URI and forward the port before
opening the login URL:

```bash
ssh -L 8090:127.0.0.1:8090 <user>@YOUR_SERVER_IP
```

Then open `http://127.0.0.1:8090/v1/auth/login` in your local browser. Spotify redirects to local
port `8090`, and SSH forwards the callback to the bridge.

To disconnect a token paired through the runtime store without editing `.env`:

```bash
curl -X DELETE -H "X-API-Key: $BRIDGE_API_KEY" http://localhost:8090/v1/auth/token
```

This clears the persisted refresh token and cached access token immediately. If
`SPOTIFY_REFRESH_TOKEN` is still set in the environment, the response reports
`env_refresh_token_configured: true` because that token will continue to configure the bridge until
the environment is changed. `/health.spotify_refresh_token_source` reports `runtime`,
`environment`, or `none` so you can tell which token source is currently configuring Spotify.
The debug dashboard uses the token-free `/health.direct_spotify` block for the same pairing view:
it shows pairing availability, token source, credential owner, and confirms whether any token secret
was exposed without rendering the refresh token itself.

If port `8090` is busy, run with another host port and update the Spotify redirect URI to match:

```bash
PORT=8091 docker compose up --build
```

```dotenv
SPOTIFY_REDIRECT_URI=http://localhost:8091/v1/auth/callback
```

## Deployment Stamp

Container deployments are stamped during the Docker build so `/health` and `/v1/knob/config`
prove which bridge build is serving the knob:

```bash
docker compose up -d --build
```

The Dockerfile reads the current checkout's `.git/HEAD` and refs from the build context and bakes
that metadata into the image. To override the stamp explicitly, pass build args/environment values:

```bash
BRIDGE_BUILD_COMMIT=$(git rev-parse HEAD) \
BRIDGE_BUILD_REF=$(git rev-parse --abbrev-ref HEAD) \
BRIDGE_BUILD_SOURCE=environment \
docker compose up -d --build
```

Verify a live bridge after deployment:

```bash
python scripts/verify_live_deployment.py --base-url http://YOUR_SERVER_IP:8090
```

`scripts/deploy.sh` does all of this for a server that runs the Compose project from a Git checkout.
Push the commit first, because the server gets it from its own remote:

```bash
scripts/deploy.sh --host <user>@YOUR_SERVER_IP --path /path/to/project \
  --base-url http://YOUR_SERVER_IP:8090 --dry-run
```

`--dry-run` only checks. Without it, the script:

1. refuses to start if the checkout has local changes, is not on a branch with an upstream, or cannot
   be fast-forwarded to the commit;
2. saves the state file to `backups/<time>/` and tags the running image `spotify-bridge-rollback:<time>`;
3. fast-forwards the checkout, builds and starts;
4. verifies the live commit, and that Spotify, the token source and MQTT are connected again if they were
   connected before.

If a step fails, it returns the checkout and the container to the old commit and checks that this commit
answers. It then prints whether Spotify, the token and MQTT are back. Exit code 2 means that the
rollback could not be confirmed. `.env` and the data volume are not
touched. After success or rollback, `git pull --ff-only` and `docker compose up -d --build` still work.

#### Interrupted Deployment

The computer that runs the script also does the checks and the rollback, so keep it awake and connected
until the end. If it sleeps or loses the connection after `starting`, the new version may run without
having been checked. Then:

1. Open `http://YOUR_SERVER_IP:8090/health`. Look at `build.commit`, `spotify_configured`,
   `spotify_refresh_token_source` and `mqtt_connected`. If all are right, the deployment is complete.
2. Otherwise go back, in the project folder on the server. The script printed these commands with the
   values filled in. They are also in the newest `backups/<time>/version.txt` (`source` is the old
   commit) and in `docker compose config --images` (the image name):

```bash
git reset --keep <old commit>
docker tag spotify-bridge-rollback:<time> <image name>
docker compose up -d --no-build --force-recreate <service>
```

The newest 3 backups and rollback images are kept (`--keep` or `DEPLOY_KEEP`). A backup contains the
Spotify token, so keep that folder private. All options can come from the environment; see
`scripts/deploy.sh --help`.

The verifier fails when build metadata is missing or `unknown`, when the live commit does not match
the current checkout, or when the knob readiness contract is stale.

## Run Locally

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
uvicorn app.main:app --host 0.0.0.0 --port 8090
```

Open:

```text
http://localhost:8090/docs
```

## Run With Docker

```bash
docker compose up --build
```

If your Docker install uses the standalone Compose binary, use `docker-compose up --build`.

With the included test MQTT broker:

```bash
MQTT_ENABLED=true docker compose --profile mqtt up --build
```

The container has a health check: `docker ps` shows `healthy` when `/health/live` answers. It turns
unhealthy when the playback poller stopped or the MQTT server has been unreachable for five minutes.
A Spotify outage does not count. Docker itself does not restart an unhealthy container, so the bridge
ends its own process and `restart: unless-stopped` starts it again (`RESTART_WHEN_UNHEALTHY=true` in the
compose file, off elsewhere): when the event loop is stuck or the playback poller stopped for two minutes,
or when an MQTT connection that worked is gone for 15 minutes. The last happens once, not again and again
while the MQTT server is away. It needs no access to Docker. Logs are
limited to three files of 10 MB per service.

### Upgrade From An Image That Ran As Root

The bridge now runs as user `10001`. The container still starts as root for a moment, gives the files
in the data volume to that user, drops root and then starts the bridge. Nothing has to be done by
hand, and the Spotify login is kept. If the folder cannot be made writable the container stops with a
clear message instead of losing a renewed token later. An older image runs as root and can still read
and write the volume, so going back works too. `DATA_PATH` must be in a folder of its own.

If you mount a host folder instead of the named volume, its files change owner to `10001` as well.

### Dependencies

The image installs the exact versions in `requirements.lock`, with checksums. After a change in
`pyproject.toml`, or to move to newer versions, renew both lock files with [uv](https://docs.astral.sh/uv/)
(add `--upgrade` for newer versions):

```bash
uv pip compile pyproject.toml --universal --python-version 3.11 --generate-hashes -o requirements.lock
uv pip compile pyproject.toml --universal --python-version 3.11 --generate-hashes \
  --extra dev --extra firmware -o requirements-dev.lock
```

Useful MQTT settings:

```dotenv
MQTT_ENABLED=true
MQTT_HOST=localhost
MQTT_PORT=1883
MQTT_KNOB_TOPIC_PREFIX=rotary
MQTT_KNOB_DEVICE_ID=kitchen
MQTT_QOS=1
MQTT_KNOB_ART_SIZE=360
COMMAND_FOLLOWUP_REFRESH_PROFILES_SECONDS=play=0.2,0.6;pause=0.2,0.6;play_pause=0.2,0.6;next=0.2,0.7,1.5;previous=0.2,0.7,1.5;select_source=0.3,0.9,1.8;play_library_item=0.3,0.9,1.8;save_current_track=0.2,0.6;unsave_current_track=0.2,0.6;transfer=0.3,0.9,1.8;play_on_device=0.3,0.9,1.8,3.0
```

Artwork cache settings:

```dotenv
ART_CACHE_MAX_AGE_SECONDS=604800
ART_CACHE_MAX_BYTES=209715200
ART_MEMORY_CACHE_MAX_AGE_SECONDS=86400
ART_MEMORY_CACHE_MAX_BYTES=33554432
```

The disk cache stores final display-ready RGB565 files for up to 7 days by default and prunes
least-recently-used files when it exceeds 1GB. The RAM cache keeps hot RGB565 payloads for up to 1
day by default and also defaults to a 1GB cap. `/health.art_cache` reports the effective limits,
cache path, file count, disk bytes, RAM entries, and RAM bytes.

## Spotify Rate Limits

The bridge centralizes Spotify Web API traffic and adapts its automatic polling when request volume
gets close to a configurable soft threshold. `POLL_INTERVAL_SECONDS` is the minimum playback polling
interval. `SPOTIFY_BACKGROUND_POLL_INTERVAL_SECONDS` is the minimum devices polling interval,
defaulting to 30 seconds while a consumer is active. `SPOTIFY_PLAYLIST_POLL_INTERVAL_SECONDS`
is the automatic playlist/library polling interval and defaults to 2 hours. `SPOTIFY_IDLE_POLL_INTERVAL_SECONDS`
is the shared lower bound for all Spotify polling when no WebSocket client is connected and no recent
MQTT listener activity has arrived, but it never makes a slower poller faster; playlists still use
the playlist interval if it is larger. Listener activity includes retained availability heartbeats,
non-retained commands, and non-retained requests. An `availability` payload with `online:false`
marks the MQTT listener inactive until a fresh command, request, or online heartbeat arrives. Devices
and the sorted playlist index publish MQTT retained updates only when their semantic payload changes.
The retained playlist index is a bounded first window; controllers can request subsequent globally
sorted windows without receiving the full index in one latency-heavy MQTT packet.

The knob can report its display in `availability` as `"display": "active" | "dim" | "off"`. Older
firmware without the field counts as `active` and keeps the normal pace.

| Situation | Playback check | Device list |
| --- | --- | --- |
| Playing, display active or dim | 5 s | active 30 s, dim up to 300 s |
| Playing, display off | 15 s, and just after the track end | up to 300 s |
| Not playing, display active | 5 s | 30 s |
| Not playing, display dim or off | 10, 20, 40, then 60 s | 60, 120, 240, then 300 s |
| No knob and no WebSocket client | 300 s | 300 s |

A command or request from the knob that is newer than its last `availability` message also counts as an
active display. Requests that the knob sends by itself do not count: `library_root`, and `refresh` with
`-reconcile-` or `-boot-refresh-` in its `request_id`. When the display becomes active, or a command starts playback, the bridge checks at once instead of
finishing a long wait. A connected WebSocket client counts as an active display. Rate limits always
come first. `/health.polling.display` shows the display state in use.

Spotify `429 Retry-After` cooldowns are tracked by endpoint group, so a playlist cooldown does not
block `/me/player` now-playing refreshes.
When such a pause would hold a command back for more than 2 seconds, the command is refused at once with
`spotify_busy`, and nothing is sent later. If only the reads have to pause, an accepted command ends with
`"confirmation_reason": "accepted_by_spotify"`.

`/health.polling` reports whether the bridge currently detects active consumers and which active or
idle lower bounds are being used. That makes it easy to confirm whether the bridge is in fast
knob-facing mode or quiet idle mode. `/health.consumers.mqtt_last_activity_at` and
`/health.consumers.mqtt_last_activity` show the activity source that is keeping the bridge active.
`/health.mqtt_connected` and `/health.mqtt_connection` show the actual broker connection state,
including the last connect/disconnect timestamps and reason, so listener activity can be separated
from a dropped MQTT transport.
`/health.mqtt_commands` shows the most recent MQTT command and command result, which is useful when
debugging a button press that reached the bridge but took time to settle through Spotify Connect.
Command results include whether a command was ignored, the reason, whether it was playback-affecting,
and whether a state refresh/publish was forced.
`/health.command_times` has the median and the 95th percentile of the last 200 commands of each type, in ms since the
command arrived: `turn` (the commands before it were done), `sent` (the request left for Spotify), `answered` (first
answer to the knob) and `confirmed` (the player showed the change). `spotify` is the time that Spotify took to accept
it. Commands over REST are not timed.

Useful tuning settings:

```dotenv
POLL_INTERVAL_SECONDS=5
SPOTIFY_BACKGROUND_POLL_INTERVAL_SECONDS=30
SPOTIFY_PLAYLIST_POLL_INTERVAL_SECONDS=7200
SPOTIFY_IDLE_POLL_INTERVAL_SECONDS=300
SPOTIFY_QUIET_POLL_MAX_INTERVAL_SECONDS=60
SPOTIFY_DISPLAY_OFF_POLL_INTERVAL_SECONDS=15
SPOTIFY_QUIET_DEVICES_POLL_MAX_INTERVAL_SECONDS=300
ACTIVE_CONSUMER_TTL_SECONDS=120
DEBUG_TELEMETRY_MAX_EVENTS=20000
DEBUG_TELEMETRY_RETENTION_SECONDS=604800
JOURNAL_DAYS=7
JOURNAL_MAX_BYTES=157286400
SPOTIFY_RATE_LIMIT_WINDOW_SECONDS=30
SPOTIFY_RATE_LIMIT_SOFT_REQUESTS_PER_WINDOW=20
SPOTIFY_RATE_LIMIT_SOFT_RATIO=0.8
SPOTIFY_RATE_LIMIT_BACKOFF_MULTIPLIER=1.25
SPOTIFY_RATE_LIMIT_MAX_POLL_INTERVAL_SECONDS=60
SPOTIFY_RATE_LIMIT_RETRY_AFTER_PADDING_SECONDS=0.5
SPOTIFY_PRELOAD_NEXT_ENABLED=true
SPOTIFY_PLAYLIST_SORT=spotify
SPOTIFY_TRACK_END_REFRESH_PADDING_SECONDS=1
COMMAND_FOLLOWUP_REFRESH_DELAYS_SECONDS=0.25,0.8
COMMAND_FOLLOWUP_REFRESH_PROFILES_SECONDS=play=0.2,0.6;pause=0.2,0.6;play_pause=0.2,0.6;next=0.2,0.7,1.5;previous=0.2,0.7,1.5;select_source=0.3,0.9,1.8;play_library_item=0.3,0.9,1.8;save_current_track=0.2,0.6;unsave_current_track=0.2,0.6;transfer=0.3,0.9,1.8;play_on_device=0.3,0.9,1.8,3.0
```

`SPOTIFY_PLAYLIST_SORT=spotify` preserves Spotify's playlist order from `/me/playlists`.
`SPOTIFY_PLAYLIST_SORT=alpha` sorts the full retained playlist index alphabetically by title.
While a consumer is active, playback polling also looks at `progress_ms` and `duration_ms`; if the
current track should finish before the next normal poll, the bridge wakes just after the expected
track end. `SPOTIFY_TRACK_END_REFRESH_PADDING_SECONDS` controls that small settle delay. When no
consumer is active, `SPOTIFY_IDLE_POLL_INTERVAL_SECONDS` remains the lower bound.
`COMMAND_FOLLOWUP_REFRESH_PROFILES_SECONDS` overrides the fallback follow-up refresh delays per
command type, which lets quick play/pause updates settle faster than queue-changing or device-changing
commands.

`/health` includes `rate_limit` diagnostics with the current rolling-window request count, adaptive
poll interval, and any active `Retry-After` wait. Spotify does not publish one universal numeric
quota for every app, so treat `SPOTIFY_RATE_LIMIT_SOFT_REQUESTS_PER_WINDOW` as a conservative local
pressure threshold and tune it if `/health.rate_limit.near_threshold` is frequently true.
It also includes the MQTT `protocol` block and backend `capabilities`, so setup and QA tools can
confirm the active backend, transport, library/device/art support, and schema compatibility without
subscribing to retained MQTT config first.

## Debug Dashboard

The bridge includes a local dashboard for request visibility:

```text
GET /debug
GET /v1/debug/status
GET /v1/debug/requests
GET /v1/debug/events
```

`/debug` is a browser page for local operations. It shows the current polling mode, detected
consumers, target readiness, the advertised backend contract, the most recent MQTT command/result,
recent events, and grouped counts for these periods: `1h`, `3h`, `6h`, `12h`, `1d`,
`3d`, and `7d`. Summary rows are clickable: selecting a Spotify request type or MQTT topic opens a
detail view with the latest matching events, status, and a capped response/payload preview. Recent
events are paginated and filtered by the selected period.

The dashboard records two log streams:

- `spotify_api_request`: actual Spotify Web API calls by method and endpoint, including status,
  latency (mean, median, 95th percentile), errors, requests cancelled by the bridge itself, `Retry-After`, rate-limit wait time, and a capped response preview.
- `mqtt_posting`: MQTT publish attempts by topic, including retained duplicate skips, payload size,
  QoS, retain flag, and a capped payload preview.

Telemetry is in-memory and private to the bridge process. `DEBUG_TELEMETRY_MAX_EVENTS` caps the ring
buffer size and `DEBUG_TELEMETRY_RETENTION_SECONDS` controls how long events stay available. The
defaults keep up to 20,000 events (about 12 MB) for at most 7 days. Song and playlist ids are left out of the row
names, so all songs share a row.

### Journal

The counters above are gone after a restart. The journal is on disk, in `journal/` next to `DATA_PATH`, and keeps seven
days, so that a problem can be looked at afterwards. Only the bridge can read the files; the endpoint needs the key.

```bash
curl -H "X-API-Key: $BRIDGE_API_KEY" "http://localhost:8090/v1/debug/journal?last=30m"
curl -H "X-API-Key: $BRIDGE_API_KEY" "http://localhost:8090/v1/debug/journal?last=7d&problems=true"
curl -H "X-API-Key: $BRIDGE_API_KEY" "http://localhost:8090/v1/debug/journal?since=2026-12-29T10:15&until=2026-12-29T10:25"
```

Also `about` (one press, by its request id), `what` (repeatable), `contains`, `limit` and `form=json`. A `!` marks a problem.

| `what` | |
| --- | --- |
| `pressed`, `asked` | a command or a request of the knob, as it came |
| `spotify` | each request to Spotify: speaker, body, status, time; the answer when it changed something or failed |
| `not_sent`, `no_player`, `already_so` | the bridge held a request back, looked for a speaker after a 404, or found the wish already true |
| `answer`, `told`, `timing` | the full answer to the knob, other messages by name, and how long each step took |
| `player`, `speakers`, `chosen`, `status`, `knob` | what Spotify, the bridge or the knob says, each time it changes |
| `failed`, `look_failed`, `warning`, `http`, `mqtt` | errors with their place in the code, HTTP requests that change something or fail, the MQTT link |
| `started`, `stopped`, `lost` | the bridge itself, with its version, and entries that were too many |

`about` ties together everything that one press caused. Passwords, keys and tokens are taken out, and of an HTTP request
only the path is kept. `JOURNAL_DAYS=0` turns it off; `JOURNAL_MAX_BYTES` (150 MB) lets the oldest hours go earlier.

## REST API

```bash
curl http://localhost:8090/health
curl "http://localhost:8090/v1/state?refresh=true"
curl http://localhost:8090/v1/devices
curl http://localhost:8090/v1/playlists
curl http://localhost:8090/v1/playlists/{playlist_id}/tracks
curl http://localhost:8090/v1/saved-tracks
curl http://localhost:8090/v1/library/playlists
curl http://localhost:8090/v1/library/playlists/{playlist_id}/tracks
curl http://localhost:8090/v1/library/saved-tracks
curl http://localhost:8090/v1/knob/library/playlists
curl "http://localhost:8090/v1/knob/snapshot?refresh=true&art_size=360&art_format=rotary-lvgl"
curl "http://localhost:8090/v1/knob/snapshot?refresh=true&art_size=240&art_format=rotary-lvgl"
curl "http://localhost:8090/v1/art/current.jpg?size=180"
curl -o current.rgb565 "http://localhost:8090/v1/knob/art/current.rgb565?size=360&format=rotary-lvgl&variant=player-bg"
curl -o current-240.rgb565 "http://localhost:8090/v1/knob/art/current.rgb565?size=240&format=rotary-lvgl&variant=player-bg"
```

`/v1/playlists`, `/v1/playlists/{id}/tracks`, and `/v1/saved-tracks` remain raw Spotify pass-through
endpoints. Prefer the `/v1/library/...` endpoints for knobs; they return compact items with `id`,
`uri`, `title`, `subtitle`, `image_url`, `duration_ms`, `track_count`, and related small-client fields.

Target device examples:

```bash
curl http://localhost:8090/v1/target
curl http://localhost:8090/v1/target/verify
curl -X POST -H "X-API-Key: $BRIDGE_API_KEY" http://localhost:8090/v1/target \
  -H "content-type: application/json" \
  -d '{"device_name":"Living Room Speaker","transfer_playback":true,"play":true}'
```

Control endpoints can omit `device_id`: the command then goes to the speaker that plays, also when another one is the
stored target. Spotify alone decides whether there is a player. The stored target, the device list and the last look
never refuse a command, because each of them can be older than the music. They count only after Spotify answered that
nothing plays; then the bridge looks for the speaker in a new device list, or says why there is none. Music never
starts in the room of the stored target because of that.
`GET /v1/target` also returns a `readiness` block with the resolved device, current risks, volume
support, and whether the target is safe for live control. Requests that transfer playback while
setting a target are refused before calling Spotify when the target cannot be resolved to a real
device ID or Spotify marks it restricted. `GET /v1/target/verify` is the stricter setup/QA gate for
live control proofs: it returns 409 unless the stored target is resolved, unrestricted, active,
volume-controllable, and not at zero volume.

Control examples:

```bash
curl -X POST -H "X-API-Key: $BRIDGE_API_KEY" http://localhost:8090/v1/control/pause
curl -X POST -H "X-API-Key: $BRIDGE_API_KEY" http://localhost:8090/v1/control/next
curl -X POST -H "X-API-Key: $BRIDGE_API_KEY" http://localhost:8090/v1/control/play \
  -H "content-type: application/json" \
  -d '{"context_uri":"spotify:playlist:..."}'
curl -X POST -H "X-API-Key: $BRIDGE_API_KEY" http://localhost:8090/v1/control/transfer \
  -H "content-type: application/json" \
  -d '{"device_id":"...","play":true}'
```

MQTT commands move through `pending`, `accepted`, and `confirmed` phases. `accepted` means Spotify
accepted the API operation, but the retained status remains pending until fresh playback state
proves the requested track, playing state, volume, mode, or device change. The bridge
retries at the command-specific checkpoints and returns `state_confirmed:false` if Spotify never
converges, allowing firmware to roll back its optimistic preview. `transfer` also refreshes the
retained devices topic. Tune the confirmation checkpoints with
`COMMAND_FOLLOWUP_REFRESH_DELAYS_SECONDS` and `COMMAND_FOLLOWUP_REFRESH_PROFILES_SECONDS`.

Volume, play, pause, seek, shuffle and repeat go straight to Spotify, to the speaker that plays. The device list is
asked only after a 404. Each look asks
the player alone, and only the last answer is published. A newer volume ends the check of an older one, whose
result then has `"confirmation_reason": "superseded_by_newer_volume"`.

Spotify can accept a volume and name the old one for longer than the looks last. The result is then
`"state_confirmed": true` with `"confirmation_reason": "accepted_not_seen_yet"`, and `state` shows the asked volume for
up to 30 seconds instead of the old one. A third value or another speaker counts at once. If the old volume is still
there at the end, `state` gets it without another result. A volume that moved and is at most 2 from the asked one is
confirmed, because some speakers round; `state` has the value of the speaker.

Of several quick "play" and "pause" only the last one counts. One that has a later one behind it in the line is not
sent, and its result has `"reason": "superseded_by_newer_switch"`; a running one stops its check. No state is published
for them, so a client never sees the steps between.

Spotify refuses "play" while music plays, and "pause" in silence. When the player already is as asked, the command
counts as done.

Like and unlike are done when Spotify has accepted them: `state`, then a result with `"state_confirmed": true`,
`"confirmation_reason": "accepted_by_spotify"` and `track_saved`. The bridge asks after 2, 6 and
15 seconds whether it arrived, because Spotify's list can deny an accepted like for a while, and takes the heart back
in `state` if the last answer still says so. Until then no other answer changes it. An unlike takes every known id of
the recording out of the list.

`next` and `previous` by MQTT have their own way, in `app/skips.py`, and the profiles only count for their REST
calls:

- Skips that wait in line are sent one right after the other, in the order in which they came. One check follows the
  last. Another command between them, such as the volume, keeps its place, and the skip before it is checked first.
- They go to the speaker that plays, without a question before. If Spotify says that there is no player, the skip did
  not happen; the device list is asked, once for all of them, and the skip is sent to the speaker that it shows.
- A skip with a lost answer or a server error is never sent again, because it could skip two songs.
- When Spotify refuses `previous` because no song comes before the current one, that song starts again from the
  beginning, as players do. Only when Spotify refuses that too does the command fail.
- The check asks only for the player, at once and then after pauses of 0.3, 0.3, 0.3, 0.5, 0.5, 0.8, 0.8 and 1 second,
  for at most 10 seconds, or about 2.5 seconds when another command waits. When the right song is there, its saved
  state and its queue are asked at the same time, and then the state is published. The old song and the songs on the
  way are not published, and the regular poll waits.

Lightweight retained `control_state` and `state` payloads publish before RGB565 artwork generation.
Artwork is produced asynchronously and remains keyed by the advertised track/art version, so image
work cannot delay command confirmation or overwrite a newer track's artwork.

For low-power MQTT controllers, keep the listener heartbeat separate from richer telemetry. The M5
StopWatch firmware should publish a minimal retained `availability` heartbeat comfortably inside
`ACTIVE_CONSUMER_TTL_SECONDS` while awake, for example every 30-60 seconds with the default 120-second
TTL. Telemetry can stay slower or idle-aware because any incoming command or request also refreshes
listener activity immediately.

When `SPOTIFY_PRELOAD_NEXT_ENABLED=true`, playback refreshes also make a best-effort request to
Spotify's queue endpoint and expose the first upcoming track as `next_track` in `/v1/state`,
`/v1/knob/snapshot`, WebSocket, and MQTT state payloads. This is advisory preload data: queue,
shuffle, repeat, and Connect device behavior can change before the next command lands, so firmware
should treat `next_track` as optional. Up to three songs after it, from the same answer, are in `upcoming`.

Artwork endpoints:

```text
GET /v1/art/current.jpg?size=180
GET /v1/art/current.rgb565?size=180&swap=lvgl&variant=player-bg
GET /v1/knob/art/current.rgb565?size=360&format=rotary-lvgl&variant=player-bg
GET /v1/knob/art/current.rgb565?size=240&format=rotary-lvgl&variant=player-bg
GET /v1/knob/art/test-pattern.rgb565?size=360&format=rotary-lvgl
GET /v1/knob/art/test-pattern.rgb565?size=240&format=rotary-lvgl
GET /v1/art/proxy.jpg?url={spotify_image_url}&size=180
GET /v1/art/{spotify_image_id}.rgb565?size=180&swap=lvgl&variant=player-bg
```

The RGB565 covers are made on request. After a request the bridge also makes those of the next songs ahead, until
nobody has asked for one for a day.

The JPEG endpoints return resized square JPEGs. The RGB565 endpoints return display-ready square
raw RGB565 bytes after center crop, resize, player-background tuning, and a baked uniform dark
overlay. The generic art endpoints still accept `swap=lvgl` for compatibility; the knob endpoint uses
`format=rotary-lvgl`, meaning the bytes are already in the exact layout Rotary OS writes into
`lv_img_dsc.data`. `swap=none` on generic endpoints returns big-endian RGB565.
`variant=player-bg` applies the final knob player background recipe: no transparent zones, no
gradients, no partial masks, reduced saturation, preserved contrast, and a roughly 45-60% black
overlay baked into the pixels.

The knob-oriented endpoint is:

```text
GET /v1/knob/art/current.rgb565?size=360&format=rotary-lvgl&variant=player-bg
```

Response headers:

```text
Content-Type: application/octet-stream
X-Image-Width: 360
X-Image-Height: 360
X-Image-Format: rgb565
X-Image-Byte-Order: rotary-lvgl
X-Image-Target: rotary-os-lvgl-image-source
X-Image-Variant: player-bg
X-Image-Version: sha256-of-source-art-and-processing-options
X-Image-Hash: sha256-of-final-processed-art-bytes
Cache-Control: public, max-age=86400
```

For `size=360`, the payload is exactly `360 * 360 * 2 = 259200` bytes. For `size=240`, the payload
is exactly `240 * 240 * 2 = 115200` bytes. Processed artwork is cached under the bridge data
directory by Spotify image id and transform options, and also held in RAM while hot.

For display diagnostics, request:

```text
GET /v1/knob/art/test-pattern.rgb565?size=360&format=rotary-lvgl
```

The diagnostic payload is red, green, blue, white, and black vertical bars in the same byte order as
normal knob artwork, so firmware can distinguish channel swaps, byte flips, and brightness mistakes
without waiting for album art.

`GET /v1/state` includes these artwork fields when current album art is available:

```json
{
  "album_art_url": "https://i.scdn.co/image/...",
  "album_art_id": "ab67616d0000b273adfc1ac5836f96adac580271",
  "knob_art_url": "http://YOUR_SERVER_IP:8090/v1/knob/art/current.rgb565?size=360&format=rotary-lvgl&variant=player-bg",
  "knob_art_version": "ab67616d0000b273adfc1ac5836f96adac580271"
}
```

The knob should compare `knob_art_version`; if unchanged, it can skip fetching art again.

## Song Pictures

Six JPEG files for each cover, for a round 466 x 466 display. The numbers are from 40 ordinary album covers:

| Name | Size | What | Typical | Limit |
| --- | --- | --- | --- | --- |
| `cover` | 466 x 466 | the cover as it is | 70 kB | 85 kB |
| `held` | 466 x 466 | the cover for a dark bedroom: the 97th percentile of its luminance is at most 0.24 | 39 kB | 45 kB |
| `light` | 466 x 232 | the cover as a light at the foot of the glass, a little out of focus, black outside; the last row is the last row of the glass | 20 kB | 35 kB |
| `glow` | 466 x 232 | the same picture as `light` | 20 kB | 35 kB |
| `tile` | 120 x 120 | the whole cover, small; mean luminance at most 0.30, 98th percentile at most 0.75 | 13 kB | 20 kB |
| `full` | 233 x 233 | the cover over the whole glass, more out of focus, at half its size | 12 kB | 18 kB |

All six are about 170 kB, and rarely more than 210 kB. `held` is only for bedrooms.

The `kind` tells how to show the song:

- `glow`: one picture is all there is, so the device loads `glow` and nothing else. Every cover is of this kind now.
- `band` and `tile`: earlier drawings, where `light` and `glow` were different. A device may still know them.

Every cover is drawn at the same size, with the same edge and the same blur, so the light does not change its
size from song to song. The blur is a share of the cover's width: 1 % for `light`, where no title stands on it, and
2 % for `full`, where one does (`BLUR` in `app/cover_light.py` and `app/cover_full.py`).
Toward the edge of `light` only the brightness falls: the cover stays as clear there as at the foot.

`full` is another way to show any kind, instead of `light`, `glow` and `tile`. The device enlarges it to
466 x 466 bilinearly and adds the edge of the glass, which is the same for every cover. Text in the middle keeps
a contrast of about 5:1 or more on it, and 7:1 for an ordinary cover.

```text
GET /v1/knob/pictures/<image_id>.json
GET /v1/knob/pictures/<image_id>/<name>.jpg?v=<version>
```

`image_id` is the `album_art_id` of the song. The JSON has the `kind`, and for each picture `path`, `version`, `width`, `height` and
`bytes`. Use the `path` from there: with the right `v` the answer may be kept forever. Every answer has a strong `ETag`; `If-None-Match`
gives 304.

The bridge makes the pictures ahead for the current, the next and the previous song, and then for up to three songs
after the next one. While a playlist plays, each new song needs at most one new cover, none on the same album; a new
playlist needs up to five. This takes about half a
second for one cover, more on a slow server. A request for pictures that do not exist yet waits for them: the
JSON for all of them, a JPEG only for itself. `full` is drawn first and is done after a sixth of the time. A device
that shows it can therefore ask for `/v1/knob/pictures/<image_id>/full.jpg`, without `v`, as soon as a song
appears, and for the JSON after that. The `state` in `scene` is `ready` only when all six are there.

Every JPEG has the `kind` of the cover, as in the JSON, in the header `X-Picture-Kind`. The header is missing while
the kind is not known: `full` and `cover` are drawn before it, so their first answer for a new cover may be without
it. The JSON always has it. Every JPEG has a `Content-Length`, and the connection stays open for the next request,
until nothing was asked for 5 seconds.

The current song goes before all others: a neighbour that is being drawn is given up for it, and made again later.
Status 502 or 503 comes with `Retry-After`; a failure is not tried
again for a minute. While the song is current, next, previous or upcoming the bridge then tries again by itself, with
growing pauses, and `scene` tells when it worked.

The JPEGs are baseline. `light`, `glow` and `full` have full colour resolution, and are at most 2 of 255 (`full`: 3) away from the
drawing in the mean of 8 x 8 pixels, so a 4 x 4 ordered dither to RGB565 shows no bands. Next to the edge of
the light a few black pixels can decode to values up to 4.

One process with low priority does the drawing, one cover at a time. It stays for the next cover (60 to 90 MB),
and is ended after 15 minutes without one. A cover that takes longer than `COVER_PICTURES_TIMEOUT_SECONDS` ends it
too; so do 500 covers or more than 256 MB, and the next cover starts a new one. Results stay in `cover-pictures/` next to `DATA_PATH`, up to
`COVER_PICTURES_CACHE_MAX_BYTES`, and the least recently used go first. `/health.cover_pictures` shows the state;
`last_seconds` is the time for the last cover without its download, and `worker` tells about the process.

The drawing is in `app/cover_light.py` alone. To replace it, keep `make_light(cover, face=None)`, `TILE` and
`RECIPE_VERSION`; a new version makes every picture again. The constant `TILE` is the side of the tile and part
of that version. The device takes the size from the JSON. `app/cover_full.py` draws `full`, and is replaced in
the same way with `make_small(cover)` and its own `RECIPE_VERSION`.

The bridge does not look for faces. The drawing can use a face box, and works without one.

To see how long the drawing takes on a machine, also inside the container:

```bash
python scripts/cover_timing.py
docker exec -i <container> python - < scripts/cover_timing.py
```

To judge the pictures for covers of your own:

```bash
python scripts/cover_sheet.py path/to/covers sheet.png
```

## Knob Snapshot

The easiest firmware endpoint is:

```text
GET /v1/knob/snapshot?refresh=true&art_size=360&art_format=rotary-lvgl&art_variant=player-bg
```

It returns one compact render payload with deterministic hashes:

```json
{
  "version": 42,
  "payload_hash": "sha256-of-render-relevant-fields",
  "playback_hash": "sha256-of-track-play-state-device-volume-modes",
  "art_hash": "sha256-of-current-knob-art",
  "is_playing": true,
  "progress_ms": 12345,
  "duration_ms": 180000,
  "track": {
    "id": "spotify-track-id",
    "uri": "spotify:track:...",
    "title": "Song name",
    "artists": ["Artist 1", "Artist 2"],
    "artist_text": "Artist 1, Artist 2",
    "album": "Album name"
  },
  "next_track": {
    "id": "next-spotify-track-id",
    "uri": "spotify:track:...",
    "title": "Next song name",
    "artists": ["Artist 3"],
    "artist_text": "Artist 3",
    "album": "Next album name",
    "duration_ms": 181000,
    "album_art_id": "next-spotify-image-id",
    "album_art_url": "https://i.scdn.co/image/...",
    "art": {
      "id": "next-spotify-image-id",
      "version": "sha256-of-source-art-and-processing-options",
      "url": "http://bridge.local:8090/v1/art/next-spotify-image-id.rgb565?size=360&swap=lvgl&variant=player-bg",
      "width": 360,
      "height": 360,
      "format": "rgb565",
      "byte_order": "rotary-lvgl",
      "content_length": 259200
    }
  },
  "previous_track": {
    "id": "previous-spotify-track-id",
    "uri": "spotify:track:...",
    "title": "Previous song name",
    "artists": ["Artist 0"],
    "artist_text": "Artist 0",
    "album": "Previous album name",
    "duration_ms": 179000,
    "album_art_id": "previous-spotify-image-id",
    "album_art_url": "https://i.scdn.co/image/...",
    "context_uri": "spotify:playlist:...",
    "album_uri": "spotify:album:...",
    "art": {
      "id": "previous-spotify-image-id",
      "version": "sha256-of-source-art-and-processing-options",
      "url": "http://bridge.local:8090/v1/art/previous-spotify-image-id.rgb565?size=360&swap=lvgl&variant=player-bg",
      "width": 360,
      "height": 360,
      "format": "rgb565",
      "byte_order": "rotary-lvgl",
      "content_length": 259200
    }
  },
  "context": {
    "type": "playlist",
    "uri": "spotify:playlist:...",
    "id": "spotify-playlist-id",
    "name": "Playlist name once resolved",
    "display_name": "Playlist name once resolved, otherwise Album name",
    "fallback_name": "Album name"
  },
  "device": {
    "id": "spotify-device-id",
    "name": "Living Room Speaker",
    "type": "Smartphone",
    "is_active": true,
    "is_restricted": null,
    "can_control_playback": true,
    "can_skip_next": true,
    "can_skip_previous": true,
    "volume_percent": 42,
    "volume_control_supported": true
  },
  "modes": {
    "shuffle": false,
    "repeat": "off"
  },
  "art": {
    "id": "spotify-image-id",
    "version": "sha256-of-source-art-and-processing-options",
    "hash": "sha256-of-final-processed-art-bytes",
    "variant": "player-bg",
    "url": "http://YOUR_SERVER_IP:8090/v1/knob/art/current.rgb565?size=360&format=rotary-lvgl&variant=player-bg",
    "width": 360,
    "height": 360,
    "format": "rgb565",
    "byte_order": "rotary-lvgl",
    "content_length": 259200
  },
  "server": {
    "ok": true,
    "spotify_configured": true,
    "updated_at_ms": 1783301820991
  },
  "upcoming": []
}
```

An episode of a podcast has the same fields as a song: the name of the show is in `artists`, `artist_text` and
`album`, and the picture is that of the episode or else of the show. It cannot be liked: `saved` is `null`, or left
out for a song beside the playing one, and `save_current_track` is refused with `not_allowed`. The `uri` tells an
episode (`spotify:episode:...`) from a song.

When something plays that Spotify does not name, `id` and `art` are `null`, and so are the songs before and after it.
The title then says what kind of thing it is: `Advertisement`, `Podcast`, `Unknown song` or `Unknown audio`.

`control_state` has `smart_shuffle`, `true` or `false`, next to `shuffle` when Spotify sends it. Spotify does not
document this field and offers no way to set it. If `shuffle_set` does not change the player, the result says so.

`shuffle_locked` and `repeat_locked` are `true` while Spotify lets nobody change the switch, `false` when it does, and
are left out when it does not say. When a playlist ends and Spotify goes on with similar songs, both are locked until
a playlist or an album is started again: `shuffle_set` and `repeat_set` are answered with `not_allowed`.

Firmware behavior:

- `payload_hash` changes when anything render-relevant changes.
- `playback_hash` changes when track text, optional `next_track`, `previous_track` or `upcoming`, context
  id/name/display name, play state, device, volume, shuffle, or repeat changes.
- `art.version` changes when the source art id or processing recipe changes.
- `art.hash` and top-level `art_hash` are the SHA-256 of the final processed RGB565 bytes.
- If both `art.version` and `art.hash` are unchanged, do not fetch `art.url` again.
- If `device.can_control_playback` is `false`, show state but avoid commands.
- If `device.volume_control_supported` is `false`, do not send volume commands.
- `next_track` is optional advisory preload data from Spotify's queue endpoint. It may be `null` and
  should not be treated as a promise that the next command will play that exact track.
- The queue can name another edition of a song than the one Spotify plays, with another id and cover. The bridge
  asks once for each new next song (`GET /tracks/{id}` with a market), not while Spotify limits requests, and
  remembers the last 500 answers and what really played. `next_track` can therefore change shortly after a new
  song. Library lists get the title and cover of the played edition and keep their own `id` and `uri`, with which
  they must be started. Two editions of a recording count as one song for `previous_track`.
- A song that was announced under one id and plays under another one keeps the announced id, title, artists, album and
  cover, when Spotify proves that both are the same: with `linked_from`, or with an equal ISRC (`external_ids`) in the
  queue and in the player. Both fields can be missing; then the played song is shown.
- `previous_track` is the song before this one, to show on the way back. Spotify does not tell it, so the bridge
  remembers the last 20 songs of the same playlist or album; see [Going Back](#going-back). It is advisory, never
  the current song, and `null` when the bridge knows none.
- `next_track`, `previous_track` and each entry of `upcoming` have `"saved": true` or `false`, whether the song is liked.
  The key is missing when the bridge does not know. All of them come from one request.
- `upcoming`, the last field, lists 0 to 3 songs that come after `next_track`, in order and with the same fields except
  `art`, so that the knob can show each song of several quick steps. An empty or missing list means that they are not known.
  - They come from the queue request that finds `next_track`; the bridge sends no other for them. The list ends before
    the first entry that is no song, or that repeats the playing song or one already listed. It is empty when Spotify
    does not say to which song the queue belongs.
  - It always belongs to the `track` of the same message. The bridge never announces a song before Spotify plays it.
    Right after a "next" the message can still have the old song with its old list, or the new song with what comes
    after it in an older queue, or with an empty list until the queue is there.
  - Their pictures are in `upcoming` of the [`scene`](#scene) message.
  - Another edition is shown only when the bridge knows it already; it asks when the song is the next one.
  - Songs that were skipped faster than the bridge looked become `previous_track` as if they had played.
- With `repeat` on `context` and shuffle off, the first songs of the playlist or album follow its last one in `next_track`
  and `upcoming`, when the bridge knows them. It sends no request for this. It knows them from the first page of a song
  list (`playlist_tracks`), from a playlist that `select_source` started, or because the list began again before. From
  what played, only the first song counts until a second time confirms the others, because a queue does not tell which
  songs somebody added. They are forgotten after a day, after a restart, and when the playlist changes. Otherwise
  `next_track` is `null` on the last song.
- After a step back, `next_track` is the song just left, until Spotify's queue says what really comes next.
- Use `context.display_name` for UI text. The server resolves playlist names when possible and falls
  back to album name for non-playlist or unresolved contexts.
- A name in capitals, or with words about the edition, comes a second time in a clean form: `display_title` and `display_artist` in `track`,
  `next_track`, `previous_track`, each entry of `upcoming` and at the top of `control_state`; `display_title` in `context`; `display_name`
  for playlists and songs in library lists (songs also `display_artist`), and for the playlist a page belongs to.
  These fields are there **only when they differ**: without one, show the real name. The real names stay as Spotify
  sends them, and only they belong in commands and comparisons. `scene` has no such names.
  - Only a part in capitals changes; parts end at " - ", brackets and "/". `Noite - AO VIVO` gives `Noite - Ao Vivo`.
  - Capitals stay for known abbreviations (`MC`, `DJ`, `MTG`, `BH`, `DNA`), words without a vowel, words with a
    digit, initials with dots and Roman numerals. So `HUMBLE.` gives `Humble.`, and `DNA.` stays. A whole name that
    is one word of at most four letters stays too (`ABBA`).
  - An artist of one word stays (`ANAVITÓRIA`), also after "feat."; longer ones change (`MC HARIEL`, `MC Hariel`).
  - Songs and albums lose words that only name the edition, in brackets or after " - ": remaster (with a year),
    single, album, mono, stereo or radio version or edit, deluxe, bonus track; also in Portuguese and Spanish.
    `(feat. X)`, `(ft. X)`, `(com X)` and `(with X)` go when every X is in the artist line. What names another
    recording stays: Ao Vivo, Live, Acoustic, Remix, Instrumental, Demo, Sped up. So
    `Canto do Mar (feat. Davi Luz) - Ao Vivo` gives `Canto do Mar - Ao Vivo`. Playlist names keep all their words.

#### Going Back

A change to the last song of the history is a step back; every other change in the same playlist or album adds
the song that was left. A new playlist or album starts a new history. After a restart, the bridge asks once for
the recently played songs and takes those of the present playlist or album. This needs the scope
`user-read-recently-played`; without it, the history fills again with the next songs.

After several quick `next` and `previous` by MQTT, the bridge counts the steps on the songs it knows before and after.
The skipped songs join the history, also when Spotify plays an edition with another name. If a burst goes further
than the known next songs, `previous_track` is `null` and the history starts again.

The guess can be wrong. After a song was picked by hand, Spotify goes back in the order of the playlist, and
after shuffle was switched, in a new order. A song from the queue is not a step on Spotify's way back either. The
state then shows the song that really plays, and the history starts again from there.

Spotify's `previous` can also start the same song again: some speakers do this when the song has played for more
than about three seconds. The knob sees which it was in the `command_result`:

| `confirmation_reason` | What happened |
| --- | --- |
| `track_changed` | Another song plays; `observed_track_id` names it |
| `track_restarted` | The same song plays from its beginning; `previous_track` stays |
| `track_unchanged` | Neither was seen in time; `ok` is `false` |

The song in the retained `state` is right in all three cases.

Playlist context names are cached by playlist id for 24 hours. If the name is not cached, the snapshot
returns immediately with `display_name` set to `fallback_name` and triggers a resolve when possible.
Failures are cached briefly for 5 minutes to avoid retry storms; `/v1/knob/snapshot` still succeeds.
Playlist names are not returned by the OAuth callback. The bridge resolves them after auth with the
Spotify Web API, first through `GET /v1/playlists/{playlist_id}` and then, if needed, by scanning the
user playlist library. Some Spotify-generated radio/personalized playlist ids can return 404 from the
authenticated Web API while still having public metadata on open.spotify.com, so the bridge finally
falls back to Spotify oEmbed title metadata. `/health` includes `playlist_name_cache` so you can see
the last playlist id, whether a name is cached, and whether the latest lookup failed.

## Listener Contract

WebSocket clients connect to:

```text
ws://localhost:8090/v1/ws
```

The bridge immediately sends a snapshot and then sends `playback.changed` messages only when the
track, play state, output device, volume capability, device volume, shuffle/repeat, or progress drift
changes enough to matter.

Knobs should check `state.volume_control_supported` before sending `/v1/control/volume`. If it is
`false`, the active Spotify output device either cannot be volume-controlled through Spotify or did
not report that capability, so the knob should leave volume alone.

MQTT can be used as the lightweight transport for knobs and downstream displays. When enabled, the
bridge publishes the knob snapshot contract to retained state and config topics:

```text
rotary/<device_id>/state          retained, bridge -> knob
rotary/<device_id>/control_state  retained, fast controls-only state, bridge -> knob
rotary/<device_id>/config         retained, bridge -> knob
rotary/<device_id>/command        non-retained, knob -> bridge
rotary/<device_id>/command_result non-retained, bridge -> knob
rotary/<device_id>/availability   retained, knob -> bridge
rotary/<device_id>/library/root   retained, bridge -> knob
rotary/<device_id>/library/page   retained, bridge -> knob
rotary/<device_id>/library/playlists retained, full playlist index, bridge -> knob
rotary/<device_id>/devices        retained, bridge -> knob
rotary/<device_id>/status         retained, bridge -> knob
rotary/<device_id>/request        non-retained, knob -> bridge
rotary/<device_id>/request_result non-retained, bridge -> knob
rotary/<device_id>/freshness      non-retained, age of the playback information, bridge -> knob
rotary/<device_id>/scene          retained, song pictures, room and playlist place, bridge -> knob
rotary/<device_id>/art/current/rgb565   retained binary RGB565, only with MQTT_ART_ENABLED=true
rotary/<device_id>/art/next/rgb565      retained binary RGB565, only with MQTT_ART_ENABLED=true
rotary/<device_id>/art/previous/rgb565  retained binary RGB565, only with MQTT_ART_ENABLED=true
```

The default `<device_id>` is `knob`; set `MQTT_KNOB_DEVICE_ID=kitchen` or another stable name for a
specific device. `/health` includes `mqtt_topics` when MQTT is enabled.

Covers over MQTT are off by default, because each one is about 253 KB and the knob loads them over
HTTP. While they are off the topics are not advertised, and the bridge clears old retained covers once
after it starts. The feature name `retained_rgb565_art` stays in the config, because existing firmware
refuses a bridge without it.

`freshness` is sent after a successful playback check, at most every 5 seconds, and at least every 30
seconds while a knob is online:

```json
{ "schema_version": 2, "as_of_ms": 1700000000000, "next_check_s": 5, "ok": true }
```

It stays silent while Spotify checks fail or are overdue. The knob decides by the arrival time, so
silence is what makes old information visible as old.

#### Scene

The retained `scene` message has what the light design of the knob needs beside the older topics. Older
firmware does not subscribe to it. It is sent on every change, on `refresh`, and when pictures become ready:

```json
{
  "schema_version": 2,
  "track_id": "...",
  "room": { "id": "...", "name": "...", "bedroom": false, "display_name": "..." },
  "playlist": { "uri": "spotify:playlist:...", "index": 3, "total": 27 },
  "repeat": "off",
  "pictures": {
    "current": { "image_id": "...", "path": "/v1/knob/pictures/<image_id>.json", "state": "ready" },
    "next": { "image_id": "...", "path": "/v1/knob/pictures/<image_id>.json", "state": "preparing" },
    "previous": null
  },
  "last": null,
  "upcoming": [
    { "image_id": "...", "path": "/v1/knob/pictures/<image_id>.json", "state": "preparing" }
  ]
}
```

- `last` is for the screen on which nothing plays; see [Play Again](#play-again).
- `room.bedroom` is true for the speakers in `BEDROOM_SPEAKERS`. In `devices`, such a speaker has
  `"bedroom": true`; the others have no such field.
- `display_name` is the short name to show, also in each item of `devices` and of the device page; see
  [Speaker Names](#speaker-names). Use `name` and `id` for everything else.
- `playlist.index` counts from 0 in the order of the last `library/playlists` message; compare the `uri` as well. It is `null` for a playlist outside of
  the library, and until the list was read once.
- `repeat` is `off`, `all` or `one`.
- `upcoming` has the pictures of the songs in `upcoming` of the `state` message, in the same order, each in the form
  of `pictures.next`. It is empty without such songs and with `COVER_PICTURES_ENABLED=false`.
- A song without a cover has `null`. `state` is `ready`, `preparing` or `failed`. `pictures` is `null` when
  `COVER_PICTURES_ENABLED=false`.

#### Recent Playlists

Bridges with the feature `recent_playlists` send `library_playlists` in this order: the playlist that plays, the two
that played last before it, then all others in the order of `sort_order`. Those two have a field at their end:

| `recent` | Last heard |
| --- | --- |
| `before` | today, directly before the one that plays (or as the last one, when nothing plays) |
| `today`, `yesterday` | on that day, in the time zone of `TIME_ZONE` |
| `earlier` | before yesterday |

The other items have no such field. The bridge sees all playback of the account, also from a phone, and keeps the
last playlists in `recent-playlists.json` next to `DATA_PATH`. `learned.json` there keeps which editions of songs play,
how playlists begin and what they are called. It can be deleted at any time. Playlists outside of the library are not in the list.
`library_page` with `kind: "playlists"` keeps the old order.

**The order can change while a list is open on the knob.** Take a copy of the list with its `uri`s when it opens, and
choose by `uri` from that copy. Firmware that does this says so with `"holds_lists": true` in its `availability`
message, and gets a new order at once, first `library/playlists` and then `scene`. For firmware that reports
`display` without `holds_lists`, a new order waits until `display` is `dim` or `off`, because such firmware
can look up a chosen row in the newest list. The `recent` marks may change at any time, also without a new order.

A `library_playlists` request without `limit` returns the whole list, about 0.5 kB for each playlist, so 60 fit into 32 KiB. The bridge sends
its own later updates in the window size of the last request from `offset` 0, or 6 playlists before the first one.

#### Play Again

With the feature `play_last`, `scene.last` names the last playlist and the room where it played, while nothing plays:

```json
"last": {
  "playlist": { "uri": "spotify:playlist:...", "name": "...", "index": 0, "display_name": "..." },
  "room": { "id": "...", "name": "...", "bedroom": false, "display_name": "..." }
}
```

It is `null` while music plays, and when the playlist is no longer in the library or Spotify does not list the room.
`playlist.display_name` is only there when it differs; `room.display_name` is always there. The command starts it:

```json
{ "request_id": "knob-114", "type": "play_last", "uri": "spotify:playlist:...", "device_id": "..." }
```

`uri` and `device_id` are optional. Send what the screen showed: if the bridge knows another one by then, nothing starts.
The music goes on where Spotify stopped, if Spotify still holds that playlist. Otherwise the playlist starts with its
first song. Both happen in the named room, with the checks of a start with `"transfer": true`, and with the same early
answer. The command does not touch the volume: as for any other start, send `volume_set` with the `device_id` first.

| `error_envelope.code` | Why nothing started |
| --- | --- |
| `device_gone` | the room is not available |
| `not_allowed` | music already plays, or the room cannot be controlled |
| `failed` | there is no last playlist any more, or it is another one than the command names |
| `spotify_busy` | Spotify could not say whether something plays |

#### Speaker Names

`name` is always the name that Spotify gives. `display_name` is made from it for a small display:

- A leading owner goes: "Someone's Kitchen" is shown as "Kitchen".
- An owner after "de", "do" or "da" goes only for a personal device, which has a digit or a word such as "iPhone"
  or "notebook" before it: "iPhone de Someone" is shown as "iPhone". "Sala de Estar" stays.
- A number of five or more digits at the end goes, and a last word in brackets.
- The full name stays if nothing would be left, or if another speaker would have the same name.

A name of your own always wins. The key is the name or the device id:

```dotenv
SPEAKER_NAMES=Someone's Speaker 12345=Kitchen;0123456789abcdef=Office
```

The retained `control_state` message is a smaller retained payload for fast control surfaces. It
includes play state, track identity/title/artist, context label, progress/duration, device
id/name/type/active state/volume support, shuffle, and repeat. The richer retained `state` message
uses the same fields as `/v1/knob/snapshot`, including `payload_hash`,
`playback_hash`, `art_hash`, `context.display_name`, device capability flags, processed art URL, and
MQTT art metadata. With `MQTT_ART_ENABLED=true`, `art`, `next_track.art`, and `previous_track.art` include
`mqtt_topic` and `local_cache_path`. Low-power devices can subscribe to `art.mqtt_topic` and receive
the final RGB565 bytes from the retained binary MQTT message instead of doing an HTTP fetch. The
`local_cache_path` is mostly for bridge-local diagnostics or co-located consumers; LAN devices cannot
read that filesystem path directly.

The bridge computes the art byte hash from the cached RGB565 payload when possible; if image fetching
fails, state still publishes and the HTTP art endpoint remains the source of truth for image headers.

The retained `config` message advertises the active topics, HTTP base URL, art recipe, QoS,
supported commands/requests, and backend `capabilities`. The capabilities block is the static
contract that tells constrained clients which backend owns playback, devices, library browsing,
target readiness, and RGB565 art. It also includes an `architecture` block that makes the boundary
explicit: the bridge is the LAN Spotify Web API proxy and OAuth/token owner, MQTT is the recommended
client transport, and direct Spotify on-device is advertised as blocked until browser pairing and
token-storage hardening are solved. It also exposes `control_plane=bridge`,
`client_contract=mqtt_retained_state_and_rpc`,
`on_device_direct_transport=not_available`, and
`direct_spotify_migration_next=firmware_token_refresh_and_playback_commands` so constrained clients
can show the current ownership boundary without guessing. The same architecture block advertises
`profile_model=profile_registry`, `multi_profile_selection=true`, and a token-free
`profile_registry` with the active profile id plus selectable profile metadata. The selection
transport is `bridge_profile_registry`, so constrained clients can render backend/profile choices
from retained config without storing Spotify secrets. Config also includes a `protocol` block:

The retained `status` message and `/health` also expose a dynamic `direct_spotify` block. It is
intentionally token-free: clients can read `paired`, `pairing_supported`, `token_source`,
`credential_owner`, `setup_path`, and `disconnect_path`, while `token_secret_exposed=false` confirms
that refresh-token material is never published over MQTT or diagnostics.
If Spotify rejects a Like/Unlike library-write command with a `403` from `/v1/me/tracks`,
`direct_spotify.scope_issue` is populated and `user-library-modify` is listed in
`missing_required_scopes` so constrained clients can ask the user to open `/v1/auth/login` and grant
library access again.

The `devices.readiness_contract` capability documents the target safety vocabulary clients should
expect in retained `status.target_readiness`: `safe_for_live_control` means the target resolves and
is not restricted, while `ready_for_live_control` additionally requires the device to be active,
volume-controllable, and above zero volume. Its `risk_taxonomy` lists the stable setup states clients
can render without guessing.

```json
{
  "name": "rotary-mqtt-knob",
  "schema_version": 2,
  "min_client_schema_version": 2,
  "max_client_schema_version": 2
}
```

Knobs should treat the config as compatible when their local schema version falls inside the
advertised client range. The legacy retained `local-spotify-bridge/playback` envelope is still
published for existing clients.

Retained MQTT publishes are content-deduped per topic. If `state`, `config`, `status`, `devices`,
library payloads, or retained binary art payloads have the same semantic hash as the last payload on
that topic, the bridge skips the publish so sleeping or low-power consumers are not woken for
duplicate data. Volatile fields such as `version`, `updated_at_ms`, and successful `last_poll_at`
updates do not force a publish by themselves. Non-retained `command_result` and `request_result`
messages still publish for each command/request.

The retained `status` payload includes `status` (`ready` or a product setup/degraded state) and
`message` fields that small clients can show directly. It also includes a dynamic `runtime` block
with `configured`, `reachable`, `authenticated`, `target_ready`, `command_pending`, and `degraded`
flags, plus cached `target_readiness` when the bridge has a recent devices list. That lets clients
distinguish unresolved, restricted, inactive, zero-volume, and no-volume targets without making
another request. `target_readiness.safe_for_live_control` stays permissive enough for device transfer
attempts, while `target_readiness.ready_for_live_control` is the stricter preflight gate for physical
playback/volume tests: the target must be resolved, unrestricted, active, volume-controllable, and
not sitting at zero volume. The same block includes `active`, `volume_control_supported`,
`muted_or_zero_volume`, and `last_update_at` fields for setup and QA surfaces.
The advertised `devices.readiness_contract.guarded_commands` list names the MQTT commands that use
that strict gate when they rely on the configured target: play/pause, next/previous, seek, source
selection, shuffle/repeat, and library-item playback. Commands with an explicit `device_id` bypass
the configured-target gate, while `volume_set` remains allowed so a controller can raise a
zero-volume target back into a ready state.
`GET /v1/target/verify` uses the same strict readiness rule and returns 409 with the readiness block
when setup should refuse a live command proof.
Successful REST control and target-device changes also stamp a `last_command` pulse into `status`,
forcing a retained status update even if Spotify's playback state has not settled into a new
snapshot yet. Successful pulses include `ok:true`; failed MQTT command pulses include `ok:false` and
an `error` string when the bridge has a concrete failure reason. MQTT commands include the original
`request_id` in that pulse when one was supplied, so clients can use retained status as a backup
acknowledgement if they miss the non-retained `command_result` and `runtime.command_pending` is
false. When the bridge advertises `status_command_metadata`, retained `last_command` pulses can also
include the same stable `ignored`, `reason`, `playback_affecting`, `state_version`,
`published_state`, `state_refresh_ok`, `state_publish_forced`, `queue_status_published`,
`queue_status_source`, `device_refresh_ok`, and `published_devices` fields as `command_result`.
`queue_status_published` refers to the retained state snapshot that carries the current
`next_track` and derived `previous_track` advisory queue/art preload fields. Bridges that include
`device_refresh_ok` and
`published_devices` also advertise `command_device_refresh_result`, giving low-power clients enough
fallback context to avoid showing a misleading success toast or stale target-device readiness.

MQTT command examples:

```json
{ "request_id": "knob-101", "type": "play_pause" }
{ "request_id": "knob-102", "type": "next" }
{ "request_id": "knob-103", "type": "previous" }
{ "request_id": "knob-104", "type": "volume_set", "volume_percent": 42 }
{ "request_id": "knob-105", "type": "seek", "position_ms": 30000 }
{ "request_id": "knob-106", "type": "select_source", "uri": "spotify:playlist:..." }
{ "request_id": "knob-107", "type": "shuffle_set", "enabled": true }
{ "request_id": "knob-108", "type": "repeat_set", "mode": "context" }
{ "request_id": "knob-109", "type": "transfer", "device_id": "...", "play": true, "set_target": true }
{ "request_id": "knob-110", "type": "play_library_item", "context_uri": "spotify:playlist:...", "item_uri": "spotify:track:..." }
{ "request_id": "knob-111", "type": "save_current_track", "track_uri": "spotify:track:..." }
{ "request_id": "knob-112", "type": "unsave_current_track", "track_uri": "spotify:track:..." }
{ "request_id": "knob-114", "type": "play_last" }
```

`save_current_track` and `unsave_current_track` take the same fields: `track_uri` or `track_id`, and without both the
song that plays. Anything but a song of Spotify is refused with `not_allowed`. Their results have the same form, with `track_saved` `true` or `false`.

`select_source` and `play_library_item` can start directly on another speaker with an explicit
`device_id` and `"transfer": true`:

```json
{ "request_id": "knob-113", "type": "select_source", "uri": "spotify:playlist:...", "device_id": "...", "transfer": true }
```

The bridge sends one Spotify call. If Spotify says that the speaker is not available, the bridge pauses
other music, moves the session to the speaker and starts the source there. A start with a lost answer or
a server error is repeated once, and the player is watched for 2 more seconds. If the source does not
play then, the old music continues on its old speaker. All of this, from the pause on, takes at most
10 seconds, also when Spotify limits requests. Any other refusal, such as a deleted playlist, moves nothing. The
result is confirmed when both the wanted source and the wanted speaker are seen playing. The speaker
also becomes the stored target.

`select_source` also takes `"repeat": "context"`, `"track"` or `"off"`. After a playlist ended, Spotify goes on with
similar songs and refuses `repeat_set`. This starts the playlist and turns repeat on as soon as Spotify allows it, at
most four tries in 6 seconds. A later `repeat_set` or another start ends the tries. The result of the command only
tells about the start; the state shows the repeat mode.

```json
{ "request_id": "knob-115", "type": "select_source", "uri": "spotify:playlist:...", "repeat": "context" }
```

The knob gives up after 5 seconds. A command that is still running 3.8 seconds after it arrived gets
this answer, and goes on:

```json
{ "ok": true, "phase": "accepted", "state_confirmed": false, "confirmation_reason": "deadline_reached" }
```

`phase` is `pending` when Spotify has not accepted the command yet. This is not a failure: the retained
`state` and `status` messages show how it ends. Only if the command fails after all, a second result
follows with the same `request_id`, `"late": true`, and `"ok": false` or `"state_confirmed": false`. Older
firmware drops it, because that command is no longer open there.

A skip that ends on the song where it began also gets a second result, with `"state_confirmed": true` and
`"confirmation_reason": "track_restarted"`, because there the `state` message shows nothing new. `previous_track` is
null when Spotify says that it does not go back from the current song (`skipping_prev`).

Only a knob that understands this answer gets it: its last `availability` message has the `display`
field, or the command has `"transfer": true`. Any other knob gets one result, when the command is done.
For `next` and `previous` this answer is sent as soon as Spotify has accepted the command, not only at the deadline.

A skip that is followed by another skip gets no check of its own. Its one result is `"ok": true`,
`"phase": "accepted"` and `"confirmation_reason": "another_skip_follows"`, without `state_confirmed`. A knob that has
the early answer already gets no second one.

A failed command or request carries `error_envelope.code`:

| Code | Meaning |
| --- | --- |
| `spotify_busy` | Spotify limits requests or has a problem; try again later. After a limit nothing was carried out |
| `device_gone` | the speaker is not available |
| `not_connected` | the bridge cannot reach Spotify |
| `needs_login` | the Spotify login is missing or expired |
| `not_allowed` | Spotify or the speaker does not allow this |
| `failed` | anything else, including a command that was not confirmed |
| `invalid_payload` | the message itself was malformed; a programming error, not for the user |

After a successful command, the bridge refreshes Spotify state and publishes an updated retained
snapshot. `volume_set` is ignored with a successful command result when the current device reports
`volume_control_supported: false`.
Commands should include a stable `request_id`. If the same `request_id` is received again, the bridge
replays the cached `command_result` instead of sending the command to Spotify twice. Command results
include `received_at`, `completed_at`, `latency_ms`, and `idempotent_replay` when a cached result was
replayed. Bridges advertising `command_result_metadata` also include stable `ignored`, `reason`,
`playback_affecting`, `queue_status_published`, and `queue_status_source` fields when they apply.

MQTT request examples for non-playback data:

```json
{ "request_id": "knob-1", "type": "library_root" }
{ "request_id": "knob-1b", "type": "library_playlists", "offset": 0, "limit": 6 }
{ "request_id": "knob-2", "type": "library_page", "kind": "playlists", "page": 0, "offset": 0, "limit": 3 }
{ "request_id": "knob-3", "type": "library_page", "kind": "playlist_tracks", "parent_uri": "spotify:playlist:...", "offset": 0, "limit": 3 }
{ "request_id": "knob-4", "type": "devices", "offset": 0, "limit": 3 }
{ "request_id": "knob-5", "type": "refresh" }
{ "request_id": "knob-6", "type": "clock" }
```

The answer to `clock` carries `epoch_ms` (UTC), `utc_offset_s`, `local_time` (`HH:MM`) and `time_zone`.
Set `TIME_ZONE`, because a container usually runs in UTC. `GET /v1/knob/clock` returns the same.

The bridge publishes request payloads to retained library/device topics and answers on
`request_result`. Retained payloads include `version`, `hash`, and `updated_at_ms`, so the knob can
skip redraws when content has not changed.

`library_playlists` applies `offset` and `limit` after the bridge has fetched and globally sorted the
playlist index, preserving stable order between windows. Omitting `limit` retains the legacy full
index response for older clients; advertised clients should honor `library_playlists_window_limit`.
`library_playlists` and `library_root` are answered from memory after the first time. When the list is older
than 30 seconds (the totals: 5 minutes), the bridge reads it again after the answer and sends it only if it
changed. Firmware that reports its display but not `holds_lists` still gets a newly read list first.


REST mirrors for debugging:

```text
GET  /v1/knob/status
GET  /v1/knob/library/root
GET  /v1/knob/library/playlists
GET  /v1/knob/library/page?kind=playlists&offset=0&limit=3
GET  /v1/knob/library/page?kind=playlist_tracks&parent_uri=spotify:playlist:...&offset=0&limit=3
GET  /v1/knob/devices?offset=0&limit=3
POST /v1/knob/request
POST /v1/knob/command
```

MQTT retained messages do not wake a deeply sleeping Wi-Fi device, but wake-up is fast: the knob
connects, receives retained `config` and `state`, redraws only if hashes changed, and can go back to
sleep after inactivity.

## Home Assistant

```dotenv
HOME_ASSISTANT_DISCOVERY_ENABLED=true
HOME_ASSISTANT_DISCOVERY_PREFIX=homeassistant
```

With MQTT enabled, Home Assistant then finds two devices by itself:

- **Spotify knob**: battery, charging, Wi-Fi signal, online, firmware version, and the time of the last
  report. These read the knob's own messages.
- **Spotify bridge**: online (through an MQTT last will), Spotify connected, last successful check, last
  error code, and buttons for play/pause, next and previous. The last error code stays until the next
  error, so read it together with "Spotify connected".

The buttons take the same guarded path as the knob. Remove sensors that you made by hand for the same
topics, or they appear twice. Setting `HOME_ASSISTANT_DISCOVERY_ENABLED=false` and restarting removes
all retained messages of this feature. Do that before you uninstall the bridge.

### Speaker Suggestion

Home Assistant can tell the bridge which speaker fits, on `local-spotify-bridge/suggested_speaker`
(change it with `SPEAKER_SUGGESTION_TOPIC`). Publish it retained, so it survives a restart. The payload is
a room or speaker name, or JSON with `device_id`, `device_name` or `room`. An empty payload clears it.

```dotenv
ROOM_SPEAKERS=kitchen=Kitchen speaker;office=Desk
```

A room is looked up in `ROOM_SPEAKERS` first, and then in the speaker names if exactly one contains it.
The match comes first in the knob's device list with `"suggested": true`. Music is never moved.

## Knob Firmware Updates

```text
GET /v1/firmware/m5-stopwatch/manifest.json
GET /v1/firmware/m5-stopwatch/firmware.bin
```

The bridge hands out one signed package from `FIRMWARE_DIR`, by default `firmware/m5-stopwatch` next to
the state file. It answers 404 without a package, and 409 when the manifest is malformed, too large, or
does not match the size and SHA-256 of the binary. It does not check the signature; the knob does.

Build a package on your own computer. The private key must stay outside every git repository, and never
goes to the bridge or the knob:

```bash
pip install -e ".[firmware]"
python scripts/firmware_manifest.py keygen --private-key ~/keys/knob-firmware.pem
python scripts/firmware_manifest.py build --firmware firmware.bin --version 2026.07.14-1 \
  --min-version 2026.07.01-1 --commit <firmware commit> --private-key ~/keys/knob-firmware.pem --output package/
python scripts/firmware_manifest.py verify --package package/ --public-key <base64 public key>
docker compose exec spotify-bridge mkdir -p /data/firmware/m5-stopwatch
docker compose cp package/firmware.bin spotify-bridge:/data/firmware/m5-stopwatch/
docker compose cp package/manifest.json spotify-bridge:/data/firmware/m5-stopwatch/
```

The signature covers the manifest without `signature`, written as JSON with sorted keys, no spaces and
only ASCII characters.
