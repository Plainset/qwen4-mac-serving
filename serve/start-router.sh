#!/bin/bash
# Context-aware 3+1 router. Single-machine: point both URLs at the same server.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
: "${PRIMARY_URL:?set PRIMARY_URL, e.g. http://<primary-mac>:18195}"

exec "${ROUTER_PYTHON:-python3}" -B "$here/serve_router.py" \
    --listen-host "${ROUTER_HOST:-127.0.0.1}" --port "${ROUTER_PORT:-18197}" \
    --m6-url "$PRIMARY_URL" --m4-url "${REPLICA_URL:-http://127.0.0.1:18196}" \
    --m6-soft-cap "${PRIMARY_SOFT_CAP:-3}" --m4-prompt-limit "${REPLICA_PROMPT_LIMIT:-24000}" \
    --timeout "${ROUTER_TIMEOUT:-300}" --health-cooldown "${ROUTER_HEALTH_COOLDOWN:-5}"
