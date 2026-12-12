#!/usr/bin/env bash
# Общие помощники для скриптов CI и разработки.
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARTIFACTS="${ARTIFACTS:-$ROOT_DIR/artifacts}"
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-storage-qa}"
mkdir -p "$ARTIFACTS"

log()  { printf '\033[1;34m[%s]\033[0m %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
warn() { printf '\033[1;33m[%s] WARN:\033[0m %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
die()  { printf '\033[1;31m[%s] ERROR:\033[0m %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

compose() { docker compose --project-directory "$ROOT_DIR" "$@"; }

container_id() { compose ps -q "$1" 2>/dev/null; }

health_of() {
    local cid; cid="$(container_id "$1")"
    [[ -n "$cid" ]] || { echo "missing"; return; }
    docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid"
}
