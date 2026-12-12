#!/usr/bin/env bash
set -euo pipefail
cd -- "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
if ! command -v docker >/dev/null 2>&1; then printf '%s\n' 'Docker is not installed.' >&2; exit 1; fi
if [ -n "${DOCKER_CONTEXT:-}" ]; then endpoint="$(docker context inspect "$DOCKER_CONTEXT" --format '{{.Endpoints.docker.Host}}')"
elif [ -n "${DOCKER_HOST:-}" ]; then endpoint="$DOCKER_HOST"
else endpoint="$(docker context inspect --format '{{.Endpoints.docker.Host}}')"; fi
case "$endpoint" in unix://*|npipe://*) ;; *) printf '%s\n' 'Refusing to stop containers on a remote Docker endpoint.' >&2; exit 1;; esac
if docker compose version >/dev/null 2>&1; then COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then COMPOSE=(docker-compose)
else printf '%s\n' 'Docker Compose v2 is required.' >&2; exit 1; fi
COMPOSE_BASE=compose.yaml
if [ ! -f "$COMPOSE_BASE" ] && [ -f ../deploy/workbench/compose.yaml ]; then COMPOSE_BASE=../deploy/workbench/compose.yaml; fi
compose() { "${COMPOSE[@]}" -p forgeflow-local -f "$COMPOSE_BASE" "$@"; }
running="$(compose ps --status running --services)"
if printf '%s\n' "$running" | grep -qx api; then compose stop -t -1 api; fi
if printf '%s\n' "$running" | grep -qx supervisor; then
  # Only the drain helper may report success. Empty or truncated stdin must fail closed.
  compose exec -T supervisor python -c 'import sys; exec(sys.stdin.read()); sys.exit(1)' < drain.py
fi
compose stop -t -1
printf '%s\n' 'ForgeFlow stopped. Configuration, databases, documents and local volumes are preserved.'
