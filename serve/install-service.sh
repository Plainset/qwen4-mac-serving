#!/bin/bash
# Install a launchd agent for one role: primary | replica | router.
set -euo pipefail
role=${1:?usage: $0 primary|replica|router}
case "$role" in primary|replica|router) ;; *) echo "bad role" >&2; exit 2 ;; esac
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
conf=$HOME/.config/qwen4-3plus1
mkdir -p "$conf" "$HOME/Library/Logs/qwen4-3plus1" "$HOME/Library/LaunchAgents"
[[ -f "$conf/splash_api_key" ]] || { (umask 077; openssl rand -hex 24 > "$conf/splash_api_key"); echo "created $conf/splash_api_key"; }
chmod 600 "$conf/splash_api_key"
[[ -f "$conf/profile" ]] || echo qwen4-agent-tuned > "$conf/profile"
[[ -f "$conf/env" ]] || { echo "create $conf/env first (see docs/INSTALL.md)" >&2; exit 2; }
plist=$HOME/Library/LaunchAgents/com.qwen4-3plus1.$role.plist
sed -e "s#__REPO__#$repo#g" -e "s#__HOME__#$HOME#g" -e "s#__ROLE__#$role#g" \
    "$repo/serve/launchd/com.qwen4-3plus1.service.plist.template" > "$plist"
launchctl bootout "gui/$(id -u)/com.qwen4-3plus1.$role" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$plist"
echo "installed $plist"
