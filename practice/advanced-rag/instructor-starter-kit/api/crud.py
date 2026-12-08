import contextlib
import os
import secrets
from pathlib import Path
from urllib.parse import unquote, urlparse

from dotenv import load_dotenv
from fastapi import APIRouter, Header, HTTPException
from psycopg import sql
from pydantic import BaseModel, Field


# 환경변수 로딩 (테스트 실행 시 monkeypatch 격리를 위해 자동 로딩 생략)
_KIT_DIR = Path(__file__).resolve().parents[1]
if not os.getenv("PYTEST_CURRENT_TEST"):
    load_dotenv(_KIT_DIR / ".env.local", override=False)
    load_dotenv(_KIT_DIR / ".env", override=False)


# CRUD Router 설정
router = APIRouter(
    prefix="/api/crud",
    tags=["CRUD"],
)


# 데이터 등록 요청 모델
class CrudBody(BaseModel):
    content: str = Field(min_length=1, max_length=1000)


# CRUD API 인증 확인
def check_authorization(authorization: str):
    if os.getenv("CRUD_ENABLED") != "1":
        raise HTTPException(403, "CRUD is disabled")

    token = os.getenv("CRUD_API_TOKEN", "")
    if not token or not secrets.compare_digest(
        authorization.encode("utf-8"),
        ("Bearer " + token).encode("utf-8"),
    ):
        raise HTTPException(403, "Unauthorized CRUD request")


def _target_schema() -> str:
    return (os.getenv("DB_SCHEMA") or "public").strip()


# 로컬 PostgreSQL 연결 (scripts.pg_adapters.pg_connection 풀 사용)
@contextlib.contextmanager
def get_connection():
    if os.getenv("CRUD_ENABLED") != "1":
        raise HTTPException(403, "CRUD is disabled")

    dsn = (os.getenv("DATABASE_URL") or "").strip()
    if not dsn:
        raise HTTPException(503, "Database connection failed")

    from scripts.pg_adapters import pg_connection

    expected_user = unquote(urlparse(dsn).username or "")
    expected_schema = _target_schema()

    with pg_connection(dsn, timeout_s=10) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_user AS db_user, current_schema() AS db_schema")
            info = cur.fetchone()
            db_user = info["db_user"]
            db_schema = info["db_schema"]

            # DB 계정 확인
            if expected_user and db_user != expected_user:
                raise HTTPException(403, "DB account mismatch")

            # DB Schema 확인
            if db_schema != expected_schema:
                raise HTTPException(403, "DB schema mismatch")

        yield conn


# Health API: 실제 DB 연결 확인
@router.get("/health")
def crud_health(authorization: str = Header(default="")):
    check_authorization(authorization)

    try:
        with get_connection():
            return {
                "status": "ok",
                "module": "crud",
                "database_connected": True,
            }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Database connection failed")


# CREATE API: 데이터 등록
@router.post("", status_code=201)
def create_item(
    body: CrudBody,
    authorization: str = Header(default=""),
):
    check_authorization(authorization)

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                table = sql.Identifier(_target_schema(), "crud_test")
                cur.execute(
                    sql.SQL("""
                        INSERT INTO {} (content)
                        VALUES (%s)
                        RETURNING id, content, created_at
                    """).format(table),
                    (body.content,),
                )
                row = cur.fetchone()

            conn.commit()
            return {
                "status": "success",
                "operation": "CREATE",
                "id": row["id"],
                "content": row["content"],
                "created_at": row["created_at"],
            }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Data creation failed")
