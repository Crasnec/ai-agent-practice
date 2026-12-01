"""Local-only HTTP API for the safety-agent classroom lab."""
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints
import psycopg

from agent import run
from common import BudgetExceeded, Conflict, Missing, ModeBlocked, db, require_mode, usage
from pipeline import activate_version, deactivate, ingest

app = FastAPI(
    title="Safety Agent Lab",
    description=("Local classroom lab. OFFLINE output is deterministic. REAL_DATA/LIVE run only after "
                 "separate data and model approvals. No output can be used as safety guidance."),
)
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,80}$")]
TraceId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
Category = Literal["fall", "equipment", "management", "accidents"]


class Question(BaseModel):
    question: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=3000)]
    profile: Literal["baseline", "improved"] = "improved"

    model_config = {"json_schema_extra": {"examples": [
        {"question": "What are the fall and management lab codes?", "profile": "improved"}
    ]}}


class Document(BaseModel):
    doc: Identifier
    category: Category
    title: str = Field(min_length=1, max_length=200)
    url: str = Field(min_length=1, max_length=1000)
    path: str = Field(min_length=1, max_length=1000)
    sha: Annotated[str, StringConstraints(pattern=r"^[A-Fa-f0-9]{64}$")]


class Activation(BaseModel):
    doc: Identifier
    version: int = Field(strict=True, gt=0)


class Feedback(BaseModel):
    trace_id: TraceId
    helpful: bool = Field(strict=True)
    note: str = Field(default="", max_length=1000)


ERRORS = {
    403: {"description": "Mode blocked pending data and model approval"},
    404: {"description": "Requested document, version, or trace was not found"},
    409: {"description": "Resource or version state conflicts with this operation"},
    422: {"description": "Invalid input"},
    429: {"description": "Team request budget exhausted"},
    503: {"description": "Local database or service is unavailable"},
}


def domain_error(code, detail):
    async def handler(_request: Request, _error: Exception):
        return JSONResponse(status_code=code, content={"detail": detail})
    return handler


for error_type, code, detail in (
    (Missing, 404, "Resource not found."),
    (Conflict, 409, "Resource state conflicts with this operation."),
    (ValueError, 422, "Invalid input."),
    (ModeBlocked, 403, "External data and model modes are blocked pending approval."),
    (BudgetExceeded, 429, "Team request budget exhausted."),
    (psycopg.Error, 503, "Local database is unavailable."),
):
    app.add_exception_handler(error_type, domain_error(code, detail))


@app.exception_handler(Exception)
async def unexpected_error(_request: Request, _error: Exception):
    return JSONResponse(status_code=500, content={"detail": "Internal lab error."})


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready", responses={403: ERRORS[403], 503: ERRORS[503]})
def ready():
    mode = require_mode()
    try:
        with db() as connection:
            connection.execute("SELECT 1 FROM documents LIMIT 1")
    except Exception:
        raise HTTPException(503, "Local database is unavailable.") from None
    return {"status": "db_ready", "mode": mode}


@app.post("/agent/run", responses={code: ERRORS[code] for code in (403, 422, 429, 503)})
async def agent(q: Question):
    result = await run(q.question, q.profile)
    if result["status"] == "failed":
        return JSONResponse(
            status_code=503,
            content={"status": "failed", "detail": "Agent run failed.",
                     "error": result.get("error", "search_failed"),
                     "trace_id": result["trace_id"], "mode": result["mode"]},
        )
    return result


@app.get("/documents")
def documents():
    with db() as connection:
        return connection.execute(
            "SELECT id,category,title,source_url,active_version FROM documents ORDER BY id"
        ).fetchall()


@app.get("/documents/{doc}/versions")
def versions(doc: Identifier):
    with db() as connection:
        if not connection.execute("SELECT 1 FROM documents WHERE id=%s", (doc,)).fetchone():
            raise Missing()
        return connection.execute(
            "SELECT id,sha256,processing_version,created_at FROM versions WHERE document_id=%s ORDER BY id",
            (doc,),
        ).fetchall()


@app.get("/pipeline/runs")
def pipeline_runs():
    with db() as connection:
        return connection.execute(
            "SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT 50"
        ).fetchall()


@app.post("/documents/ingest", responses={code: ERRORS[code] for code in (403, 409, 422, 429)})
def add(d: Document):
    return ingest(d.doc, d.category, d.title, d.url, d.path, d.sha, activate=False)


@app.post("/documents/activate", responses={code: ERRORS[code] for code in (404, 409, 422)})
def activate(d: Activation):
    return {"status": activate_version(d.doc, d.version)}


@app.delete("/documents/{doc}", responses={404: ERRORS[404]})
def remove(doc: Identifier):
    return {"status": deactivate(doc)}


@app.get("/traces")
def traces():
    with db() as connection:
        return connection.execute(
            "SELECT trace_id,question,result FROM agent_runs ORDER BY created_at DESC LIMIT 50"
        ).fetchall()


@app.get("/evaluations")
def evaluations():
    with db() as connection:
        return connection.execute(
            "SELECT * FROM evaluation_runs ORDER BY id DESC LIMIT 50"
        ).fetchall()


@app.get("/usage")
def usage_totals():
    mode = require_mode()
    with db() as connection:
        budget = connection.execute("SELECT kind,max_amount,used_amount FROM live_budget ORDER BY kind").fetchall()
    billing = "not billed" if mode == "OFFLINE" else "provider usage recorded; confirm cost on the provider usage dashboard"
    return {"mode": mode, "billing": billing, "usage": usage(), "live_budget": budget}


@app.post("/feedback", responses={404: ERRORS[404]})
def feedback(f: Feedback):
    with db() as connection:
        result = connection.execute(
            """INSERT INTO feedback(trace_id,helpful,note)
               SELECT trace_id,%s,%s FROM agent_runs WHERE trace_id=%s
               RETURNING id""",
            (f.helpful, f.note, f.trace_id),
        ).fetchone()
        if result is None:
            raise Missing()
    return {"status": "saved"}
