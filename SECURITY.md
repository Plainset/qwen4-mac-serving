# Security policy

## Reporting a vulnerability

Please report security issues privately through GitHub's **Report a vulnerability** button (Security tab of this repository), not in public issues. Include the affected file or component, steps to reproduce, and the impact you expect. We aim to acknowledge reports within a week.

## Scope and deployment notes

- The router (`serve/router/`) and Splash both open network listeners. The default configuration binds the router to `127.0.0.1`. If you expose either service beyond the local machine, put it on a private network and keep API-key authentication on.
- **The router does not authenticate requests itself.** It forwards the client's `Authorization` header to the Splash backend, and Splash checks the API key. Before forwarding, the router reads and parses the request body, and two router endpoints answer without any key: `GET /metrics` (routing counters) and `GET /health` (backend health, probed with the caller's credentials). **Do not expose the router directly to untrusted networks.** Keep it on loopback or a trusted private network, or put an authenticating reverse proxy in front of it.
- `serve/install-service.sh` generates a random API key into a `0600` file under `~/.config/qwen4-3plus1/`. Keys are read from that file at start-up and are never written to launchd property lists or to this repository.
- The SWE-Bench driver runs agent commands inside per-task Docker containers on a separate host. Do not point it at a Docker host that holds anything you care about.
