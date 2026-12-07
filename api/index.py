"""Vercel entry point for the FastAPI service.

Vercel serves the React console as static files and routes ``/api/*`` here. The
ASGI app is wrapped so requests arrive with their ``/api`` prefix stripped,
which keeps every route identical to the self-hosted service (``/health``,
``/tasks``, ``/approvals`` ...).

Serverless storage notes:

* Only ``/tmp`` is writable and it belongs to a single function instance, so
  SQLite paths are redirected there and the in-process job worker is disabled.
  Data survives while the instance stays warm and resets on a cold start; the
  durable deployment path in ``docs/deployment.md`` covers the alternative.
* Job processing is still available through ``POST /jobs/run-due``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

_state_dir = Path(os.environ.get("SUPPORT_OPS_STATE_DIR", "/tmp/support-ops"))
_state_dir.mkdir(parents=True, exist_ok=True)

os.environ.setdefault("ENVIRONMENT", "production")
os.environ.setdefault("DATABASE_PATH", str(_state_dir / "support_ops.db"))
os.environ.setdefault("CHECKPOINT_PATH", str(_state_dir / "checkpoints.db"))
os.environ.setdefault("REPORTS_PATH", str(_state_dir / "reports"))
os.environ.setdefault("QUEUE_START_WORKER", "false")
os.environ.setdefault("LOG_JSON", "false")
os.environ.setdefault("SERVERLESS", "true")

from support_ops.api.app import create_app  # noqa: E402  (env must be set first)


class _StripApiPrefix:
    """Serve the same routes with or without a leading ``/api`` segment."""

    def __init__(self, app):  # noqa: ANN001 - plain ASGI callable
        self.app = app

    async def __call__(self, scope, receive, send):  # noqa: ANN001 - ASGI signature
        if scope["type"] in {"http", "websocket"}:
            path = scope.get("path", "")
            if path == "/api" or path.startswith("/api/"):
                trimmed = path[len("/api") :] or "/"
                root_path = scope.get("root_path", "")
                scope = dict(scope)
                scope["root_path"] = f"{root_path}/api"
                scope["path"] = trimmed
                scope["raw_path"] = trimmed.encode("utf-8")
        await self.app(scope, receive, send)


app = _StripApiPrefix(create_app())
