"""Gate C live code paths without external services (PostgreSQL + OpenAI adapters, doc_service, online live, batch live)."""
from __future__ import annotations

import json
import socket
import threading

import httpx
import pytest

from scripts import adapters, doc_service, pg_adapters
from scripts.adapters import DuplicateContent, MockEmbedder, MockRepository
from scripts.pdf_engine import EMBEDDING_DIM
from tests import pdf_fixtures as fx
from tests.test_pdf_quality import KO_PAGES

SECRET_TEXT = "secret-echo-" + "x" * 8


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    real = socket.socket.connect

    def guard(self, addr):
        host = addr[0] if isinstance(addr, tuple) else addr
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise OSError("network disabled in tests")
        return real(self, addr)
    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(OSError("network disabled")))


def transport(handler):
    def make(timeout):
        return httpx.Client(transport=httpx.MockTransport(handler), timeout=timeout)
    return make


class FakeCur:
    def __init__(self, row=None, rows=None):
        self._row, self._rows = row, rows

    def fetchone(self):
        return self._row

    def fetchall(self):
        return list(self._rows or [])


def fake_repo(handler):
    counter = pg_adapters.OpCounter()

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def commit(self):
            pass

        def execute(self, sql, params=None):
            return handler(sql, params)

    return pg_adapters.PostgresRepository("postgresql://test:test@db.test/test", run_id="t1",
                                          counter=counter, connect=FakeConn), counter


# ---------------------------------------------------------------- S: adapters
def test_s01_embedder_counts_and_budget_refuses_before_sending(monkeypatch):
    sent = []

    def handler(req):
        sent.append(req.url.path)
        n = len(json.loads(req.content)["input"])
        return httpx.Response(200, json={"data": [{"index": i, "embedding": [0.1] * 4} for i in range(n)],
                                         "usage": {"total_tokens": 7}})
    monkeypatch.setattr(pg_adapters, "_client", transport(handler))
    counter = pg_adapters.OpCounter()
    e = pg_adapters.OpenAIEmbedder("k", counter=counter, budget=pg_adapters.RequestBudget({"embedding": 1}))
    assert len(e.embed_documents(["a", "b"])) == 2
    with pytest.raises(pg_adapters.BudgetExceeded):
        e.embed_documents(["c"])
    assert sent == ["/v1/embeddings"] and counter.snapshot() == {"embedding": 1} and e.usage_tokens == 7


def test_s02_embedder_deadline_and_error_without_body(monkeypatch):
    monkeypatch.setattr(pg_adapters, "_client", transport(lambda r: httpx.Response(429, json={"error": {"message": SECRET_TEXT}})))
    now = [100.0]
    e = pg_adapters.OpenAIEmbedder("k", counter=pg_adapters.OpCounter(), deadline=101.0, clock=lambda: now[0])
    with pytest.raises(TimeoutError):
        e.embed_documents(["a"])
    assert e.requests == 0
    e.deadline = 200.0
    with pytest.raises(pg_adapters.HttpError) as info:
        e.embed_documents(["a"])
    assert SECRET_TEXT not in str(info.value) and info.value.status_code == 429


def test_s03_register_maps_duplicate_and_legacy():
    answers = iter([{"registration": "DUPLICATE", "document": {"doc_id": "a@v1", "state": "ACTIVE", "chunk_count": 2}},
                    {"registration": "LEGACY_PROTECTED", "document": None},
                    {"registration": "NEW_VERSION", "document": {"doc_id": "a@v2", "version": 2, "state": "PROCESSING"}}])
    seen = []

    def handler(sql, params):
        seen.append((sql, params))
        return FakeCur(row={"res": next(answers)})
    repo, counter = fake_repo(handler)
    kw = dict(sha256="a" * 64, document_key="a", filename="a.pdf", size=10, origin="local-batch")
    with pytest.raises(DuplicateContent) as dup:
        repo.register(**kw)
    assert dup.value.existing["doc_id"] == "a@v1" and dup.value.existing["chunks"] == 2
    with pytest.raises(pg_adapters.LegacyProtected):
        repo.register(**kw)
    rec, reg = repo.register(**kw)
    assert reg == "NEW_VERSION" and rec["doc_id"] == "a@v2"
    assert "poc_register_document" in seen[0][0] and seen[0][1][5] == "t1" and seen[0][1][4] == "local"
    assert counter.snapshot() == {"db_rpc": 3}


def test_s04_update_only_while_processing_and_never_sets_active():
    seen = []

    def handler(sql, params):
        seen.append((sql, params))
        return FakeCur(row={"doc_id": "a@v1", "state": "FAILED"})
    repo, _ = fake_repo(handler)
    repo.update("a@v1", state="ACTIVE", message="m", chunks=3, outcome="DONE")
    repo.update("a@v1", state="FAILED", reason="EMBEDDING_FAILED", retryable=True)
    (sql1, _), (sql2, _) = seen
    head1, head2 = sql1.split(" returning ")[0], sql2.split(" returning ")[0]
    assert "state = 'PROCESSING'" in head1 and "state = %s" not in head1 and "chunk_count" not in head1
    assert "state = %s" in head2 and "deadline_at = %s" in head2


def test_s05_activate_requires_expected_count_and_store_uses_rpc():
    seen = []

    def handler(sql, params):
        seen.append((sql, params))
        return FakeCur(row={"res": {"superseded": ["a@v1"]}} if "activate" in sql else {"res": 2})
    repo, counter = fake_repo(handler)
    with pytest.raises(adapters.AdapterError):
        repo.activate("a@v2")
    repo.upsert_chunks("a@v2", [{"id": "s:1:0", "source": "a.pdf", "page": 1, "content": "c", "embedding": [0.0]}])
    assert repo.activate("a@v2", expected_chunks=1, parser="pypdf") == ["a@v1"]
    assert "poc_store_chunks" in seen[0][0] and "poc_activate_document" in seen[1][0]
    assert seen[1][1][1] == 1 and counter.snapshot() == {"db_write": 2}


# ---------------------------------------------------------------- D: doc_service
def pdf(tmp_path, pages=KO_PAGES, name="manual_v1.pdf"):
    p = tmp_path / name
    p.write_bytes(fx.korean_tounicode_pdf(pages))
    return p


def test_d01_deadline_blocks_before_embedding(tmp_path):
    p = pdf(tmp_path)
    repo, emb = MockRepository(), MockEmbedder(EMBEDDING_DIM)
    import hashlib
    res = doc_service.process_document(p, sha256=hashlib.sha256(p.read_bytes()).hexdigest(), repo=repo, embedder=emb,
                                       document_key="manual", filename=p.name, origin="online", dim=EMBEDDING_DIM,
                                       deadline=105.0, clock=lambda: 100.0)
    assert res["status"] == "LOCAL_REQUIRED" and res["reason"] == "TIME_BUDGET_EXCEEDED" and emb.requests == 0


def test_d02_activation_failure_keeps_previous_active(tmp_path):
    import hashlib
    p1 = pdf(tmp_path, name="m_v1.pdf")
    p2 = pdf(tmp_path, pages=[["다른 문서 내용", "안전모 착용 점검", "보호구 관리 기준"]], name="m_v2.pdf")
    repo, emb = MockRepository(), MockEmbedder(EMBEDDING_DIM)
    doc_service.process_document(p1, sha256=hashlib.sha256(p1.read_bytes()).hexdigest(), repo=repo, embedder=emb,
                                 document_key="m", filename=p1.name, origin="online", dim=EMBEDDING_DIM)
    repo.activate = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db error"))
    res = doc_service.process_document(p2, sha256=hashlib.sha256(p2.read_bytes()).hexdigest(), repo=repo, embedder=emb,
                                       document_key="m", filename=p2.name, origin="online", dim=EMBEDDING_DIM)
    assert res["status"] == "FAILED" and res["reason"] == "ACTIVATION_FAILED"
    assert repo.active("m")["doc_id"] == "m@v1"


# ---------------------------------------------------------------- U: online live mode (fakes)
def test_u01_live_register_duplicate_and_status(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from api import documents
    from api.index import app
    repo = MockRepository()
    storage = pg_adapters.LocalFileStorage(tmp_path / "storage")
    monkeypatch.setenv("ONLINE_INGEST_MODE", "live")
    monkeypatch.setenv("POC_TOKEN", "live-tok")
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:test@db.test/test")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    documents.reset_live()
    monkeypatch.setattr(documents, "_repo", lambda **kw: repo)
    monkeypatch.setattr(documents, "_storage", lambda: storage)
    monkeypatch.setattr(pg_adapters, "OpenAIEmbedder", lambda *a, **k: MockEmbedder(EMBEDDING_DIM))
    c = TestClient(app)
    hdr = {"Authorization": "Bearer live-tok", "Content-Type": "application/pdf", "X-Filename": "manual.pdf"}
    data = fx.korean_tounicode_pdf(KO_PAGES)
    r1 = c.post("/api/documents", content=data, headers=hdr)
    assert r1.status_code == 201 and r1.json()["mode"] == "LIVE" and r1.json()["adapters"]["repository"] == "POSTGRES"
    r2 = c.post("/api/documents", content=data, headers=hdr)
    assert r2.status_code == 409 and r2.json()["status"] == "DUPLICATE"
    st = c.get(f"/api/documents/{r1.json()['document_id']}", headers={"Authorization": "Bearer live-tok"})
    assert st.status_code == 200 and st.json()["state"] == "ACTIVE"
    documents.reset_live()


def test_u02_live_concurrent_duplicates(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from api import documents
    from api.index import app
    repo = MockRepository()
    storage = pg_adapters.LocalFileStorage(tmp_path / "storage")
    monkeypatch.setenv("ONLINE_INGEST_MODE", "live")
    monkeypatch.setenv("POC_TOKEN", "live-tok")
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:test@db.test/test")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    documents.reset_live()
    monkeypatch.setattr(documents, "_repo", lambda **kw: repo)
    monkeypatch.setattr(documents, "_storage", lambda: storage)
    monkeypatch.setattr(pg_adapters, "OpenAIEmbedder", lambda *a, **k: MockEmbedder(EMBEDDING_DIM))
    c = TestClient(app)
    hdr = {"Authorization": "Bearer live-tok", "Content-Type": "application/pdf", "X-Filename": "manual.pdf"}
    data = fx.korean_tounicode_pdf(KO_PAGES)
    codes, barrier = [], threading.Barrier(4)

    def go():
        barrier.wait()
        codes.append(c.post("/api/documents", content=data, headers=hdr).status_code)
    threads = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(codes) == [201, 409, 409, 409]
    documents.reset_live()


# ---------------------------------------------------------------- L: batch_ingest --mode live
def test_l01_batch_live_requires_flags_and_respects_cost_line(tmp_path, monkeypatch):
    from scripts import batch_ingest
    p = pdf(tmp_path)
    out = tmp_path / "m.json"
    with pytest.raises(SystemExit):
        batch_ingest.main([str(p), "--manifest", str(out), "--mode", "live"])
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:test@db.test/test")
    repo, emb = MockRepository(), MockEmbedder(EMBEDDING_DIM)
    monkeypatch.setattr(batch_ingest, "live_adapters", lambda a: (repo, emb, pg_adapters.OpCounter()))
    code = batch_ingest.main([str(p), "--manifest", str(out), "--mode", "live", "--approved",
                              "--run-id", "test1", "--max-embedding-requests", "5", "--max-cost-usd", "0.01"])
    assert code == 0 and repo.consistency()["active"] == 1
