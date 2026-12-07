"""Optional embedded API for a single-app Streamlit deployment.

Streamlit Community Cloud exposes one port, so the usual "API on :8000, UI on
:8501" split is not directly deployable there. In embedded mode the Streamlit
process starts the *same* FastAPI application on ``127.0.0.1`` and the console
still talks to it over HTTP. No workflow logic is duplicated in the UI.

This is a demo deployment. The SQLite files live in the container and are
lost when Streamlit Cloud restarts the app (the console reports this state).
For durable multi-user operation, host the API separately and use the
``SUPPORT_OPS_MODE=api`` split described in ``docs/deployment.md``.
"""

from __future__ import annotations

import os
import threading
import time

import requests

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000


def _healthy(base_url: str) -> bool:
    try:
        response = requests.get(f"{base_url}/health", timeout=1.5)
        return response.status_code == 200 and response.json().get("status") == "ok"
    except requests.RequestException:
        return False


def start_embedded_api(
    *,
    env: dict[str, str] | None = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout_seconds: float = 40.0,
) -> str:
    """Start the FastAPI app in a daemon thread and return its base URL.

    Idempotent: if something is already healthy on the port, it is reused.
    Environment values are applied with ``setdefault`` so explicit operator
    settings always win.
    """
    base_url = f"http://{host}:{port}"
    if _healthy(base_url):
        return base_url

    for key, value in (env or {}).items():
        os.environ.setdefault(key, str(value))

    # Import after the environment is prepared so Settings picks up the values.
    import uvicorn

    from support_ops.api.app import create_app

    server = uvicorn.Server(
        uvicorn.Config(
            create_app,
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
            factory=True,
        )
    )
    thread = threading.Thread(
        target=server.run,
        name="support-ops-embedded-api",
        daemon=True,
    )
    thread.start()

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if _healthy(base_url):
            return base_url
        if not thread.is_alive():
            break
        time.sleep(0.25)
    raise RuntimeError(
        "The embedded API did not become healthy. Check the Streamlit logs and "
        "the FastAPI startup error."
    )
