"""Security hardening regression tests (path traversal, headers, LIVE kill-switch, DSN redaction, MCP DNS rebinding, PG auth/pooling)."""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient

import api.agent as agent_api
from api.index import app as api_app
from agentic.tracing import redact
from scripts.pg_adapters import close_pg_pools, pg_connection
from server import UnifiedApp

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


def test_sec01_static_path_traversal_blocks_sibling_prefix(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html>ok", encoding="utf-8")
    # Sibling directory sharing the `dist` string prefix
    sibling = tmp_path / "dist_secret"
    sibling.mkdir()
    (sibling / "leak.txt").write_text("TOP_SECRET", encoding="utf-8")

    c = TestClient(UnifiedApp(api_app, dist))
    r = c.get("/../dist_secret/leak.txt")
    assert r.status_code == 404 and "TOP_SECRET" not in r.text


def test_sec02_security_headers_on_static_and_api(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html>ok", encoding="utf-8")
    c = TestClient(UnifiedApp(api_app, dist))

    r_root = c.get("/")
    assert r_root.headers.get("x-content-type-options") == "nosniff"
    assert r_root.headers.get("x-frame-options") == "DENY"
    assert r_root.headers.get("referrer-policy") == "no-referrer"
    assert "frame-ancestors 'none'" in (r_root.headers.get("content-security-policy") or "")

    r_api = c.get("/api/health")
    assert r_api.headers.get("x-content-type-options") == "nosniff"
    assert r_api.headers.get("x-frame-options") == "DENY"
    assert r_api.headers.get("cache-control") == "no-store"


def test_sec03_agent_live_kill_switch_blocks_all_live_endpoints(monkeypatch):
    monkeypatch.setenv("POC_TOKEN", "sec-tok")
    monkeypatch.setenv("LIVE_ENABLED", "1")
    monkeypatch.setenv("AGENT_LIVE_ENABLED", "1")
    c = TestClient(api_app)
    sess = c.post("/api/agent/session", json={"user": "alice"},
                  headers={"Authorization": "Bearer sec-tok"}).json()["session"]

    # Operator flips kill-switch off
    monkeypatch.setenv("AGENT_LIVE_ENABLED", "0")
    tid = str(uuid.uuid4())
    hdr = {"X-Agent-Session": sess}
    auth_hdr = {**hdr, "Authorization": "Bearer sec-tok"}
    assert c.post("/api/agent/runs", json={"question": "테스트 질문", "live": True}, headers=auth_hdr).status_code == 403
    assert c.get(f"/api/agent/runs/{tid}?live=true", headers=hdr).status_code == 403
    assert c.post(f"/api/agent/runs/{tid}/resume?live=true", headers=auth_hdr).status_code == 403
    assert c.post(f"/api/agent/runs/{tid}/cancel?live=true", headers=hdr).status_code == 403


def test_sec04_tracing_redacts_postgres_dsn():
    dsn = "postgresql://service_role:SuperSecretPass123@127.0.0.1:5432/instructor_poc"
    cleaned = redact({"msg": f"failed connecting to {dsn}", "alt": "postgres://u:p@db/app"})
    assert "SuperSecretPass123" not in cleaned["msg"] and "[REDACTED]" in cleaned["msg"]
    assert "u:p" not in cleaned["alt"] and "[REDACTED]" in cleaned["alt"]


def test_sec05_mcp_dns_rebinding_blocks_untrusted_host(monkeypatch):
    from agentic import mcp_server
    monkeypatch.setenv("MCP_ENABLED", "1")
    monkeypatch.setenv("POC_TOKEN", "mcp-sec-tok")
    monkeypatch.setattr(mcp_server, "_admitted", {"n": 0})
    c = TestClient(api_app)
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
    hdr = {"Authorization": "Bearer mcp-sec-tok", "Accept": "application/json, text/event-stream",
           "Content-Type": "application/json", "Host": "evil.attacker.example"}
    r = c.post("/api/mcp", json=body, headers=hdr)
    assert r.status_code == 421


@pytest.mark.skipif(not _pg_available(), reason="local PostgreSQL not running")
def test_sec06_postgres_tcp_rejects_passwordless_and_pool_reuses_connections():
    # TCP without password must fail (scram-sha-256 enforced, no trust auth)
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect("postgresql://runner@127.0.0.1:5432/instructor_poc", connect_timeout=2)

    # Connection pool reuses the same backend PID across sequential checkouts
    close_pg_pools()
    with pg_connection(LOCAL_DSN) as c1:
        pid1 = c1.execute("select pg_backend_pid() as pid").fetchone()["pid"]
    with pg_connection(LOCAL_DSN) as c2:
        pid2 = c2.execute("select pg_backend_pid() as pid").fetchone()["pid"]
    assert pid1 == pid2
    close_pg_pools()
