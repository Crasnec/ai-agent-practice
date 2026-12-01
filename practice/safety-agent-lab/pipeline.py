"""Ingest synthetic (or separately approved) lab PDFs and manage validated version pointers."""
import argparse
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import pymupdf
from psycopg.types.json import Jsonb

from common import (
    CATEGORIES, FIXTURE_SUBJECT, Conflict, Missing, data_root, db, embed,
    data_source, is_live_provider, processing_version, profile, record_usage,
    require_data_permission, require_mode,
)

MAX_BYTES = 10 * 1024 * 1024
MAX_PAGES = 80
MAX_CHUNKS = 1000
BATCH_SIZE = 32
TIME_LIMIT = 30


def read_source(path, root):
    path = Path(path).resolve(strict=True)
    if not path.is_relative_to(root) or path.suffix.lower() != ".pdf" or not path.is_file():
        raise ValueError("Use a synthetic PDF under the configured data directory.")
    with path.open("rb") as source:
        raw = source.read(MAX_BYTES + 1)
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("PDF is empty or exceeds the byte limit.")
    return raw


def check_deadline(deadline):
    if time.monotonic() >= deadline:
        raise TimeoutError("Offline processing exceeded its time limit.")


def parse_pdf(raw, deadline=None, *, synthetic=True):
    if deadline is None:
        deadline = time.monotonic() + TIME_LIMIT
    try:
        with pymupdf.open(stream=raw, filetype="pdf") as document:
            if not 1 <= len(document) <= MAX_PAGES:
                raise ValueError("PDF page limit exceeded.")
            if document.needs_pass:
                raise ValueError("Encrypted PDFs are not accepted.")
            if synthetic and document.metadata.get("subject") != FIXTURE_SUBJECT:
                raise ValueError("Only generated synthetic PDFs are accepted in OFFLINE mode.")
            pages = []
            for page in document:
                check_deadline(deadline)
                pages.append({"page": page.number + 1, "raw_text": page.get_text()})
        return pages
    except (pymupdf.FileDataError, pymupdf.EmptyFileError) as exc:
        raise ValueError("PDF could not be parsed.") from exc


def chunk_pages(pages, size, overlap, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + TIME_LIMIT
    rows = []
    for page in pages:
        text = re.sub(r"\s+", " ", page["raw_text"]).strip()
        for index, start in enumerate(range(0, len(text), size - overlap)):
            check_deadline(deadline)
            chunk = text[start:start + size]
            if re.search(r"[^\W_]", chunk):
                if len(rows) >= MAX_CHUNKS:
                    raise ValueError("Document exceeds the chunk limit.")
                rows.append((page["page"], index, chunk))
            if start + size >= len(text):
                break
    if not rows:
        raise ValueError("No searchable text; review the synthetic fixture.")
    return rows


def write_archive(path, raw, digest):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise Conflict("Archive checksum differs from the expected content.")
        return
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if hashlib.sha256(temp.read_bytes()).hexdigest() != digest:
            raise OSError("Archive temporary checksum mismatch.")
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def log(doc, action, status, detail):
    with db() as c:
        c.execute(
            "INSERT INTO pipeline_runs(document_id,action,status,detail) VALUES(%s,%s,%s,%s)",
            (doc, action, status, Jsonb(detail)),
        )


def lock_document(connection, doc):
    connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (doc,))


def ingest(doc, category, title, url, path, expected_sha, activate=True):
    require_mode()
    synthetic = data_source() == "synthetic"
    deadline = time.monotonic() + TIME_LIMIT
    trace_id = uuid4().hex
    calls = 0
    try:
        if category not in CATEGORIES or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", doc):
            raise ValueError("Invalid document ID or category.")
        if not title.strip():
            raise ValueError("A document title is required.")
        if synthetic and not url.startswith(("fixture://", "https://example.invalid/")):
            raise ValueError("Use a title and synthetic document source identifier.")
        if not synthetic and not url.startswith("https://"):
            raise ValueError("Approved real documents need their official https source URL.")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha):
            raise ValueError("A SHA-256 value is required.")
        root = data_root()
        raw = read_source(path, root)
        digest = hashlib.sha256(raw).hexdigest()
        if digest != expected_sha.lower():
            raise ValueError("SHA mismatch.")
        # Separate approvals: storing/parsing a real document, and sending its text out.
        require_data_permission(doc, digest, "local_processing")
        if is_live_provider():
            require_data_permission(doc, digest, "external_embedding")
        processing = processing_version()
        size, overlap, _model = profile()
        with db() as connection:
            lock_document(connection, doc)
            check_deadline(deadline)
            existing = connection.execute(
                "SELECT * FROM documents WHERE id=%s", (doc,),
            ).fetchone()
            if existing and (existing["category"], existing["title"], existing["source_url"]) != (category, title, url):
                raise Conflict("Document metadata differs; use the original values.")
            found = connection.execute(
                "SELECT id FROM versions WHERE document_id=%s AND sha256=%s AND processing_version=%s",
                (doc, digest, processing),
            ).fetchone()
            if found:
                detail = {"status": "SKIPPED", "version": found["id"], "trace_id": trace_id, "embedding_calls": 0}
            else:
                pages = parse_pdf(raw, deadline, synthetic=synthetic)
                chunks = chunk_pages(pages, size, overlap, deadline)
                dest = root / "raw" / (digest + ".pdf")
                if not existing:
                    connection.execute(
                        "INSERT INTO documents(id,category,title,source_url) VALUES(%s,%s,%s,%s)",
                        (doc, category, title, url),
                    )
                version = connection.execute(
                    "INSERT INTO versions(document_id,sha256,processing_version,file_path) VALUES(%s,%s,%s,%s) RETURNING id",
                    (doc, digest, processing, str(dest)),
                ).fetchone()["id"]
                with connection.cursor() as cursor:
                    cursor.executemany(
                        "INSERT INTO pages(version_id,page,raw_text) VALUES(%s,%s,%s)",
                        [(version, row["page"], row["raw_text"]) for row in pages],
                    )
                    for start in range(0, len(chunks), BATCH_SIZE):
                        check_deadline(deadline)
                        batch = chunks[start:start + BATCH_SIZE]
                        vectors = embed([row[2] for row in batch], trace_id=trace_id)
                        calls += 1
                        if len(vectors) != len(batch):
                            raise RuntimeError("Embedding result count mismatch.")
                        cursor.executemany(
                            "INSERT INTO chunks(version_id,page,chunk_index,content,embedding) VALUES(%s,%s,%s,%s,%s::vector)",
                            [(version, *row, str(vector)) for row, vector in zip(batch, vectors, strict=True)],
                        )
                if activate and not existing:
                    connection.execute("UPDATE documents SET active_version=%s WHERE id=%s", (version, doc))
                check_deadline(deadline)
                write_archive(dest, raw, digest)
                detail = {
                    "status": "SUCCESS", "version": version, "trace_id": trace_id, "embedding_calls": calls,
                    "pages": len(pages), "chunks": len(chunks),
                    "low_text_pages": [row["page"] for row in pages if len(row["raw_text"].strip()) < 20],
                }
            connection.execute(
                "INSERT INTO pipeline_runs(document_id,action,status,detail) VALUES(%s,%s,%s,%s)",
                (doc, "ingest", detail["status"], Jsonb(detail)),
            )
        return detail
    except Exception as exc:
        # A logging outage must not mask the reason the document transaction rolled back.
        try:
            record_usage("failed_calls", trace_id)
            log(doc, "ingest", "FAILED", {"error": type(exc).__name__, "embedding_calls": calls, "trace_id": trace_id})
        except Exception:
            pass
        raise


def activate_version(doc, version):
    with db() as connection:
        lock_document(connection, doc)
        current = connection.execute("SELECT active_version FROM documents WHERE id=%s", (doc,)).fetchone()
        if current is None:
            raise Missing("Document not found.")
        candidate = connection.execute("SELECT document_id,processing_version FROM versions WHERE id=%s", (version,)).fetchone()
        if candidate is None:
            raise Missing("Version not found.")
        if candidate["document_id"] != doc or candidate["processing_version"] != processing_version():
            raise Conflict("Version belongs to another document or processing profile.")
        if current["active_version"] == version:
            return "NO_CHANGE"
        connection.execute("UPDATE documents SET active_version=%s WHERE id=%s", (version, doc))
        connection.execute(
            "INSERT INTO pipeline_runs(document_id,action,status,detail) VALUES(%s,'activate','SUCCESS',%s)",
            (doc, Jsonb({"version": version})),
        )
        return "ACTIVE"


def deactivate(doc):
    with db() as connection:
        lock_document(connection, doc)
        current = connection.execute("SELECT active_version FROM documents WHERE id=%s", (doc,)).fetchone()
        if current is None:
            raise Missing("Document not found.")
        if current["active_version"] is None:
            return "NO_CHANGE"
        connection.execute("UPDATE documents SET active_version=NULL WHERE id=%s", (doc,))
        connection.execute(
            "INSERT INTO pipeline_runs(document_id,action,status,detail) VALUES(%s,'deactivate','SUCCESS',%s)",
            (doc, Jsonb({"previous_version": current["active_version"]})),
        )
        return "INACTIVE"


def list_orphans():
    """Report unreferenced archives without changing files."""
    with db() as connection:
        referenced = {Path(row["file_path"]).resolve() for row in connection.execute("SELECT file_path FROM versions")}
    return sorted(str(path) for path in (data_root() / "raw").glob("*.pdf") if path.resolve() not in referenced)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("ingest")
    for arg in ("doc", "category", "title", "url", "path", "sha"):
        add.add_argument("--" + arg, required=True)
    add.add_argument("--stage-only", action="store_true")
    activate = sub.add_parser("activate")
    activate.add_argument("--doc", required=True)
    activate.add_argument("--version", required=True, type=int)
    disable = sub.add_parser("deactivate")
    disable.add_argument("--doc", required=True)
    sub.add_parser("orphans")
    args = parser.parse_args()
    if args.cmd == "ingest":
        result = ingest(args.doc, args.category, args.title, args.url, args.path, args.sha, not args.stage_only)
    elif args.cmd == "activate":
        result = {"status": activate_version(args.doc, args.version)}
    elif args.cmd == "deactivate":
        result = {"status": deactivate(args.doc)}
    else:
        result = {"orphan_archives": list_orphans()}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
