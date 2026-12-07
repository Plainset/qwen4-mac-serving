#!/usr/bin/env python3
"""Point one or more isolated OpenCode provider configs directly at the primary Mac."""

import argparse
import json
from pathlib import Path
import sys
import tempfile


DEFAULT_CONFIG = Path("~/.config/opencode/opencode.json")


def plan(path, router_base, m6_base):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{path}: provide a regular OpenCode JSON file")
    original = path.read_bytes()
    config = json.loads(original)
    try:
        settings = config["providers"]["splash"]["settings"]
        current = settings["baseURL"]
    except (TypeError, KeyError) as exc:
        raise ValueError(f"{path}: missing providers.splash.settings.baseURL") from exc
    if current == m6_base:
        return original, None
    if current != router_base:
        raise ValueError(f"{path}: Splash baseURL does not match --router-base-url")
    settings["baseURL"] = m6_base
    return original, (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode()


def replace(path, original, updated):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".splash-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(updated)
        if path.is_symlink() or path.read_bytes() != original:
            raise ValueError(f"{path}: config changed during rollback")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("configs", type=Path, nargs="*", default=[DEFAULT_CONFIG])
    parser.add_argument("--router-base-url", default="http://127.0.0.1:18197/v1")
    parser.add_argument("--m6-base-url", required=True, help="primary Splash URL, e.g. http://<primary-mac>:18195/v1")
    args = parser.parse_args(argv)
    paths = dict.fromkeys(path.expanduser().absolute() for path in args.configs)
    try:
        plans = [(path, *plan(path, args.router_base_url, args.m6_base_url)) for path in paths]
        for path, original, updated in plans:
            if updated is not None:
                replace(path, original, updated)
            print(f"{path} → {args.m6_base_url}")
    except (OSError, ValueError) as exc:
        print(f"rollback failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
