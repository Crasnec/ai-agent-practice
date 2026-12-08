"""Tests for /api/crud INSERT endpoint backed by local PostgreSQL."""
from __future__ import annotations

import os
from pathlib import Path
import uuid

from dotenv import dotenv_values
import psycopg
import pytest
from fastapi.testclient import TestClient

from api.index import app

KIT_DIR = Path(__file__).resolve().parent.parent
LOCAL_DSN = os.getenv("DATABASE_URL") or dotenv_values(KIT_DIR / ".env.local").get("DATABASE_URL") or ""


def _pg_available() -> bool:
    if not LOCAL_DSN:
        return False
    try:
        with psycopg.connect(LOCAL_DSN, connect_timeout=2) as conn:
            conn.execute("select 1")
        return True
    except Exception:
        return False


PG_REQUIRED = pytest.mark.skipif(not _pg_available(), reason="local PostgreSQL not running")


def test_crud_endpoint_auth_and_disable_gates(monkeypatch):
    monkeypatch.delenv("CRUD_ENABLED", raising=False)
    monkeypatch.delenv("CRUD_API_TOKEN", raising=False)
    c = TestClient(app)
    assert c.get("/api/crud/health").status_code == 403
    assert c.post("/api/crud", json={"content": "hello"}).status_code == 403

    monkeypatch.setenv("CRUD_ENABLED", "1")
    monkeypatch.setenv("CRUD_API_TOKEN", "crud-secret")
    assert c.get("/api/crud/health", headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert c.post("/api/crud", json={"content": "hello"}, headers={"Authorization": "Bearer wrong"}).status_code == 403


@PG_REQUIRED
def test_crud_endpoint_live_postgres(monkeypatch):
    monkeypatch.setenv("CRUD_ENABLED", "1")
    monkeypatch.setenv("CRUD_API_TOKEN", "crud-secret")
    monkeypatch.setenv("DATABASE_URL", LOCAL_DSN)
    monkeypatch.delenv("DB_SCHEMA", raising=False)
    hdr = {"Authorization": "Bearer crud-secret"}
    c = TestClient(app)

    h = c.get("/api/crud/health", headers=hdr)
    assert h.status_code == 200
    assert h.json() == {"status": "ok", "module": "crud", "database_connected": True}

    marker = f"pg-crud-test-{uuid.uuid4().hex[:8]}"
    row_id = None
    try:
        r = c.post("/api/crud", json={"content": marker}, headers=hdr)
        assert r.status_code == 201
        body = r.json()
        assert body["status"] == "success" and body["operation"] == "CREATE"
        assert body["content"] == marker and isinstance(body["id"], int) and body["created_at"]
        row_id = body["id"]

        # Schema mismatch must fail closed with 403
        monkeypatch.setenv("DB_SCHEMA", "nonexistent_schema")
        assert c.get("/api/crud/health", headers=hdr).status_code == 403
    finally:
        if row_id is not None:
            with psycopg.connect("postgresql:///instructor_poc?host=/tmp/instructor-poc-pgsock") as conn:
                conn.execute("delete from public.crud_test where id = %s", (row_id,))
                conn.commit()
