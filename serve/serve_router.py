"""Expose the replica router with a local-only readiness check."""

import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

from profiles.request_profile import load_profile, rewrite_chat

sys.path.insert(0, str(Path(__file__).resolve().parent / "router"))
import m4_m6_router


class ReadinessHandler(m4_m6_router.RouterHandler):
    def proxy(self, payload, started=None):
        if payload is not None:
            try:
                profile = load_profile(os.getenv("QWEN4_PROFILE", "default"), os.environ)
            except (OSError, ValueError):
                self.send_problem(500, "Invalid QWEN4 profile configuration")
                return
            payload = rewrite_chat(payload, self.headers, profile)
        return super().proxy(payload, started)

    def do_GET(self):
        if urlsplit(self.path).path != "/ready":
            return super().do_GET()
        try:
            self.send_json(200, {"status": "ready"})
        except m4_m6_router.ClientDisconnected:
            pass


class DeploymentServer(m4_m6_router.RouterServer):
    def finish_request(self, request, client_address):
        ReadinessHandler(request, client_address, self)


def main(argv=None):
    # Let the policy module own its CLI, defaults and router construction.
    original = m4_m6_router.RouterServer
    m4_m6_router.RouterServer = DeploymentServer
    try:
        m4_m6_router.main(argv)
    finally:
        m4_m6_router.RouterServer = original


if __name__ == "__main__":
    main()
