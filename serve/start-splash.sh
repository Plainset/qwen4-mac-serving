#!/bin/bash
# Launch a Splash server for the Qwen4 3+1 topology.
#   primary : the large Mac (tested: M6-class, 128K context, 3 agent lanes)
#   replica : the small Mac (tested: M4-class, 40,945-token window, 1 subagent lane)
# Required: SPLASH_HOME (Splash install with python/ and engine/), SPLASH_MODEL_DIR
# (resolved Qwen4 model directory), SPLASH_API_KEY (any secret you choose).
set -euo pipefail

if [[ $# != 1 ]]; then
    echo "Usage: $0 primary|replica" >&2
    exit 2
fi
: "${SPLASH_HOME:?set SPLASH_HOME to your Splash install (see docs/INSTALL.md)}"
: "${SPLASH_MODEL_DIR:?set SPLASH_MODEL_DIR to the resolved Qwen4 model directory}"
source_dir=${SPLASH_SOURCE:-$SPLASH_HOME}
python=${SPLASH_PYTHON:-$SPLASH_HOME/python/bin/python3}
model_dir=$SPLASH_MODEL_DIR
case "$1" in
    replica|m4)
        host=${SPLASH_HOST:-127.0.0.1}
        port=${SPLASH_PORT:-18196}
        context=${SPLASH_MAX_CONTEXT:-40945}
        experts=${SPLASH_EXPERT_MEMORY:-18G}   # 18G keeps all routed experts (17.3 GiB) resident on a 32 GB Mac
        memory=${SPLASH_MAX_MEMORY:-24G}
        decode_share=${SPLASH_DECODE_SHARE:-0.5}
        if [[ ! "$context" =~ ^[1-9][0-9]{0,4}$ ]] || (( context > 40945 )); then
            echo "replica SPLASH_MAX_CONTEXT must be between 1 and 40945 tokens." >&2
            exit 2
        fi
        ;;
    primary|m6)
        host=${SPLASH_HOST:-127.0.0.1}       # set to the LAN/Thunderbolt address the router reaches
        port=${SPLASH_PORT:-18195}
        context=${SPLASH_MAX_CONTEXT:-131072}
        experts=${SPLASH_EXPERT_MEMORY:-off}
        memory=${SPLASH_MAX_MEMORY:-26G}
        decode_share=${SPLASH_DECODE_SHARE:-4}   # measured: slowest of 4 agents 37-48 -> 59-81 tok/s vs default 0.5
        ;;
    *)
        echo "Usage: $0 primary|replica" >&2
        exit 2
        ;;
esac
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1

verify=${SPLASH_VERIFY_ROWS:-all}
case "$verify" in
    auto|all) ;;
    *) echo "SPLASH_VERIFY_ROWS must be auto or all." >&2; exit 2 ;;
esac
case "${SPLASH_DMTP:-off}" in
    off) ;;
    on)
        # Optional D-MTP: needs a binary built with docs/dmtp/ and the drafter checkpoint.
        : "${SPLASH_BINARY:?SPLASH_DMTP=on needs SPLASH_BINARY=<dir>/splash from the D-MTP build}"
        : "${SPLASH_DMTP_DIR:?SPLASH_DMTP=on needs SPLASH_DMTP_DIR=<drafter checkpoint dir>}"
        for f in "$SPLASH_BINARY" "$(dirname -- "$SPLASH_BINARY")/splash.metallib" \
                 "$(dirname -- "$SPLASH_BINARY")/host-step.metallib" "$SPLASH_DMTP_DIR/model.safetensors"; do
            [[ -f "$f" ]] || { echo "SPLASH_DMTP=on: missing $f" >&2; exit 2; }
        done
        export SPLASH_DMTP_DIR SPLASH_DMTP_MAX_CTX="${SPLASH_DMTP_MAX_CTX:-$context}"
        ;;
    *) echo "SPLASH_DMTP must be off or on." >&2; exit 2 ;;
esac
: "${SPLASH_API_KEY:?export SPLASH_API_KEY (or use service.sh, which reads it from a 0600 file)}"

cd -- "$source_dir"
exec "$python" -I -B -u -c \
    'import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module("server.server",run_name="__main__")' \
    "$source_dir" "$model_dir" --model "${SPLASH_MODEL_ID:-local/matched}" \
    --binary "${SPLASH_BINARY:-$source_dir/engine/splash}" --host "$host" --port "$port" \
    --max-context "$context" --expert-memory "$experts" --max-memory "$memory" \
    --ple-memory "${SPLASH_PLE_MEMORY:-auto}" --kv-format "${SPLASH_KV_FORMAT:-int8}" \
    --state-format "${SPLASH_STATE_FORMAT:-fp32}" --cached-states "${SPLASH_CACHED_STATES:-int8}" \
    --verify-rows "$verify" --activations "${SPLASH_ACTIVATIONS:-bf16}" \
    --idle-release "${SPLASH_IDLE_RELEASE:-off}" --weights "${SPLASH_WEIGHTS:-original}" \
    --decode-share "$decode_share"
