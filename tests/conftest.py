from __future__ import annotations

from pathlib import Path

import pytest

from support_ops.config import Settings
from support_ops.runtime import Runtime


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_path=str(tmp_path / "support.sqlite"),
        checkpoint_path=str(tmp_path / "checkpoints.sqlite"),
        reports_path=str(tmp_path / "reports"),
        llm_provider="rulebased",
        queue_start_worker=False,
        enable_chroma=False,
        log_json=True,
        refund_auto_approval_limit_inr=100.0,
        max_workflow_steps=8,
        max_clarifications=1,
    )


@pytest.fixture()
def runtime(settings: Settings):
    rt = Runtime(settings, start_worker=False)
    try:
        yield rt
    finally:
        rt.close()


@pytest.fixture()
def client(settings: Settings):
    from fastapi.testclient import TestClient

    from support_ops.api.app import create_app

    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client
