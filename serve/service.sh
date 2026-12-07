#!/bin/bash
# launchd entry point: reads the Splash API key from a 0600 file (never from the plist).
# Other settings (SPLASH_HOME, SPLASH_MODEL_DIR, PRIMARY_URL, ...) come from ~/.config/qwen4-3plus1/env.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
conf=${QWEN4_CONF_DIR:-$HOME/.config/qwen4-3plus1}
[[ -r "$conf/env" ]] && set -a && . "$conf/env" && set +a
key_file=${SPLASH_API_KEY_FILE:-$conf/splash_api_key}
[[ -r "$key_file" ]] || { echo "service.sh: key file $key_file missing; see docs/INSTALL.md" >&2; sleep 30; exit 1; }
SPLASH_API_KEY=$(<"$key_file"); export SPLASH_API_KEY
case "${1:-}" in
    primary|replica) exec "$here/start-splash.sh" "$1" ;;
    router) exec "$here/start-router.sh" ;;
    *) echo "usage: $0 primary|replica|router" >&2; exit 2 ;;
esac
