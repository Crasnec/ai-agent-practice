"""B03-24B execution controls for the real re-ingestion path (EXC-01..16).

The real OpenAI SDK (via LangChain) runs over an httpx.MockTransport and PostgreSQL writes run through
a fake psycopg connection; sockets are blocked: no network, no API cost, no external DB.
"""
import json
import socket

import httpx
import psycopg
import pytest

import scripts.ingest as ingest
from tests import pdf_fixtures as fx
from tests.test_pdf_quality import KO_PAGES, KOREA1_PAGES

OPENAI_KEY = "placeholder-" + "openai-key-for-mock-transport"
DB_DSN = "postgresql://test:secret-db-pass@db.test:5432/test"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("real network access attempted")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
    monkeypatch.setenv("DATABASE_URL", DB_DSN)
    for k in ("OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "LANGSMITH_API_KEY", "LANGCHAIN_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LANGSMITH_TRACING", "false")


@pytest.fixture
def ko_pdf(tmp_path):
    p = tmp_path / "ko.pdf"
    p.write_bytes(fx.korean_tounicode_pdf(KO_PAGES))
    return p


@pytest.fixture
def broken_pdf(tmp_path):
    p = tmp_path / "broken.pdf"
    p.write_bytes(fx.korea1_without_tounicode_pdf(KOREA1_PAGES))
    return p


class Server:
    """Mock OpenAI HTTP + fake PostgreSQL upsert. Records every request and simulates errors."""

    def __init__(self, emb="ok", db="ok", dim=ingest.EMBEDDING_DIM):
        self.emb, self.db, self.dim = emb, db, dim
        self.emb_requests, self.db_requests, self.other = [], [], []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.openai.com":
            self.emb_requests.append(request)
            return self._embedding(request)
        self.other.append(request)
        return httpx.Response(599)

    def _embedding(self, request):
        if self.emb == "429":
            return httpx.Response(429, json={"error": {"message": "rate limited", "type": "rate_limit"}})
        if self.emb == "500":
            return httpx.Response(500, json={"error": {"message": "server error SECRET-IN-BODY"}})
        if self.emb == "connect":
            raise httpx.ConnectError("connection refused", request=request)
        if self.emb == "read_timeout":
            raise httpx.ReadTimeout("read timed out", request=request)
        texts = json.loads(request.content)["input"]
        if self.emb == "nan":
            vec = [0.01] * (self.dim - 1) + [float("nan")]
        elif self.emb == "inf":
            vec = [0.01] * (self.dim - 1) + [float("inf")]
        else:
            vec = [0.01] * self.dim
        body = {"object": "list", "model": ingest.EMBEDDING_MODEL, "usage": {"prompt_tokens": 7, "total_tokens": 7},
                "data": [{"object": "embedding", "index": i, "embedding": vec} for i in range(len(texts))]}
        return httpx.Response(200, content=json.dumps(body), headers={"content-type": "application/json"})

    def upsert_legacy_chunks(self, rows):
        self.db_requests.append(list(rows))
        if self.db == "500":
            err = psycopg.errors.InternalError("boom SECRET-IN-BODY")
            err.sqlstate = "XX000"
            raise err
        if self.db == "read_timeout":
            raise TimeoutError("db statement timed out")


@pytest.fixture
def patch_db(monkeypatch):
    from scripts.pg_adapters import PostgresRepository

    def attach(server: Server):
        monkeypatch.setattr(PostgresRepository, "upsert_legacy_chunks", lambda self, rows: server.upsert_legacy_chunks(rows))
    return attach


def run(pdf, server, patch_db, **kw):
    patch_db(server)
    kw.setdefault("approved", True)
    return ingest.run(pdf, http_transport=httpx.MockTransport(server.handler), **kw)


def assert_clean(rep):
    text = rep.to_json()
    assert OPENAI_KEY not in text and DB_DSN not in text and "SECRET-IN-BODY" not in text
    assert "안전대" not in text


def test_exc01_one_embedding_request_and_one_upsert(ko_pdf, patch_db):
    s = Server()
    code, rep = run(ko_pdf, s, patch_db)
    assert code == 0, rep.message
    assert len(s.emb_requests) == 1 and rep.embedding_http_requests == 1 and rep.embedding_calls == 1
    assert len(s.db_requests) == 1 and rep.db_http_requests == 1 and rep.db_writes == 1 and not s.other
    sent = json.loads(s.emb_requests[0].content)
    assert sent["model"] == "text-embedding-3-small" and all(isinstance(t, str) for t in sent["input"])
    assert len(sent["input"]) == rep.chunks
    rows = s.db_requests[0]
    assert [r["id"] for r in rows] == rep.chunk_ids and all(len(r["embedding"]) == 1536 for r in rows)
    assert s.emb_requests[0].extensions["timeout"] == {"connect": 30.0, "read": 30.0, "write": 30.0, "pool": 30.0}
    assert s.emb_requests[0].headers.get("x-stainless-retry-count") == "0"
    assert_clean(rep)


def test_exc02_default_clients_are_configured_without_retries():
    counter = ingest.HttpCounter()
    model = ingest.default_embedder(client=ingest.http_client(counter, httpx.MockTransport(Server().handler)))
    assert model.max_retries == 0 and model.request_timeout == 30.0 and model.check_embedding_ctx_length is False
    assert model.client._client.max_retries == 0
    db = ingest.default_db(counter=counter)
    assert db.repo.dsn == DB_DSN and db.repo.timeout_s == ingest.HTTP_TIMEOUT_S


@pytest.mark.parametrize("kind, expected", [("429", "HTTP_429"), ("500", "HTTP_500"),
                                            ("connect", "CONNECTION"), ("read_timeout", "TIMEOUT")])
def test_exc03_06_embedding_errors_are_sent_once_and_write_nothing(ko_pdf, patch_db, kind, expected):
    s = Server(emb=kind)
    code, rep = run(ko_pdf, s, patch_db)
    assert code == 3 and rep.error["kind"] == expected and rep.stage == "embed"
    assert len(s.emb_requests) == 1 and rep.embedding_http_requests == 1
    assert s.db_requests == [] and rep.db_http_requests == 0 and rep.db_writes == 0
    assert "not retried" in rep.message
    assert_clean(rep)


@pytest.mark.parametrize("emb, dim, why", [("ok", 4, "dimension"), ("ok", 1535, "dimension"),
                                            ("nan", 1536, "non-finite"), ("inf", 1536, "non-finite")])
def test_exc07_08_invalid_vectors_write_nothing(ko_pdf, patch_db, emb, dim, why):
    s = Server(emb=emb, dim=dim)
    code, rep = run(ko_pdf, s, patch_db)
    assert code == 3 and rep.error["kind"] == "INVALID_EMBEDDING" and why in rep.message
    assert len(s.emb_requests) == 1 and s.db_requests == [] and rep.db_writes == 0


def test_exc09_quality_fail_creates_no_client(broken_pdf, patch_db, monkeypatch):
    s, made = Server(), []
    real = ingest.http_client
    monkeypatch.setattr(ingest, "http_client", lambda *a, **k: made.append(1) or real(*a, **k))
    code, rep = run(broken_pdf, s, patch_db, strategy="pypdf")
    assert code == 1 and made == [] and s.emb_requests == [] and s.db_requests == []
    assert rep.embedding_http_requests is None and rep.db_http_requests is None


def test_exc10_expect_chunks_mismatch_blocks_before_any_client(ko_pdf, patch_db, monkeypatch):
    s, made = Server(), []
    real = ingest.http_client
    monkeypatch.setattr(ingest, "http_client", lambda *a, **k: made.append(1) or real(*a, **k))
    code, rep = run(ko_pdf, s, patch_db, expected_chunks=99)
    assert code == 1 and rep.stage == "scope_check" and made == [] and s.emb_requests == [] and s.db_requests == []
    code, rep = run(ko_pdf, s, patch_db, expected_chunks=rep.chunks)
    assert code == 0 and len(s.emb_requests) == 1 and len(s.db_requests) == 1


@pytest.mark.parametrize("kind, expected, sql_code", [("500", "DB_API_ERROR", "XX000"), ("read_timeout", "TIMEOUT", None)])
def test_exc11_db_write_failure_is_not_retried_and_state_unknown(ko_pdf, patch_db, kind, expected, sql_code):
    s = Server(db=kind)
    code, rep = run(ko_pdf, s, patch_db)
    assert code == 4 and rep.error["kind"] == expected and rep.error["code"] == sql_code and rep.stage == "store"
    assert len(s.db_requests) == 1 and rep.db_http_requests == 1 and rep.db_writes == 1
    assert "DATABASE STATE UNKNOWN" in rep.message and "not retried" in rep.message
    assert_clean(rep)


def test_exc12_report_failure_after_write_points_to_db_check(ko_pdf, patch_db, tmp_path, monkeypatch, capsys):
    s = Server()
    patch_db(s)

    def fail(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(ingest, "atomic_write_text", fail)
    code = ingest.main([str(ko_pdf), "--approved", "--report", str(tmp_path / "r.json")],
                       http_transport=httpx.MockTransport(s.handler))
    err = capsys.readouterr().err
    assert code == 2 and len(s.db_requests) == 1
    assert "report not written" in err and "verify the database by query" in err and "exit 0" in err
    assert OPENAI_KEY not in err and DB_DSN not in err


def test_exc13_cli_expect_chunks_flag(ko_pdf, patch_db, capsys):
    s = Server()
    patch_db(s)
    code = ingest.main([str(ko_pdf), "--approved", "--expect-chunks", "999"], http_transport=httpx.MockTransport(s.handler))
    assert code == 1 and s.emb_requests == [] and s.db_requests == []
    assert "--expect-chunks" in capsys.readouterr().err


def test_exc14_classify_error_never_carries_message():
    req = httpx.Request("POST", "https://api.openai.com/v1/embeddings")
    info = ingest.classify_error(httpx.ReadTimeout("token sk-leak", request=req))
    assert info == {"kind": "TIMEOUT", "type": "ReadTimeout", "status_code": None, "code": None}
    assert "sk-leak" not in json.dumps(info)


def test_exc15_vector_problem_rules():
    assert ingest.vector_problem([[0.1] * 3, [0.2] * 3], 2, None) is None
    assert ingest.vector_problem([[0.1] * 3, [0.2] * 2], 2, None)
    assert ingest.vector_problem([[0.1] * 3], 2, None)
    assert ingest.vector_problem([[True, 0.1, 0.2]], 1, None)
    assert ingest.vector_problem([[0.1] * 3], 1, 1536)


def test_exc16_injected_fakes_keep_working_without_http_counts(ko_pdf):
    from tests.test_ingest_pipeline import Spy
    spy = Spy()
    code, rep = ingest.run(ko_pdf, approved=True, embedder_factory=spy.embedder, db_factory=spy.db)
    assert code == 0 and rep.embedding_http_requests is None and rep.db_http_requests is None
