from __future__ import annotations

import pytest


def _chroma_available() -> bool:
    try:
        import chromadb  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


def _celery_available() -> bool:
    try:
        import celery  # noqa: F401
        import redis  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chroma_available(), reason="chromadb not installed")
def test_chroma_importable():
    import chromadb

    assert chromadb is not None


@pytest.mark.skipif(not _celery_available(), reason="celery/redis not installed")
def test_celery_importable():
    import celery
    import redis

    assert celery is not None and redis is not None
