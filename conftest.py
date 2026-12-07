"""Make the repo root, serve/ (rollback, smoke_test, serve_router, profiles) and serve/router importable."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
for entry in (ROOT, ROOT / "serve", ROOT / "serve" / "router"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))
