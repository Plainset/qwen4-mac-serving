# Install and deploy

## 1. Splash and the model (each Mac)

Tested: Splash **1.7.7** source tree (commit `26e237fdc067d1f0622bba42a063835ef9656b2f`), run with the Python runtime bundled in the Splash 1.7.6 release.

1. Install Splash using the upstream instructions at https://github.com/incoai/splash, then check out tag `1.7.7` (or the commit above) as `$SPLASH_HOME`. The launcher expects `$SPLASH_HOME/engine/splash`, `$SPLASH_HOME/server/`, and a Python with Splash's requirements at `$SPLASH_HOME/python/bin/python3`. If yours lives elsewhere, set `SPLASH_PYTHON`.
2. Prepare the model assembly once: the oQ4e weights plus the DFlash2 drafter, text-only. Use Splash's own CLI and check the flags against `splash server --help`:
   ```sh
   splash server --model mlx-community/Qwen4-35B-A3B-oQ4e-mtp \
     --draft-model RadixArk/Qwen4-35B-A3B-Dflash2 --language-only
   ```
   Splash downloads about 34 GB and writes a resolved assembly to `<splash-data>/models/.resolved/<hash>`. Stop it with Ctrl+C once it is ready, and set `SPLASH_MODEL_DIR` to that directory.
   - Pinned revisions we referenced: weights `1818a053e7a73515b84be7661dd628c4db7e375f`, drafter `cb9d9b21871526620506c9a6fb4d3f5ffff1bdc7` (pass them with `--revision` and `--draft-revision`). *The exact weight revision of our deployed assembly could not be mapped back to a Hub revision (UNVERIFIED).*
   - The model card requires trust-remote-code.
3. Weights are never redistributed here; see [NOTICE](../NOTICE.md).

## 2. Configuration file

Each Mac reads `~/.config/qwen4-3plus1/env`, a shell-style `KEY=value` file sourced by `serve/service.sh`:

```sh
SPLASH_HOME=$HOME/splash
SPLASH_MODEL_DIR=$HOME/splash-data/models/.resolved/<hash>
# router Mac only:
PRIMARY_URL=http://<primary-mac-address>:18195
REPLICA_URL=http://127.0.0.1:18196
# primary Mac in a dual setup: listen where the router can reach it
SPLASH_HOST=<primary-mac-address>
```

`serve/install-service.sh` creates `~/.config/qwen4-3plus1/splash_api_key` (random, mode 0600) if it is missing. Every Mac in one deployment must use the **same** key: copy the file. The key is never written into a plist.

## Single machine

```sh
serve/install-service.sh primary
serve/install-service.sh router     # with PRIMARY_URL and REPLICA_URL both set to the primary
```

## Dual machine (3+1)

Tested: the M6 Mac as primary, the M4 Mac as replica plus router, connected by a Thunderbolt bridge. Any LAN works, but latency adds to TTFT.

| Mac | Commands |
| --- | --- |
| Primary (larger) | `SPLASH_HOST=<its bridge address>` in `env`, then `serve/install-service.sh primary` |
| Replica (smaller) | `serve/install-service.sh replica`, then `serve/install-service.sh router` |

Then, on the router Mac: `PRIMARY_URL=... REPLICA_URL=http://127.0.0.1:18196 serve/health-check.sh`, followed by `python3 serve/smoke_test.py --target m6` and `--target m4`.

Clients on other machines can reach the router through an SSH tunnel: `ssh -N -L 18197:127.0.0.1:18197 <router-mac>`. The router listens on loopback only by default (`ROUTER_HOST`).

## Operating

| Task | Command |
| --- | --- |
| Health | `serve/health-check.sh`, `curl :18197/health`, `curl -H "Authorization: Bearer $KEY" :18197/metrics` |
| Logs | `~/Library/Logs/qwen4-3plus1/<role>.log` |
| Stop / start | `launchctl bootout gui/$(id -u)/com.qwen4-3plus1.<role>` / `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.qwen4-3plus1.<role>.plist` |
| Switch profile (no restart) | `echo qwen4-default > ~/.config/qwen4-3plus1/profile` (or `qwen4-agent-tuned`) |
| Bypass the router | `python3 serve/rollback.py --m6-base-url http://<primary>:18195/v1 <opencode.json>` |
