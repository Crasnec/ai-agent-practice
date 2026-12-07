"""Offline test helpers: mock OpenAI HTTP + fake PostgreSQL repo, blocking non-loopback sockets."""
import json
import socket

import httpx
import pytest

import api.index as poc

TOKEN = "placeholder-poc-token-for-tests"
CHUNK_PREFIX = "f" * 64


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    real_connect = socket.socket.connect

    def loopback_only(sock, address, *a, **k):
        host = address[0] if isinstance(address, tuple) else address
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"real network access attempted: {host}")
        return real_connect(sock, address, *a, **k)

    def refuse(*a, **k):
        raise AssertionError("real network access attempted")
    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setenv("OPENAI_API_KEY", "placeholder-openai-key")
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:test@db.test:5432/test")
    monkeypatch.setenv("CHAT_MODEL", "test-chat-model")
    monkeypatch.setenv("LIVE_ENABLED", "1")
    monkeypatch.setenv("POC_TOKEN", TOKEN)
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    for k in ("CHAT_MAX_TOKENS", "LIVE_MAX_REQUESTS", "OPENAI_BASE_URL", "LANGSMITH_API_KEY", "LANGCHAIN_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(poc, "_live_admitted", 0)


class Upstream:
    def __init__(self, emb=200, chat=200, finish="stop", multi_rows=None):
        self.emb, self.chat, self.finish = emb, chat, finish
        self.multi_rows = multi_rows
        self.emb_req, self.chat_req, self.rpc_req, self.multi_req, self.other = [], [], [], [], []

    def handler(self, request):
        path = request.url.path
        if request.url.host == "api.openai.com" and path.endswith("/embeddings"):
            self.emb_req.append(request)
            if self.emb != 200:
                return httpx.Response(self.emb, json={"error": {"message": "upstream error"}})
            n = len(json.loads(request.content)["input"])
            return httpx.Response(200, json={"object": "list", "model": "text-embedding-3-small",
                                             "usage": {"prompt_tokens": 5, "total_tokens": 5},
                                             "data": [{"object": "embedding", "index": i, "embedding": [0.01] * 1536}
                                                      for i in range(n)]})
        if request.url.host == "api.openai.com" and path.endswith("/chat/completions"):
            self.chat_req.append(request)
            if self.chat != 200:
                return httpx.Response(self.chat, json={"error": {"message": "upstream error"}})
            return httpx.Response(200, json={"id": "c1", "object": "chat.completion", "created": 0, "model": "test-chat-model",
                                             "choices": [{"index": 0, "finish_reason": self.finish,
                                                          "message": {"role": "assistant", "content": "답변 [" + CHUNK_PREFIX + ":3:0]"}}],
                                             "usage": {"prompt_tokens": 1234, "completion_tokens": 56, "total_tokens": 1290,
                                                       "completion_tokens_details": {"reasoning_tokens": 40}}})
        self.other.append(request)
        return httpx.Response(599)

    def match_chunks(self, vector, match_count=4):
        self.rpc_req.append({"rpc": "poc_match_chunks", "query_embedding": vector, "match_count": match_count})
        return [{"id": f"{CHUNK_PREFIX}:{p}:0", "source": "doc.pdf", "page": p, "content": "근거", "similarity": s}
                for p, s in ((3, 0.5), (1, 0.4), (2, 0.3))]

    def match_active_chunks(self, vector, match_count=4, include_legacy=True):
        self.rpc_req.append({"rpc": "poc_match_active_chunks", "query_embedding": vector,
                             "match_count": match_count, "include_legacy": include_legacy})
        return [{"id": f"{CHUNK_PREFIX}:{p}:0", "source": "doc.pdf", "page": p, "content": "근거", "similarity": s}
                for p, s in ((3, 0.5), (1, 0.4), (2, 0.3))]

    def match_active_chunks_multi(self, vectors, match_count=8, include_legacy=True):
        self.multi_req.append({"query_embeddings": vectors, "match_count": match_count, "include_legacy": include_legacy})
        return list(self.multi_rows or [])


@pytest.fixture
def upstream(monkeypatch):
    import langchain_openai
    up = Upstream()
    created = {}
    real_chat, real_emb = langchain_openai.ChatOpenAI, langchain_openai.OpenAIEmbeddings
    monkeypatch.setattr(poc, "_transport", lambda: httpx.MockTransport(up.handler))
    monkeypatch.setattr(poc, "_db_repo", lambda: up)

    def chat(**kw):
        created["chat"] = kw
        return real_chat(**kw)

    def emb(**kw):
        created["emb"] = kw
        return real_emb(**kw)

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", chat)
    monkeypatch.setattr(langchain_openai, "OpenAIEmbeddings", emb)
    up.created = created
    return up
