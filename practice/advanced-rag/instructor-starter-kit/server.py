"""Self-hosted unified ASGI entrypoint.

Serves both the FastAPI backend (/api/*) and the built Vite frontend (dist/) from a single
uvicorn server, backed by PostgreSQL (pgvector + pg_trgm) and local disk storage.
"""
from __future__ import annotations

import mimetypes
import os
from pathlib import Path

from dotenv import load_dotenv

KIT_DIR = Path(__file__).resolve().parent
if not os.getenv("PYTEST_CURRENT_TEST"):
    load_dotenv(KIT_DIR / ".env.local", override=False)
    load_dotenv(KIT_DIR / ".env", override=False)

from api.index import app as api_app  # noqa: E402

DIST_DIR = KIT_DIR / "dist"


SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"content-security-policy",
     b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"),
]


class UnifiedApp:
    """Routes /api* to FastAPI (including /api/mcp and SSE) and everything else to dist/."""

    def __init__(self, api, dist_dir: Path):
        self.api = api
        self.dist_dir = dist_dir.resolve()

    async def _send_file(self, send, path: Path, head_only: bool = False) -> None:
        data = path.read_bytes()
        ctype, _ = mimetypes.guess_type(str(path))
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"
        headers = [
            (b"content-type", ctype.encode("ascii")),
            (b"content-length", str(len(data)).encode("ascii")),
            (b"cache-control", b"public, max-age=31536000, immutable" if "/assets/" in path.as_posix() else b"no-cache"),
            *SECURITY_HEADERS,
        ]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"" if head_only else data})

    async def _send_plain(self, send, status: int, text: str) -> None:
        data = text.encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(data)).encode("ascii")),
                *SECURITY_HEADERS,
            ],
        })
        await send({"type": "http.response.body", "body": data})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.api(scope, receive, send)
            return
        path = scope.get("path", "/")
        if path == "/api" or path.startswith("/api/"):
            await self.api(scope, receive, send)
            return
        method = scope.get("method", "GET").upper()
        if method not in ("GET", "HEAD"):
            await self._send_plain(send, 405, "Method Not Allowed")
            return
        if not self.dist_dir.exists():
            await self._send_plain(send, 503, "Frontend not built yet; run `npm run build`")
            return
        rel = path.lstrip("/")
        target = (self.dist_dir / rel).resolve() if rel else (self.dist_dir / "index.html").resolve()
        # Prevent path traversal outside dist/ (is_relative_to avoids sibling-prefix collisions)
        if not target.is_relative_to(self.dist_dir) or not target.is_file():
            # Missing static asset returns 404; SPA routes fall back to index.html
            if "." in Path(rel).name or ".." in Path(rel).parts:
                await self._send_plain(send, 404, "Not Found")
                return
            target = (self.dist_dir / "index.html").resolve()
            if not target.is_file():
                await self._send_plain(send, 404, "index.html not found")
                return
        await self._send_file(send, target, head_only=(method == "HEAD"))


app = UnifiedApp(api_app, DIST_DIR)


if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("server:app", host=host, port=port, workers=1)
