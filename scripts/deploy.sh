#!/usr/bin/env bash
# Deploy one pushed commit to a server that runs the bridge from a Git checkout with Docker Compose,
# and return to the old version if it fails.
#
#   scripts/deploy.sh --host user@server --path /srv/spotify-bridge --base-url http://server:8090
#
# Every option can also come from the environment (names in brackets):
#   --host      [DEPLOY_HOST]      SSH destination; leave out to deploy on this machine
#   --path      [DEPLOY_PATH]      the Git checkout with the Compose project, required
#   --base-url  [DEPLOY_BASE_URL]  bridge address as seen from this machine, required
#   --commit    [DEPLOY_COMMIT]    commit to deploy, default HEAD
#   --service   [DEPLOY_SERVICE]   Compose service, default spotify-bridge
#   --state     [DEPLOY_STATE]     state file in the container, default /data/bridge-state.json
#   --attempts  [DEPLOY_ATTEMPTS]  verification attempts, 5 seconds apart, default 24
#   --keep      [DEPLOY_KEEP]      backups and rollback images to keep, default 3
#   --dry-run                      check everything, change nothing
#
# The server pulls the commit from its own remote, so push first. The .env file and the data volume
# are not touched. Afterwards "git pull --ff-only" and "docker compose up -d --build" work as before.
#
# This computer does the verification and the rollback. Keep it awake and connected until the end.
# If it drops out after "starting", the new version runs unchecked: see "Interrupted Deployment" in
# the README. The script prints the commands for going back before it starts the new version.
set -euo pipefail

host="${DEPLOY_HOST:-}"
path="${DEPLOY_PATH:-}"
base_url="${DEPLOY_BASE_URL:-}"
commit="${DEPLOY_COMMIT:-HEAD}"
service="${DEPLOY_SERVICE:-spotify-bridge}"
state="${DEPLOY_STATE:-/data/bridge-state.json}"
attempts="${DEPLOY_ATTEMPTS:-24}"
keep="${DEPLOY_KEEP:-3}"
pause="${DEPLOY_PAUSE_SECONDS:-5}"
dry_run=0

say() { printf 'deploy: %s\n' "$*"; }
die() { printf 'deploy: error: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry_run=1; shift; continue ;;
    -h|--help) sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    --host|--path|--base-url|--commit|--service|--state|--attempts|--keep) ;;
    *) die "unknown option $1" ;;
  esac
  [ $# -ge 2 ] || die "$1 needs a value"
  case "$1" in
    --host) host="$2" ;;
    --path) path="$2" ;;
    --base-url) base_url="$2" ;;
    --commit) commit="$2" ;;
    --service) service="$2" ;;
    --state) state="$2" ;;
    --attempts) attempts="$2" ;;
    --keep) keep="$2" ;;
  esac
  shift 2
done

[ -n "$path" ] || die "--path is required"
[ -n "$base_url" ] || die "--base-url is required"
case "$path" in /*) ;; *) die "--path must be absolute" ;; esac
case "$host" in -*) die "--host is not valid" ;; esac
case "$keep" in ''|*[!0-9]*|0*) die "--keep must be 1 or more" ;; esac
case "$attempts" in ''|*[!0-9]*|0*) die "--attempts must be 1 or more" ;; esac

root="$(cd "$(dirname "$0")/.." && pwd)"
commit="$(git -C "$root" rev-parse --verify --quiet "$commit^{commit}")" || die "unknown commit"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"

# Run a bash snippet on the server. Arguments are quoted, so spaces in a path are safe.
on_server() {
  if [ -z "$host" ]; then
    bash -euo pipefail -c "$@" </dev/null
    return
  fi
  local quoted="" argument
  for argument in "$@"; do
    quoted="$quoted '$(printf '%s' "$argument" | sed "s/'/'\\\\''/g")'"
  done
  # The quoted text has to be expanded here.
  # shellcheck disable=SC2029
  ssh -o BatchMode=yes "$host" "bash -euo pipefail -c$quoted" </dev/null
}

# Prints: commit, spotify_configured, token source, mqtt_connected. Every version so far has these.
live_health() {
  python3 - "$base_url" <<'PY'
import json, sys, urllib.request
with urllib.request.urlopen(sys.argv[1].rstrip("/") + "/health", timeout=5) as response:
    health = json.load(response)
print(
    health["build"]["commit"],
    "yes" if health.get("spotify_configured") else "no",
    health.get("spotify_refresh_token_source") or "none",
    "yes" if health.get("mqtt_connected") else "no",
)
PY
}

describe_health() {
  local _commit spotify token mqtt
  read -r _commit spotify token mqtt <<EOF
$1
EOF
  printf 'Spotify configured %s, token %s, MQTT connected %s\n' "${spotify:-unknown}" "${token:-unknown}" "${mqtt:-unknown}"
}

live_commit() {
  local health
  health="$(live_health 2>/dev/null)" || return 1
  printf '%s\n' "${health%% *}"
}

# The snippets are expanded on the server, not here. $1 is always the project folder.
# shellcheck disable=SC2016
preflight='
cd "$1"
export GIT_TERMINAL_PROMPT=0
[ -f docker-compose.yml ] || { echo "no docker-compose.yml in $1" >&2; exit 1; }
[ "$(git rev-parse --show-toplevel)" = "$(pwd -P)" ] || { echo "$1 is not the top of a Git checkout" >&2; exit 1; }
branch="$(git symbolic-ref --quiet --short HEAD)" || { echo "the checkout is not on a branch" >&2; exit 1; }
remote="$(git config "branch.$branch.remote")" || { echo "branch $branch has no upstream" >&2; exit 1; }
merge="$(git config "branch.$branch.merge")"
changes="$(git status --porcelain --untracked-files=no; git status --porcelain --untracked-files=all -- app docker)"
[ -z "$changes" ] || { echo "the checkout has local changes:" >&2; echo "$changes" >&2; exit 1; }
tip="$(git ls-remote --exit-code "$remote" "$merge" | cut -f1)" || { echo "cannot read $merge from $remote" >&2; exit 1; }
docker compose version >/dev/null
container="$(docker compose ps -q "$2")"
[ -n "$container" ] || { echo "service $2 is not running in $1" >&2; exit 1; }
echo "$branch $(git rev-parse HEAD) $tip $(docker inspect -f "{{.Image}} {{.Config.Image}}" "$container")"
'
# shellcheck disable=SC2016
backup='
cd "$1"
umask 077
mkdir -p "backups/$3"
container="$(docker compose ps -q "$2")"
if docker exec "$container" test -f "$4"; then
  docker cp "$container:$4" "backups/$3/bridge-state.json"
else
  echo "note: $4 does not exist, so there is no state to back up"
fi
echo "source $6 image $5" > "backups/$3/version.txt"
docker tag "$5" "spotify-bridge-rollback:$3"
'
# shellcheck disable=SC2016
update='
cd "$1"
export GIT_TERMINAL_PROMPT=0
git fetch --quiet
git merge --quiet --ff-only "$2"
[ "$(git rev-parse HEAD)" = "$2" ]
'
# shellcheck disable=SC2016
build='
cd "$1"
BRIDGE_BUILD_COMMIT="$3" BRIDGE_BUILD_REF="$4" BRIDGE_BUILD_SOURCE=git docker compose build "$2"
'
# shellcheck disable=SC2016
start='
cd "$1"
docker compose up -d --no-build --no-deps "$2"
'
# --keep refuses to overwrite a file that somebody changed in the meantime.
# shellcheck disable=SC2016
restore_source='
cd "$1"
git reset --quiet --keep "$2"
'
# shellcheck disable=SC2016
rollback='
cd "$1"
docker tag "spotify-bridge-rollback:$3" "$4"
docker compose up -d --no-build --no-deps --force-recreate "$2"
'
# Only names in our own time format count, and never the backup of this run.
# shellcheck disable=SC2016
prune='
cd "$1"
old() { grep -E "^[0-9]{8}T[0-9]{6}Z$" | grep -vx "$2" | sort -r | tail -n "+$1" || true; }
for name in $(ls backups | old "$3" "$2"); do rm -rf "backups/$name"; done
for tag in $(docker image ls --format "{{.Tag}}" spotify-bridge-rollback | old "$3" "$2"); do
  docker image rm "spotify-bridge-rollback:$tag" >/dev/null
done
'

say "checking ${host:-this machine}:$path"
answer="$(on_server "$preflight" deploy "$path" "$service")" || die "the server is not ready"
read -r branch old_source tip image_id image_name <<EOF
$(printf '%s\n' "$answer" | tail -n 1)
EOF
case "$image_id" in sha256:*) ;; *) die "unexpected image id: $image_id" ;; esac
case "$image_name" in sha256:*|"") die "the running image has no name to roll back to" ;; esac
git -C "$root" cat-file -e "$tip^{commit}" 2>/dev/null || die "the remote branch $branch has commits that are unknown here; run git fetch"
git -C "$root" merge-base --is-ancestor "$commit" "$tip" || die "$commit is not on the remote branch $branch; push it first"
git -C "$root" merge-base --is-ancestor "$old_source" "$commit" 2>/dev/null \
  || die "the server checkout ($old_source) cannot be fast-forwarded to $commit"

before="$(live_health)" || die "$base_url does not answer, so a rollback could not be verified"
read -r old_commit had_spotify had_token had_mqtt <<EOF
$before
EOF
say "running $old_commit, deploying $commit on branch $branch"
say "before: $(describe_health "$before")"
[ "$old_commit" = "$old_source" ] || say "note: the checkout is at $old_source, not at the running commit"
if [ "$dry_run" -eq 1 ]; then
  say "dry run: nothing was changed"
  exit 0
fi

on_server "$backup" deploy "$path" "$service" "$stamp" "$state" "$image_id" "$old_source" || die "backup failed; nothing was deployed"
say "backup in $path/backups/$stamp, old image tagged spotify-bridge-rollback:$stamp"

# Whatever worked before has to work again.
connections_are_back() {
  local now _commit spotify token mqtt back=0
  now="$(live_health 2>/dev/null)" || { say "the bridge does not answer"; return 1; }
  read -r _commit spotify token mqtt <<EOF
$now
EOF
  if [ "$had_spotify" = yes ] && [ "$spotify" != yes ]; then say "waiting: Spotify is not configured"; back=1; fi
  if [ "$had_token" != none ] && [ "$token" != "$had_token" ]; then say "waiting: the Spotify token was $had_token, now $token"; back=1; fi
  if [ "$had_mqtt" = yes ] && [ "$mqtt" != yes ]; then say "waiting: MQTT is not connected"; back=1; fi
  return "$back"
}

phase=source
finish() {
  local status=$? attempt=0 confirmed=0
  trap - EXIT INT TERM HUP
  set +e
  if [ "$phase" = finished ]; then exit "$status"; fi
  [ "$status" -ne 0 ] || status=1
  say "failed, returning to $old_commit"
  on_server "$restore_source" deploy "$path" "$old_source" || say "could not return the checkout to $old_source"
  if [ "$phase" = source ]; then
    # A finished build may already carry the image name, so give it back to the old image.
    # shellcheck disable=SC2016
    on_server 'docker tag "$1" "$2"' deploy "spotify-bridge-rollback:$stamp" "$image_name"
    say "the old version kept running"
    exit "$status"
  fi
  on_server "$rollback" deploy "$path" "$service" "$stamp" "$image_name" || say "the rollback command failed"
  while [ "$attempt" -lt "$attempts" ]; do
    if [ "$(live_commit)" = "$old_commit" ]; then
      confirmed=1
      if connections_are_back; then break; fi
    fi
    attempt=$((attempt + 1))
    sleep "$pause"
  done
  if [ "$confirmed" -eq 1 ]; then
    say "rolled back, $old_commit is running again"
    say "now: $(describe_health "$(live_health 2>/dev/null)")"
    connections_are_back || say "WARNING: not every connection is back, see above"
    exit "$status"
  fi
  say "ROLLBACK NOT CONFIRMED: check the server by hand; image spotify-bridge-rollback:$stamp"
  exit 2
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

say "updating the checkout"
on_server "$update" deploy "$path" "$commit"
say "building"
on_server "$build" deploy "$path" "$service" "$commit" "$branch"

phase=started
say "if this computer sleeps or loses the connection from here on, nobody checks the new version."
say "then check it, or go back on the server, in $path:"
say "  git reset --keep $old_source"
say "  docker tag spotify-bridge-rollback:$stamp $image_name"
say "  docker compose up -d --no-build --force-recreate $service"
say "starting"
on_server "$start" deploy "$path" "$service"

attempt=1
until python3 "$root/scripts/verify_live_deployment.py" --base-url "$base_url" --expected-commit "$commit" \
  && connections_are_back; do
  if [ "$attempt" -ge "$attempts" ]; then
    say "the new version did not pass verification"
    exit 1
  fi
  attempt=$((attempt + 1))
  sleep "$pause"
done

phase=finished
say "done: $commit is live"
on_server "$prune" deploy "$path" "$stamp" "$keep" || say "note: old backups could not be removed"
say "to go back later, in $path: git reset --keep $old_source && docker compose up -d --build $service"
