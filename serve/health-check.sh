#!/bin/bash
set -euo pipefail

check() {
    local url="${2%/}/ready" code
    if code=$(curl --noproxy '*' --silent --show-error --max-time 5 \
                   --output /dev/null --write-out '%{http_code}' "$url") &&
        [[ "$code" == 200 ]]; then
        echo "$1 ready ($url)"
    else
        echo "$1 unavailable ($url, HTTP ${code:-unknown})" >&2
        return 1
    fi
}

status=0
check Primary "${PRIMARY_URL:?set PRIMARY_URL}" || status=1
[[ -n "${REPLICA_URL:-}" ]] && { check Replica "$REPLICA_URL" || status=1; }
check Router "${ROUTER_URL:-http://127.0.0.1:18197}" || status=1
exit "$status"
