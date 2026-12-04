"""Shared pytest fixtures: isolated temp DB and FastAPI test client."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch):
    tmp_dir = tempfile.mkdtemp(prefix="wardrobe-test-")
    db_path = Path(tmp_dir) / "test.db"
    monkeypatch.setenv("WARDROBE_DB", str(db_path))

    # Import after the env var is set so config picks up the temp path.
    from app import config, database
    from app.main import app

    monkeypatch.setattr(config, "DB_PATH", db_path)

    with TestClient(app) as c:
        yield c

    # Best-effort cleanup of sqlite files.
    for suffix in ("", "-wal", "-shm"):
        f = Path(str(db_path) + suffix)
        if f.exists():
            f.unlink()
    os.rmdir(tmp_dir)


def make_round_payload(
    round_id: str = "r1",
    crew=None,
    orders=None,
) -> dict:
    crew = crew or [
        {"id": "w1", "name": "Ada"},
        {"id": "w2", "name": "Bo"},
        {"id": "w3", "name": "Cy"},
    ]
    orders = orders or []
    return {"id": round_id, "crew": crew, "orders": orders}


def order(oid, actor, exit, entry, dur, crew):
    return {
        "id": oid,
        "actor_id": actor,
        "exit_sec": exit,
        "next_entry_sec": entry,
        "duration_sec": dur,
        "eligible_crew": crew,
    }
