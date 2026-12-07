"""Online small-PDF registration (Mock and Live PostgreSQL + pgvector).

ONLINE_INGEST_MODE (default off):
  mock  POST /api/documents with the PDF as raw body (application/pdf); Mock storage / embedding / repository held
        in this process (nothing leaves the machine; a new process starts empty).
  live  POST /api/documents with the PDF as raw body (application/pdf); stores the PDF on local disk, embeds with
        OpenAI embeddings (under ONLINE_MAX_EMBEDDING_REQUESTS and processing deadline), and writes versioned
        documents + pgvector chunks to PostgreSQL (`DATABASE_URL`). State persists across restarts.

GET  /api/documents/{id}     processing status (same token); `interrupted` = PROCESSING past its deadline
GET  /api/documents/policy   the online limits in force (no token; no secrets)

Limits come from ProcessingLimits.from_env (ONLINE_MAX_PDF_BYTES, ONLINE_MAX_PAGES, ONLINE_TIME_BUDGET_S: project
policy 10 MB / 30 pages / 60 s). ONLINE_MAX_EMBEDDING_REQUESTS (default 20) caps embedding requests per process
instance (fail closed when invalid).

Request-level answers: 401 no token, 403 wrong token or disabled, 400 missing/invalid name or key, 413 over the
size limit (body: status LOCAL_REQUIRED), 415 not a PDF, 409 same bytes already registered (body: the existing
record), 503 mode not implemented or storage/DB failure. A processed request answers 201 with the record status:
DONE | QUALITY_BLOCKED | LOCAL_REQUIRED | INVALID | FAILED, the gate results and the reason (no document text).
The processing runs on the same engine as the local CLI and batch (scripts/pdf_engine.py).
"""
from __future__ import annotations

import os
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import unquote

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

_KIT = Path(__file__).resolve().parent.parent
if str(_KIT) not in sys.path:
    sys.path.insert(0, str(_KIT))

from scripts.adapters import DuplicateContent, MockEmbedder, MockRepository, MockStorage  # noqa: E402
from scripts.doc_service import check_material, process_document  # noqa: E402
from scripts.pdf_engine import (EMBEDDING_DIM, InvalidPdf, ProcessingLimits, check_pdf_bytes,  # noqa: E402
                                classify_error, document_key_from_filename, normalize_document_key, sha256_hex)

router = APIRouter()
_state_lock = threading.Lock()
_state: dict = {}
_live_lock = threading.Lock()
_live: dict = {}

MODES = ("mock", "live")


def mode() -> str:
    return (os.getenv("ONLINE_INGEST_MODE") or "off").strip().lower()


def _int_env(name: str, default: int) -> int:
    try:
        v = int(os.getenv(name, "").strip() or default)
    except ValueError:
        return 0  # fail closed
    return max(v, 0)


def state() -> dict:
    """Process-local Mock adapters (a new process starts empty)."""
    with _state_lock:
        if not _state:
            root = Path(tempfile.mkdtemp(prefix="poc-online-mock-"))
            _state.update(storage=MockStorage(root / "storage"), repo=MockRepository(), embedder=MockEmbedder(EMBEDDING_DIM),
                          root=root)
        return _state


def reset_state() -> None:
    with _state_lock:
        _state.clear()


def live_runtime() -> dict:
    """Per-instance counters and budget for live mode; all durable state lives in PostgreSQL + local disk."""
    from scripts.pg_adapters import LocalFileStorage, OpCounter, RequestBudget, local_storage_dir
    with _live_lock:
        if not _live:
            missing = [k for k in ("DATABASE_URL", "OPENAI_API_KEY") if not os.getenv(k)]
            if missing:
                raise HTTPException(503, "Online registration is not configured on this deployment")
            _live.update(
                counter=OpCounter(),
                budget=RequestBudget({"embedding": _int_env("ONLINE_MAX_EMBEDDING_REQUESTS", 20)}),
                run_id=os.getenv("ONLINE_RUN_ID", "online").strip() or "online",
                storage=LocalFileStorage(local_storage_dir()),
            )
        return _live


def reset_live() -> None:
    with _live_lock:
        _live.clear()


def _repo(**kw):
    from scripts.pg_adapters import PostgresRepository
    rt = live_runtime()
    return PostgresRepository(os.environ["DATABASE_URL"], run_id=rt["run_id"], counter=rt["counter"], **kw)


def _storage():
    return live_runtime()["storage"]


def _authorize(authorization: str) -> None:
    if mode() == "off":
        raise HTTPException(403, "Online registration disabled (ONLINE_INGEST_MODE=off)")
    if mode() not in MODES:
        raise HTTPException(503, "Unknown ONLINE_INGEST_MODE (use off, mock or live)")
    token = os.getenv("POC_TOKEN", "")
    if not authorization:
        raise HTTPException(401, "Authorization required", headers={"WWW-Authenticate": "Bearer"})
    if not token or not secrets.compare_digest(authorization, "Bearer " + token):
        raise HTTPException(403, "Unauthorized")


def _unavailable(exc: Exception, what: str):
    k = classify_error(exc)
    return HTTPException(503, f"{what} unavailable ({k['kind']})")


def _classification(material, notice):
    """Optional material classification for online registration. Unclassified (None) stays unclassified."""
    if material is not None and not isinstance(material, str) or notice is not None and not isinstance(notice, str):
        raise HTTPException(400, "material/notice must be strings")
    material = (material or "").strip().lower() or None
    notice = (notice or "").strip() or None
    try:
        check_material(material, notice)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return material, notice


def _public(record: dict) -> dict:
    return {k: record.get(k) for k in ("doc_id", "document_key", "version", "sha256", "filename", "size", "state",
                                       "outcome", "reason", "retryable", "chunks", "message", "created_utc",
                                       "updated_utc")}


@router.get("/api/documents/policy")
def policy():
    lim = ProcessingLimits.from_env()
    return {"mode": mode(), "upload": "request-body",
            "max_bytes": lim.max_bytes, "max_pages": lim.max_pages, "time_budget_s": lim.time_budget_s,
            "pdfs_per_request": 1, "ocr": "LOCAL_REQUIRED",
            "note": "project policy values, configurable per deployment"}


@router.post("/api/documents", status_code=201)
async def register(request: Request, authorization: str = Header(default=""), x_filename: str = Header(default=""),
                   x_document_key: str = Header(default=""), x_material: str = Header(default=""),
                   x_notice: str = Header(default="")):
    _authorize(authorization)
    material, notice = _classification(x_material or None, unquote(x_notice) if x_notice else None)
    lim = ProcessingLimits.from_env()
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype != "application/pdf":
        raise HTTPException(415, "Content-Type must be application/pdf (one PDF per request)")
    name = Path(unquote(x_filename).replace("\\", "/")).name.strip()
    if not name or len(name) > 200:
        raise HTTPException(400, "X-Filename header (URL-encoded file name, max 200 characters) is required")
    try:
        doc_key = normalize_document_key(unquote(x_document_key)) if x_document_key else document_key_from_filename(name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    too_large = {"status": "LOCAL_REQUIRED", "reason": "FILE_TOO_LARGE", "max_bytes": lim.max_bytes,
                 "message": "over the online size limit: process this PDF locally (scripts/batch_ingest.py)"}
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > lim.max_bytes:
        return JSONResponse(too_large, status_code=413)
    body = bytearray()
    async for part in request.stream():
        body += part
        if len(body) > lim.max_bytes:
            return JSONResponse(too_large, status_code=413)
    data = bytes(body)
    try:
        check_pdf_bytes(data, lim.max_bytes)
    except InvalidPdf as exc:
        raise HTTPException(415 if "header" in str(exc) else 400, f"invalid PDF: {exc}") from None
    sha = sha256_hex(data)
    if mode() == "live":
        return await _register_live(data, sha, doc_key, name, lim, material, notice)
    st = state()
    existing = st["repo"].find_sha(sha)
    if existing and not (existing["state"] == "FAILED" and existing.get("retryable")):
        return JSONResponse({"status": "DUPLICATE", "reason": "SAME_SHA_ALREADY_REGISTERED",
                             "existing": _public(existing)}, status_code=409)
    try:
        key = st["storage"].put(data, sha)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, f"storage unavailable ({type(exc).__name__}); nothing registered") from None
    try:
        res = await run_in_threadpool(process_document, st["storage"].path(key), sha256=sha, repo=st["repo"],
                                      embedder=st["embedder"], document_key=doc_key, filename=name,
                                      origin="online-mock", dim=EMBEDDING_DIM, limits=lim, material=material, notice=notice)
    except DuplicateContent as dup:
        return JSONResponse({"status": "DUPLICATE", "reason": "SAME_SHA_ALREADY_REGISTERED",
                             "existing": _public(dup.existing)}, status_code=409)
    return {"mode": "MOCK", "adapters": {"storage": "MOCK", "embedding": "MOCK", "repository": "MOCK"},
            "document_id": res["document_id"], "document_key": res["document_key"], "version": res["version"],
            "registration": res["registration"], "sha256": sha, "status": res["status"], "reason": res["reason"],
            "retryable": res["retryable"], "chunks": res["chunks"], "superseded": res["superseded"],
            "embedding_requests": res["embedding_calls"], "store_writes": res["store_writes"],
            "material": material or "unclassified", "notice": notice,
            "gate": {k: res["prepared"][k] for k in ("status", "chunk_status", "parser", "parser_version",
                                                     "selection_reason", "page_count", "pages", "attempts",
                                                     "layout_notes", "seconds")},
            "message": res["message"]}


async def _register_live(data: bytes, sha: str, doc_key: str, name: str, lim: ProcessingLimits,
                         material: str | None, notice: str | None):
    from scripts.pg_adapters import OpenAIEmbedder
    t0 = time.monotonic()
    rt = live_runtime()
    storage = _storage()
    try:
        key = await run_in_threadpool(storage.put, data, sha)
    except Exception as exc:  # noqa: BLE001
        raise _unavailable(exc, "Storage") from None
    repo = _repo(deadline_s=int(lim.time_budget_s) + 30, storage_bucket="local-disk", storage_path=key)
    deadline = t0 + lim.time_budget_s
    embedder = OpenAIEmbedder(os.environ["OPENAI_API_KEY"], counter=rt["counter"], budget=rt["budget"],
                              timeout_s=20.0, deadline=deadline)
    try:
        res = await run_in_threadpool(process_document, storage.path(key), sha256=sha, repo=repo, embedder=embedder,
                                      document_key=doc_key, filename=name, origin="online", dim=EMBEDDING_DIM,
                                      limits=lim, deadline=deadline, material=material, notice=notice)
    except DuplicateContent as dup:
        ex = dup.existing or {}
        reason = ex.get("reason") if ex.get("state") == "LEGACY" else "SAME_SHA_ALREADY_REGISTERED"
        return JSONResponse({"status": "DUPLICATE", "reason": reason,
                             "existing": {k: ex.get(k) for k in ("doc_id", "document_key", "version", "state")}},
                            status_code=409)
    except Exception as exc:  # noqa: BLE001
        raise _unavailable(exc, "Processing") from None
    return {"mode": "LIVE", "adapters": {"storage": "LOCAL_DISK", "embedding": "OPENAI", "repository": "POSTGRES"},
            "document_id": res["document_id"], "document_key": res["document_key"], "version": res["version"],
            "registration": res["registration"], "sha256": sha, "status": res["status"], "reason": res["reason"],
            "retryable": res["retryable"], "chunks": res["chunks"], "superseded": res["superseded"],
            "embedding_requests": res["embedding_calls"], "store_writes": res["store_writes"], "error": res["error"],
            "material": material or "unclassified", "notice": notice,
            "seconds": round(time.monotonic() - t0, 2),
            "gate": {k: res["prepared"][k] for k in ("status", "chunk_status", "parser", "parser_version",
                                                     "selection_reason", "page_count", "pages", "attempts",
                                                     "layout_notes", "seconds")},
            "message": res["message"]}


@router.get("/api/documents/{doc_id}")
def status(doc_id: str, authorization: str = Header(default="")):
    _authorize(authorization)
    if mode() == "live":
        return _live_status(doc_id)
    rec = state()["repo"].get(doc_id)
    if rec is None:
        raise HTTPException(404, "unknown document id")
    versions = state()["repo"].versions(rec["document_key"])
    return {**_public(rec), "versions": [{"doc_id": v["doc_id"], "version": v["version"], "state": v["state"]}
                                         for v in versions]}


def _live_status(doc_id: str):
    try:
        repo = _repo()
        rec = repo.get(doc_id)
        if rec is None:
            raise HTTPException(404, "unknown document id")
        versions = repo.versions(rec["document_key"])
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _unavailable(exc, "DB") from None
    pub = {k: rec.get(k) for k in ("doc_id", "document_key", "version", "sha256", "filename", "size", "state", "reason",
                                   "retryable", "chunks", "message", "parser", "parser_version", "origin", "created_at",
                                   "updated_at", "processed_at", "interrupted")}
    return {**pub, "versions": [{"doc_id": v["doc_id"], "version": v["version"], "state": v["state"]} for v in versions]}
