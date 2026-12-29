# Agent Guide

This repository is the LAN-side Spotify service for Rotary controllers. It
owns Spotify authentication, playback/library API calls, target-device safety,
state caching, artwork conversion, and the MQTT contract consumed by the M5
StopWatch firmware.

## Runtime Shape

```text
M5 / other clients <-> retained MQTT + request/result topics <-> bridge <-> Spotify Web API
                                      bridge REST/WebSocket APIs <-> local tools
```

Clients must never receive Spotify tokens or secrets. The bridge is the source
of truth after commands: clients may update optimistically for responsiveness,
but follow-up state publications reconcile the UI with Spotify.

## Repository Map

- `app/main.py`: creates the FastAPI app and includes the routers.
- `app/runtime.py`: the shared objects (settings, store, Spotify client, broker).
  Use them as `runtime.<name>`, and call other modules as `module.function`, so
  tests can replace each name in the one module that owns it.
- `app/background.py`: lifespan, pollers, and the periodic announcements.
- `app/command_flow.py`: MQTT request/command handlers and command confirmation.
- `app/skips.py`: next and previous: one after the other, one check after the last. Never send a skip twice.
- Every look at the player that is not the check of a command goes through `broker.look`: an answer from
  before a command must never bring the old state back.
- `app/knob_state.py`: knob state, status, config, and the refreshes behind them.
- `app/device_targets.py`: device list, target speaker, and readiness checks.
- `app/library_payloads.py`, `app/artwork.py`: library payloads and covers.
- `app/routes_*.py`: REST and WebSocket endpoints by topic.
- `app/debug_page.py`: the HTML of the debug dashboard.
- `app/broker.py`: WebSocket and MQTT connections, topic routing, retained
  publication deduplication, command/result replay, listener activity, and
  in-memory state/device caches.
- `app/mqtt_contract.py`: authoritative protocol name, schema version, feature
  list, topics, commands, requests, config payload, and control-state payload.
- `app/mqtt_commands.py`: command policies and MQTT-to-Spotify body shaping.
- `app/knob_mqtt.py`: compact retained library, device, and status payloads.
- `app/spotify.py`: Spotify HTTP client, OAuth, normalization, scopes, rate
  limits, playback/library calls, and queue preload data.
- `app/models.py`: API request/response models.
- `app/config.py`: environment-backed settings and command refresh profiles.
- `app/store.py`: persisted refresh token and target-device state.
- `app/errors.py`: stable error codes for command and request results.
- `app/security.py`: access key, debug login session, and OAuth state.
- `app/freshness.py`: tells the knob how old the playback information is.
- `app/home_assistant.py`: MQTT discovery, bridge health, and buttons.
- `app/speaker_suggestion.py`: matches a room or speaker hint to a device.
- `app/firmware_updates.py`: checks and serves the signed knob firmware package.
- Not everything that plays is a song: an episode (`editions.is_episode`) has no heart and no editions, and
  during an advertisement the player names nothing. `tests/test_podcasts.py` has both.
- `app/open_reads.py`: a limit for reads without a key that make the bridge ask Spotify. Use it for new ones.
- `app/watchdog.py`: ends a bridge that no longer works, so that Docker starts it again.
- `app/healthcheck.py`, `docker/entrypoint.py`: container health and user change.
- `app/image_fetch.py`: the only place that loads images from outside.
- `app/art.py`: image proxy, resize/cache, and display-ready RGB565 conversion.
- `app/cover_light.py`: draws the light, the glow and the tile from a cover. Can be replaced
  as a whole; its rules are tested in `tests/test_cover_light.py`.
- `app/cover_full.py`: draws the light over the whole glass, in the same way.
- `app/cover_worker.py`: the process that makes and encodes the pictures of a song. It imports only
  Pillow, the drawings and `app/crop.py`, because its start costs time.
- `app/cover_process.py`: keeps one such process warm, and replaces it when it dies, hangs or grows.
- `app/cover_pictures.py`: prepares, caches and hands out these pictures.
- `app/scene.py`, `app/clock.py`: the `scene` message and the clock for the knob.
- `app/play_history.py`: the songs before the current one, for `previous_track`.
- `upcoming` (songs after `next_track`): cut from the queue in `SpotifyClient.queue_tracks`. It must cost no request of its own.
- `app/context_starts.py`: how a list begins, for what comes after its end when it repeats. Sends no requests.
- `app/recent_playlists.py`: the playlists that played last, and the last room, in a file.
- `app/clean_titles.py`: takes the words about the edition out of a title.
- `app/tidy_names.py`: song, artist and playlist names in capitals, written calmly for the knob.
- `app/learned.py`: keeps editions, playlist beginnings and names in a small file over a restart. Never needed, only helpful.
- `app/journal.py`: what happened in the last seven days, on disk. Whatever refuses or changes something writes to it,
  with its reason. Never a secret, and never a wait.
- `app/hearts.py`: which songs are liked. One request for the song and its neighbours; a like of the knob wins over the answers.
- `app/editions.py`: which edition of a song plays instead of the one in the queue or a list.
- `app/display_names.py`: short speaker names for the knob. Match by the real name.
- `app/profiles.py`: advertised bridge profile registry.
- `tests/`: unit and contract coverage. MQTT behavior is concentrated in
  `test_mqtt_contract.py`, `test_mqtt_broker.py`, and `test_command_refresh.py`.
- `scripts/verify_live_deployment.py`: checks the deployed build stamp and live
  knob-readiness contract against this checkout.
- `scripts/deploy.sh`: backup, build, start, verify, and automatic rollback.
- `scripts/cover_sheet.py`: contact sheet of the song pictures for a folder of covers.
- `scripts/cover_timing.py`: how long the pictures of a cover take, also inside the container.
- `scripts/firmware_manifest.py`: builds and signs a firmware package.
- `requirements.lock`, `requirements-dev.lock`: generated; see the README.

The matching firmware is a separate repository. Its active M5 client lives in
`firmware_m5_stopwatch/`, and its schema fixtures live in
`simulator/fixtures/mqtt/`.

## Local Workflow

Use Python 3.11 or newer. From the repository root:

```sh
python -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
pytest -q
ruff check .
```

When the environment already exists, prefer its executables directly:

```sh
.venv/bin/python -m pytest -q
.venv/bin/ruff check .
```

Run focused tests while iterating, for example:

```sh
.venv/bin/python -m pytest -q \
  tests/test_mqtt_contract.py tests/test_mqtt_broker.py tests/test_command_refresh.py
```

Local service options:

```sh
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8090
docker compose up --build
MQTT_ENABLED=true docker compose --profile mqtt up --build
```

The test suite mocks external Spotify and MQTT effects. Starting containers,
changing OAuth credentials, sending live commands, or deploying to the LAN
changes external state and should only happen when the task calls for it.

## MQTT Contract Invariants

- `app/mqtt_contract.py` is authoritative. The current protocol is
  `rotary-mqtt-knob`, schema version 2. Coordinate schema/feature changes with
  firmware fixtures and contract tests in the StopWatch repository.
- Retained config/state/control-state/library/device messages are snapshots.
  Command and request results are non-retained RPC responses tied to a unique
  `request_id`; duplicate request IDs replay the prior result.
- Any received availability, command, or request payload is listener activity,
  including malformed command payloads. An explicit retained
  `availability` payload with `online:false` marks the listener offline until
  fresh activity arrives.
- A successful playback, library-play, target/device, or transfer operation
  must publish command status and schedule authoritative state refreshes.
  Queue-changing and device-changing operations also publish the applicable
  queue/device refresh metadata in their command result.
- Target-guarded live controls must pass readiness checks. Do not silently fall
  back to a stale configured Spotify device when active playback proves a
  different usable target.
- Retained-payload deduplication must ignore only fields documented as volatile;
  track, playback, queue, target, capability, and meaningful library/device
  changes must still publish.
- `retained_rgb565_art` must stay in the feature list: firmware in the field
  refuses a bridge without it, even when covers over MQTT are off.
- `freshness` must stay silent while playback checks fail. The knob judges by
  arrival time, so any message there makes old information look fresh.
- Every new endpoint that changes something needs `require_api_key`.
- A command result has to leave within `COMMAND_RESULT_DEADLINE_SECONDS` when the
  knob reports `display` or the command has `transfer:true`. Late commands are
  then reported as unconfirmed (`ok:true`, `state_confirmed:false`), and once more
  with `late:true` if they fail. Older
  firmware shows that as an error, so it gets only the final result.
- New data for newer firmware goes into the `scene` topic. In older messages, add
  only at the end of an object: firmware takes the first place of a name.
- Change `RECIPE_VERSION` with every change to a song picture. Tests use only the
  drawn covers in `tests/synthetic_covers.py`; never commit a real cover.
- Spotify's `play=false` on a transfer keeps the playback state. It is no pause.
- Keep status, health, logs, and error envelopes token-safe. Never expose access
  tokens, refresh tokens, client secrets, MQTT passwords, or authorization
  codes.

## Change Rules

- Add or update focused tests for behavior changes. Run the full test suite and
  Ruff before committing a cross-cutting contract or command-path change.
- Keep Spotify transport details in `app/spotify.py`, MQTT transport/state in
  `app/broker.py`, payload shaping in the MQTT modules, and endpoints thin in
  `app/routes_*.py` unless an existing ownership boundary requires
  otherwise.
- Preserve the bridge's async behavior. Avoid blocking network or image work in
  the event loop.
- Treat `.env`, `data/`, `.venv/`, caches, egg-info, downloaded artwork, and
  generated `app/_build.json` as local/generated state. Do not commit them.
- Preserve unrelated worktree changes and runtime artifacts. Do not clear the
  credential store or target device during ordinary tests.

## Deployment Verification

Images are stamped with the source commit during Docker build. After an
explicit deployment, prove the running server matches this checkout:

```sh
.venv/bin/python scripts/verify_live_deployment.py \
  --base-url http://YOUR_SERVER_IP:8090
```

Use `/health`, `/v1/target/verify`, and the verifier as evidence; a successful
local test run alone does not prove the LAN container was rebuilt or restarted.
