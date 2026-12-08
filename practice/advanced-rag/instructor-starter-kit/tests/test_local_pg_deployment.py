"""Integration tests against the local PostgreSQL + pgvector + pg_trgm instance and unified web server."""
from __future__ import annotations

import os
from pathlib import Path
import uuid

from dotenv import dotenv_values
import psycopg
import pytest
from fastapi.testclient import TestClient

import api.agent as agent_api
import api.documents as documents_api
from agentic.graph import AgentService, Deps, mock_deps
from agentic.retrieval import LocalHashEmbeddings, PostgresSearchBackend
from agentic.store import PostgresAgentStore, SqliteAgentStore, owner_hash
from api.index import app as api_app
from scripts import pg_adapters
from scripts.adapters import MockEmbedder
from scripts.pdf_engine import EMBEDDING_DIM
from scripts.pg_adapters import PostgresRepository
from tests import pdf_fixtures as fx

KIT_DIR = Path(__file__).resolve().parent.parent
LOCAL_DSN = os.getenv("DATABASE_URL") or dotenv_values(KIT_DIR / ".env.local").get("DATABASE_URL") or ""
ADMIN_DATABASE_URL = "postgresql:///instructor_poc?host=/tmp/instructor-poc-pgsock"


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


def _cleanup_doc(doc_key: str) -> None:
    with psycopg.connect(ADMIN_DATABASE_URL) as conn:
        ids = [r[0] for r in conn.execute("select doc_id from public.poc_documents where document_key = %s", (doc_key,)).fetchall()]
        if ids:
            conn.execute("delete from public.poc_chunks where document_id = any(%s)", (ids,))
            conn.execute("delete from public.poc_documents where document_key = %s", (doc_key,))
        conn.commit()


def _cleanup_thread(thread_id: str) -> None:
    with psycopg.connect(ADMIN_DATABASE_URL) as conn:
        for tbl in ("poc_agent_events", "poc_agent_writes", "poc_agent_checkpoints", "poc_agent_memory", "poc_agent_threads"):
            conn.execute(f"delete from public.{tbl} where thread_id = %s", (thread_id,))
        conn.execute("delete from public.poc_agent_calls where run_id = %s", (thread_id,))
        conn.commit()


@PG_REQUIRED
def test_pg_extensions_and_consistency():
    with psycopg.connect(LOCAL_DSN) as conn:
        exts = {r[0] for r in conn.execute("select extname from pg_extension").fetchall()}
    assert {"vector", "pg_trgm"} <= exts
    repo = PostgresRepository(LOCAL_DSN)
    cons = repo.consistency()
    assert cons["ok"] and cons["active_documents"] >= 8


@PG_REQUIRED
def test_pg_live_upload_search_and_sqlite_mock_separation(monkeypatch, tmp_path):
    doc_key = f"pgtest-{uuid.uuid4().hex[:8]}"
    token = "pg-test-token"
    monkeypatch.setenv("DATABASE_URL", LOCAL_DSN)
    monkeypatch.setenv("ONLINE_INGEST_MODE", "live")
    monkeypatch.setenv("LOCAL_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("POC_TOKEN", token)
    monkeypatch.setenv("AGENT_SQLITE_PATH", str(tmp_path / "mock.sqlite3"))
    monkeypatch.setattr(pg_adapters, "OpenAIEmbedder", lambda *a, **k: MockEmbedder(EMBEDDING_DIM))
    documents_api.reset_live()
    agent_api._mock.clear()

    unique_fact = f"테스트장비-{uuid.uuid4().hex[:6]} 점검 주기는 14일마다 실시한다."
    pdf = fx.korean_tounicode_pdf([[
        "합성 교육 자료 가상 사업장 전용 실제 기준 아님",
        "가상 사업장 특수 장비 점검 지침",
        unique_fact,
        "작업 전 안전 상태를 확인하고 기록한다.",
    ]])

    c = TestClient(api_app)
    thread_id = None
    try:
        pol = c.get("/api/documents/policy").json()
        assert pol["mode"] == "live" and pol["upload"] == "request-body"

        r = c.post(
            "/api/documents",
            content=pdf,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/pdf",
                "X-Filename": f"{doc_key}.pdf",
                "X-Document-Key": doc_key,
                "X-Material": "synthetic",
                "X-Notice": "%ED%95%A9%EC%84%B1%20%EA%B5%90%EC%9C%A1%20%EC%9E%90%EB%A3%8C",
            },
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["status"] == "DONE" and body["mode"] == "LIVE"
        assert body["adapters"]["repository"] == "POSTGRES"

        st = c.get(f"/api/documents/{body['document_id']}", headers={"Authorization": f"Bearer {token}"})
        assert st.status_code == 200 and st.json()["state"] == "ACTIVE"

        # MOCK agent stays strictly on SQLite
        assert isinstance(mock_deps().store, SqliteAgentStore)
        ar = c.post(
            "/api/agent/runs",
            json={"question": "사다리 설치 각도는 몇 도인가요?"},
            headers={"X-Agent-User": "pgtester"},
        )
        assert ar.status_code == 200 and ar.json()["status"] == "DONE" and "75" in ar.json()["answer"]
        assert PostgresAgentStore(LOCAL_DSN).get_thread(ar.json()["thread_id"]) is None

        # LIVE PostgreSQL store + hybrid pgvector/pg_trgm backend
        pg_store = PostgresAgentStore(LOCAL_DSN)
        pg_backend = PostgresSearchBackend(LOCAL_DSN, keyword="pg_trgm")
        pg_svc = AgentService(Deps(store=pg_store, backend=pg_backend, base_embeddings=LocalHashEmbeddings(EMBEDDING_DIM),
                                   model=None, live=False, scope="pg-test"))
        pg_res = pg_svc.start("사다리 설치 각도는 몇 도인가요?", owner_hash("pgtester"))
        thread_id = pg_res["thread_id"]
        assert pg_res["status"] == "DONE" and "75" in pg_res["answer"]
        assert pg_store.get_thread(thread_id)["status"] == "DONE"
        assert len(pg_store.list_checkpoints(thread_id, "")) >= 1

        # Newly uploaded PDF is searchable via pg_trgm
        hits = pg_backend.search(None, ["점검", "주기", "14일"], 4, materials=None, keyword=True)
        assert any(h.get("document_key") == doc_key for h in hits)

        # pgvector RPCs directly
        qvec = LocalHashEmbeddings(EMBEDDING_DIM).embed_query("사다리 각도 75도")
        repo = PostgresRepository(LOCAL_DSN)
        assert len(repo.match_chunks(qvec, match_count=2)) == 2
        assert len(repo.match_active_chunks(qvec, match_count=2)) == 2
        assert len(repo.match_active_chunks_multi([qvec], match_count=2)) == 2
    finally:
        documents_api.reset_live()
        agent_api._mock.clear()
        _cleanup_doc(doc_key)
        if thread_id:
            _cleanup_thread(thread_id)


def test_unified_server_serves_dist_and_api(tmp_path):
    from server import UnifiedApp
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id='root'>ok</div>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")

    c = TestClient(UnifiedApp(api_app, dist))
    assert c.get("/").status_code == 200 and "id='root'" in c.get("/").text
    assert c.get("/assets/app.js").status_code == 200 and "console.log" in c.get("/assets/app.js").text
    assert c.get("/assets/missing.js").status_code == 404
    assert c.get("/some/spa/route").status_code == 200
    assert c.get("/api/health").json()["status"] == "ok"
