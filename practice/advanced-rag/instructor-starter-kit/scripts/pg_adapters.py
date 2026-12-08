"""Live adapters: OpenAI embeddings, PostgreSQL (pgvector + pg_trgm) repository, and local disk PDF storage.

Same repository/embedder/storage interfaces as scripts/adapters.py (Mock), so batch, online
registration, query retrieval, and tests share one service layer.

Every external request is sent once (no transport retries), with an explicit timeout, and
counted by operation type in `OpCounter`. `RequestBudget` refuses a request BEFORE it is sent
when its cap is reached. Secrets (`DATABASE_URL`, `OPENAI_API_KEY`) are read from the
environment by the caller and never logged.

Schema: db/schema.sql + db/migrations/002..004.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import queue
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

from scripts.adapters import AdapterError, DuplicateContent, MockStorage
from scripts.evidence import strip_notice

EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_PRICE_PER_1M = 0.02          # USD per 1M input tokens
DEFAULT_STORAGE_DIR = Path(__file__).resolve().parent.parent / "local_data" / "storage"

DOC_COLUMNS = (
    "doc_id,document_key,version,sha256,filename,size_bytes,origin,run_id,state,is_active,"
    "reason,retryable,message,parser,parser_version,chunk_count,storage_bucket,storage_path,"
    "attempts,deadline_at,created_at,updated_at,processed_at,material,notice"
)


class BudgetExceeded(AdapterError):
    pass


class LegacyProtected(DuplicateContent):
    """The file's chunk ids already exist as legacy rows: never re-registered (would overwrite them)."""

    def __init__(self, sha256: str):
        super().__init__({"doc_id": None, "sha256": sha256, "state": "LEGACY", "reason": "LEGACY_PROTECTED"})


class OpCounter:
    """Thread-safe counts of external requests actually sent, by operation type."""

    def __init__(self):
        self._lock = threading.Lock()
        self.counts: dict[str, int] = {}

    def add(self, op: str) -> None:
        with self._lock:
            self.counts[op] = self.counts.get(op, 0) + 1

    def snapshot(self) -> dict:
        with self._lock:
            return dict(sorted(self.counts.items()))


class RequestBudget:
    """Hard cap per operation type (e.g. {"embedding": 15}); checked and reserved before a request is sent."""

    def __init__(self, caps: dict[str, int] | None = None, used: dict[str, int] | None = None):
        self._lock = threading.Lock()
        self.caps, self.used = dict(caps or {}), dict(used or {})

    def take(self, op: str) -> None:
        with self._lock:
            cap = self.caps.get(op)
            if cap is not None and self.used.get(op, 0) >= cap:
                raise BudgetExceeded(f"{op} request cap {cap} reached; nothing sent")
            self.used[op] = self.used.get(op, 0) + 1


def _client(timeout: float):
    import httpx
    return httpx.Client(timeout=httpx.Timeout(timeout), transport=httpx.HTTPTransport(retries=0), follow_redirects=False)


class HttpError(AdapterError):
    def __init__(self, op: str, status: int, code: str = ""):
        super().__init__(f"{op} failed: HTTP {status}{(' ' + code) if code else ''}")
        self.op, self.status_code, self.code = op, status, (code or None)


def _error_code(resp) -> str:
    """Only a short machine code from an error body, never the message."""
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        return ""
    if isinstance(body, dict):
        for k in ("code", "error", "statusCode"):
            v = body.get(k)
            if isinstance(v, (str, int)) and len(str(v)) <= 40:
                return str(v)
    return ""


def estimate_tokens(texts: list[str]) -> int:
    """Upper-bound token estimate without a tokenizer download: 1 token per character."""
    return sum(len(t) for t in texts)


class OpenAIEmbedder:
    """text-embedding-3-small, one HTTP request per embed_documents call, no retries, deadline-aware timeout."""

    def __init__(self, api_key: str, *, counter: OpCounter, budget: RequestBudget | None = None, timeout_s: float = 30.0,
                 deadline: float | None = None, clock=time.monotonic, model: str = EMBEDDING_MODEL):
        self.api_key, self.counter, self.budget = api_key, counter, budget or RequestBudget()
        self.timeout_s, self.deadline, self.clock, self.model = timeout_s, deadline, clock, model
        self.requests, self.estimated_tokens, self.usage_tokens = 0, 0, 0

    def _timeout(self) -> float:
        if self.deadline is None:
            return self.timeout_s
        remaining = self.deadline - self.clock()
        if remaining < 2.0:
            raise TimeoutError("processing deadline reached before the embedding request; nothing sent")
        return min(self.timeout_s, remaining)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        timeout = self._timeout()
        self.budget.take("embedding")
        self.counter.add("embedding")
        self.requests += 1
        self.estimated_tokens += estimate_tokens(texts)
        with _client(timeout) as c:
            r = c.post("https://api.openai.com/v1/embeddings", headers={"Authorization": "Bearer " + self.api_key},
                       json={"model": self.model, "input": texts})
        if r.status_code != 200:
            raise HttpError("embedding", r.status_code, _error_code(r))
        body = r.json()
        self.usage_tokens += int((body.get("usage") or {}).get("total_tokens") or 0)
        data = sorted(body.get("data") or [], key=lambda d: d.get("index", 0))
        return [d.get("embedding") for d in data]

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]

    def cost_usd(self) -> float:
        tokens = self.usage_tokens or self.estimated_tokens
        return tokens * EMBEDDING_PRICE_PER_1M / 1_000_000


def database_url(explicit: str | None = None) -> str:
    url = (explicit or os.getenv("DATABASE_URL") or "").strip()
    if not url:
        raise KeyError("DATABASE_URL")
    return url


def local_storage_dir(path: str | Path | None = None) -> Path:
    raw = str(path) if path is not None else (os.getenv("LOCAL_STORAGE_DIR") or str(DEFAULT_STORAGE_DIR))
    p = Path(raw)
    p.mkdir(parents=True, exist_ok=True)
    return p


class LocalFileStorage(MockStorage):
    """Content-addressed local disk storage for uploaded PDFs (key = <sha256>.pdf)."""


def _iso(val: Any) -> Any:
    if isinstance(val, datetime):
        if val.tzinfo is None:
            val = val.replace(tzinfo=timezone.utc)
        return val.isoformat()
    return val


def _normalize_doc(rec: dict | None) -> dict | None:
    if rec is None:
        return None
    out = {k: _iso(v) for k, v in rec.items()}
    out["chunks"] = rec.get("chunk_count", 0)
    out["size"] = rec.get("size_bytes")
    out["created_utc"] = out.get("created_at")
    out["updated_utc"] = out.get("updated_at")
    dl = rec.get("deadline_at")
    if isinstance(dl, datetime):
        dl_utc = dl if dl.tzinfo else dl.replace(tzinfo=timezone.utc)
        interrupted = rec.get("state") == "PROCESSING" and dl_utc < datetime.now(timezone.utc)
    elif isinstance(dl, str):
        try:
            interrupted = rec.get("state") == "PROCESSING" and datetime.fromisoformat(dl.replace("Z", "+00:00")) < datetime.now(timezone.utc)
        except ValueError:
            interrupted = False
    else:
        interrupted = False
    out["interrupted"] = bool(interrupted)
    return out


class _PgPool:
    """Lightweight thread-safe bounded PostgreSQL connection pool (prevents connection exhaustion)."""

    def __init__(self, dsn: str, max_size: int = 16):
        self.dsn = dsn
        self.max_size = max(int(max_size), 1)
        self._sem = threading.BoundedSemaphore(self.max_size)
        self._idle: queue.LifoQueue = queue.LifoQueue()

    @contextlib.contextmanager
    def connection(self, timeout_s: float = 15.0):
        if not self._sem.acquire(timeout=max(float(timeout_s), 1.0)):
            raise TimeoutError("PostgreSQL connection pool exhausted")
        conn = None
        try:
            while True:
                try:
                    cand = self._idle.get_nowait()
                except queue.Empty:
                    break
                if not cand.closed and not cand.broken:
                    conn = cand
                    break
                with contextlib.suppress(Exception):
                    cand.close()
            if conn is None:
                conn = psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=max(int(timeout_s), 1))
            yield conn
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                conn.rollback()
        except BaseException:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
                conn = None
            raise
        finally:
            if conn is not None and not conn.closed and not conn.broken:
                self._idle.put(conn)
            elif conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
            self._sem.release()


_pools_lock = threading.Lock()
_pools: dict[str, _PgPool] = {}


def pg_connection(dsn: str, *, timeout_s: float = 15.0):
    """Context manager yielding a pooled psycopg connection for `dsn`."""
    try:
        max_size = max(int(os.getenv("PG_POOL_MAX_SIZE", "16")), 1)
    except ValueError:
        max_size = 16
    with _pools_lock:
        pool = _pools.get(dsn)
        if pool is None:
            pool = _PgPool(dsn, max_size=max_size)
            _pools[dsn] = pool
    return pool.connection(timeout_s=timeout_s)


def close_pg_pools() -> None:
    with _pools_lock:
        for pool in _pools.values():
            while True:
                try:
                    c = pool._idle.get_nowait()
                except queue.Empty:
                    break
                with contextlib.suppress(Exception):
                    c.close()
        _pools.clear()


class PostgresRepository:
    """Direct PostgreSQL + pgvector document/version/chunk repository."""

    UPDATABLE = {"state", "reason", "retryable", "message", "parser", "parser_version", "processed_at", "material", "notice"}

    def __init__(self, dsn: str, *, run_id: str = "live", counter: OpCounter | None = None,
                 timeout_s: float = 15.0, deadline_s: int = 120, storage_bucket: str | None = "local-disk",
                 storage_path: str | None = None, connect=None):
        self.dsn = dsn
        self.run_id = run_id
        self.counter = counter or OpCounter()
        self.timeout_s = timeout_s
        self.deadline_s = deadline_s
        self.storage_bucket = storage_bucket
        self.storage_path = storage_path
        self._connect_fn = connect
        self.store_requests = 0

    def _connect(self):
        if self._connect_fn is not None:
            return self._connect_fn()
        return pg_connection(self.dsn, timeout_s=self.timeout_s)

    # --- queries ---
    def get(self, doc_id: str) -> dict | None:
        self.counter.add("db_read")
        with self._connect() as conn:
            row = conn.execute(f"select {DOC_COLUMNS} from public.poc_documents where doc_id = %s", (doc_id,)).fetchone()
        return _normalize_doc(row)

    def find_sha(self, sha256: str) -> dict | None:
        self.counter.add("db_read")
        with self._connect() as conn:
            row = conn.execute(f"select {DOC_COLUMNS} from public.poc_documents where sha256 = %s", (sha256,)).fetchone()
        return _normalize_doc(row)

    def versions(self, document_key: str) -> list[dict]:
        self.counter.add("db_read")
        with self._connect() as conn:
            rows = conn.execute(
                f"select {DOC_COLUMNS} from public.poc_documents where document_key = %s order by version asc",
                (document_key,),
            ).fetchall()
        return [_normalize_doc(r) for r in rows]

    def active(self, document_key: str) -> dict | None:
        return next((d for d in self.versions(document_key) if d["state"] == "ACTIVE"), None)

    def consistency(self) -> dict:
        self.counter.add("db_read")
        with self._connect() as conn:
            row = conn.execute("select public.poc_consistency() as res").fetchone()
        res = row["res"] if row else {}
        return {**res, "ok": not res.get("problems")}

    # --- commands ---
    def register(self, *, sha256: str, document_key: str, filename: str, size: int, origin: str) -> tuple[dict, str]:
        self.counter.add("db_rpc")
        pg_origin = "online" if origin.startswith("online") else "local"
        with self._connect() as conn:
            row = conn.execute(
                "select public.poc_register_document(%s, %s, %s, %s, %s, %s, %s, %s, %s) as res",
                (document_key, sha256, filename, int(size), pg_origin, self.run_id, int(self.deadline_s),
                 self.storage_bucket, self.storage_path),
            ).fetchone()
            conn.commit()
        res = row["res"]
        reg, doc = res["registration"], _normalize_doc(res.get("document"))
        if reg == "LEGACY_PROTECTED":
            raise LegacyProtected(sha256)
        if reg == "DUPLICATE":
            raise DuplicateContent(doc)
        return doc, reg

    def update(self, doc_id: str, **fields) -> dict:
        """Only a PROCESSING record is updated (an ACTIVE/SUPERSEDED version is never rewritten). Success (ACTIVE) is
        set only by poc_activate_document; a terminal failure state clears the deadline."""
        body = {k: v for k, v in fields.items() if k in self.UPDATABLE}
        if body.get("state") in ("DONE", "READY", "DRY_RUN_OK", "ACTIVE"):
            body.pop("state")
        if body.get("state", "PROCESSING") != "PROCESSING":
            body["deadline_at"] = None
        body["updated_at"] = datetime.now(timezone.utc)
        cols = ", ".join(f"{k} = %s" for k in body)
        vals = list(body.values()) + [doc_id]
        self.counter.add("db_write")
        with self._connect() as conn:
            row = conn.execute(
                f"update public.poc_documents set {cols} where doc_id = %s and state = 'PROCESSING' "
                f"returning {DOC_COLUMNS}",
                vals,
            ).fetchone()
            conn.commit()
        return _normalize_doc(row) if row else (self.get(doc_id) or {})

    def upsert_chunks(self, doc_id: str, rows: list[dict]) -> None:
        self.store_requests += 1
        self.counter.add("db_write")
        payload = [{"id": r["id"], "source": r["source"], "page": int(r["page"]), "content": r["content"],
                    "embedding": r["embedding"]} for r in rows]
        with self._connect() as conn:
            conn.execute("select public.poc_store_chunks(%s, %s::jsonb)",
                         (doc_id, json.dumps(payload, ensure_ascii=False)))
            conn.commit()

    def upsert_legacy_chunks(self, rows: list[dict]) -> None:
        """Initial load upsert into public.poc_chunks (scripts/ingest.py)."""
        self.store_requests += 1
        self.counter.add("db_write")
        with self._connect() as conn:
            for r in rows:
                conn.execute(
                    "insert into public.poc_chunks (id, source, page, content, embedding) "
                    "values (%s, %s, %s, %s, %s::extensions.vector(1536)) "
                    "on conflict (id) do update set source = excluded.source, page = excluded.page, "
                    "content = excluded.content, embedding = excluded.embedding",
                    (r["id"], r["source"], int(r["page"]), r["content"], json.dumps(r["embedding"])),
                )
            conn.commit()

    def activate(self, doc_id: str, *, expected_chunks: int | None = None, parser: str | None = None,
                 parser_version: str | None = None) -> list[str]:
        if expected_chunks is None:
            raise AdapterError("activation needs the expected chunk count")
        self.counter.add("db_write")
        with self._connect() as conn:
            row = conn.execute(
                "select public.poc_activate_document(%s, %s, %s, %s) as res",
                (doc_id, int(expected_chunks), parser, parser_version),
            ).fetchone()
            conn.commit()
        res = row["res"] if row else {}
        return list(res.get("superseded") or [])

    # --- /api/query retrieval RPCs ---
    def match_chunks(self, vector: list[float], match_count: int = 4) -> list[dict]:
        self.counter.add("db_read")
        vec_lit = json.dumps(vector)
        with self._connect() as conn:
            rows = conn.execute(
                "select id, source, page, content, similarity from public.poc_match_chunks(%s::extensions.vector(1536), %s)",
                (vec_lit, int(match_count)),
            ).fetchall()
        return [dict(r) for r in rows]

    def match_active_chunks(self, vector: list[float], match_count: int = 4, include_legacy: bool = True) -> list[dict]:
        self.counter.add("db_read")
        vec_lit = json.dumps(vector)
        with self._connect() as conn:
            rows = conn.execute(
                "select id, source, page, content, similarity, document_id, document_key, version "
                "from public.poc_match_active_chunks(%s::extensions.vector(1536), %s, %s)",
                (vec_lit, int(match_count), bool(include_legacy)),
            ).fetchall()
        return [dict(r) for r in rows]

    def match_active_chunks_multi(self, vectors: list[list[float]], match_count: int = 8,
                                  include_legacy: bool = True) -> list[dict]:
        self.counter.add("db_read")
        with self._connect() as conn:
            rows = conn.execute(
                "select query_index, rank, id, source, page, content, similarity, document_id, "
                "document_key, version, material, notice "
                "from public.poc_match_active_chunks_multi(%s::jsonb, %s, %s)",
                (json.dumps(vectors), int(match_count), bool(include_legacy)),
            ).fetchall()
        return [dict(r) for r in rows]


def finite_vector(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, (int, float)) and math.isfinite(x) for x in v)


def seed_dev_corpus(dsn: str | None = None, *, embedder: Any = None, run_id: str = "dev-seed") -> dict:
    """Idempotently seed agentic/fixtures/dev_corpus.json into PostgreSQL (pgvector + pg_trgm)."""
    from agentic.retrieval import LocalHashEmbeddings
    from scripts.pdf_engine import EMBEDDING_DIM

    corpus_path = Path(__file__).resolve().parent.parent / "agentic" / "fixtures" / "dev_corpus.json"
    chunks = json.loads(corpus_path.read_text(encoding="utf-8")).get("chunks", [])
    by_doc: dict[str, list[dict]] = {}
    for ch in chunks:
        by_doc.setdefault(ch["document_key"], []).append(ch)

    dsn_val = dsn or os.getenv("DATABASE_URL")
    if not dsn_val:
        from dotenv import dotenv_values
        dsn_val = dotenv_values(Path(__file__).resolve().parent.parent / ".env.local").get("DATABASE_URL")
    if not dsn_val:
        raise KeyError("DATABASE_URL")
    repo = PostgresRepository(dsn_val, run_id=run_id, storage_bucket="bundled-fixture")
    emb = embedder or LocalHashEmbeddings(EMBEDDING_DIM)
    seeded, skipped = 0, 0
    for doc_key, doc_chunks in by_doc.items():
        sha = doc_chunks[0]["id"].split(":", 1)[0]
        if repo.find_sha(sha) is not None:
            skipped += 1
            continue
        source = doc_chunks[0]["source"]
        size = sum(len(c["content"].encode("utf-8")) for c in doc_chunks)
        doc, _ = repo.register(sha256=sha, document_key=doc_key, filename=source, size=max(size, 1), origin="local")
        doc_id = doc["doc_id"]
        material = doc_chunks[0].get("material")
        notice = doc_chunks[0].get("notice")
        if material or notice:
            repo.update(doc_id, material=material, notice=notice)
        vectors = emb.embed_documents([strip_notice(c["content"], c.get("notice")) for c in doc_chunks])
        rows = [{
            "id": c["id"], "source": c["source"], "page": c["page"], "content": c["content"], "embedding": vec
        } for c, vec in zip(doc_chunks, vectors, strict=True)]
        repo.upsert_chunks(doc_id, rows)
        repo.activate(doc_id, expected_chunks=len(rows), parser="fixture", parser_version="1")
        seeded += 1
    return {"seeded": seeded, "skipped": skipped, "consistency": repo.consistency()}
