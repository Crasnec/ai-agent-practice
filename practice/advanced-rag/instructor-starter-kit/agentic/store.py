"""Agent state store: threads (ownership, lease, status), paid-call ledger, cumulative usage caps, LangGraph checkpoints
and writes, memory (conversation turns / working memory) and run events.

Two implementations with the same semantics:
  SqliteAgentStore    local file (survives process restarts; used offline, in tests and in MOCK mode)
  PostgresAgentStore  PostgreSQL tables + RPCs from db/migrations/004 (service_role only, RLS on, no policies).

Thread claim results (atomic):
  NEW        thread created, caller holds the lease
  RESUME     unfinished thread (lease expired, FAILED retryable, INTERRUPTED) taken over by the caller
  BUSY       another worker holds a valid lease (concurrent request) -> 409
  COMPLETED  finished (DONE / ABSTAINED / BLOCKED / STOPPED / CANCELLED) -> never re-executed
  UNCERTAIN  a paid call's outcome is unknown -> needs a person, never auto-resumed
  FORBIDDEN  thread belongs to another owner (the API answers 404, no probing)
Paid-call ledger: begin_call writes PENDING before the request (and reserves the cumulative cap); end_call marks DONE /
FAILED. A PENDING call found on resume means the outcome is unknown: UNCERTAIN, no automatic re-call.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time

FINAL = ("DONE", "ABSTAINED", "BLOCKED", "STOPPED", "CANCELLED")
RESUMABLE = ("RUNNING", "FAILED", "INTERRUPTED")


def owner_hash(user: str) -> str:
    return hashlib.sha256(("agent-owner:" + user).encode()).hexdigest()[:32]


def content_ref(owner: str, content: str) -> str:
    return hashlib.sha256((owner + "\x00" + content).encode()).hexdigest()


class SqliteAgentStore:
    def __init__(self, path: str = ":memory:", clock=time.time):
        self.path, self.clock = path, clock
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self._db.execute("pragma journal_mode=wal") if path != ":memory:" else None
        self._db.executescript("""
        create table if not exists threads (thread_id text primary key, owner text not null, status text not null,
          run_id text, lease_owner text, lease_until real, cancel_requested integer default 0, attempts integer default 0,
          question_sha text, result text, error text, created_at real, updated_at real);
        create table if not exists calls (run_id text, call_key text, kind text, scope text, status text, result text,
          created_at real, updated_at real, primary key (run_id, call_key));
        create table if not exists usage (scope text, kind text, used integer, primary key (scope, kind));
        create table if not exists checkpoints (thread_id text, checkpoint_ns text, checkpoint_id text, parent_checkpoint_id text,
          type text, checkpoint text, metadata text, created_at real, primary key (thread_id, checkpoint_ns, checkpoint_id));
        create table if not exists writes (thread_id text, checkpoint_ns text, checkpoint_id text, task_id text, idx integer,
          channel text, type text, value text, task_path text, primary key (thread_id, checkpoint_ns, checkpoint_id, task_id, idx));
        create table if not exists memory (owner text, ref text, thread_id text, kind text, content text, created_at real,
          primary key (owner, ref));
        create table if not exists events (thread_id text, run_id text, seq integer, node text, payload text, created_at real,
          primary key (thread_id, run_id, seq));
        """)

    def _tx(self):
        store = self

        class Tx:
            def __enter__(self):
                store._lock.acquire()
                store._db.execute("begin immediate")   # write lock across processes (file DB)
                return store._db

            def __exit__(self, et, ev, tb):
                try:
                    store._db.execute("commit" if et is None else "rollback")
                finally:
                    store._lock.release()
        return Tx()

    # ---------------- threads ----------------
    def claim(self, thread_id: str, owner: str, lease_owner: str, lease_s: float, *, create: bool,
              question_sha: str | None = None, run_id: str | None = None) -> dict:
        now = self.clock()
        with self._tx() as db:
            row = db.execute("select owner, status, lease_owner, lease_until from threads where thread_id=?", (thread_id,)).fetchone()
            if row is None:
                if not create:
                    return {"result": "NOT_FOUND"}
                db.execute("insert into threads values (?,?,?,?,?,?,0,1,?,?,?,?,?)",
                           (thread_id, owner, "RUNNING", run_id, lease_owner, now + lease_s, question_sha, None, None, now, now))
                return {"result": "NEW"}
            o, status, lo, until = row
            if o != owner:
                return {"result": "FORBIDDEN"}
            if status in FINAL:
                return {"result": "COMPLETED", "status": status}
            if status == "UNCERTAIN":
                return {"result": "UNCERTAIN"}
            if status == "RUNNING" and until is not None and until > now and lo != lease_owner:
                return {"result": "BUSY"}
            db.execute("update threads set status='RUNNING', lease_owner=?, lease_until=?, attempts=attempts+1, "
                       "cancel_requested=0, updated_at=? where thread_id=?", (lease_owner, now + lease_s, now, thread_id))
            return {"result": "RESUME", "previous_status": status}

    def renew(self, thread_id: str, lease_owner: str, lease_s: float) -> bool:
        now = self.clock()
        with self._tx() as db:
            cur = db.execute("update threads set lease_until=?, updated_at=? where thread_id=? and lease_owner=? and status='RUNNING'",
                             (now + lease_s, now, thread_id, lease_owner))
            return cur.rowcount == 1

    def release(self, thread_id: str, lease_owner: str, status: str, result: dict | None = None, error: dict | None = None) -> bool:
        now = self.clock()
        with self._tx() as db:
            cur = db.execute("update threads set status=?, lease_owner=null, lease_until=null, result=?, error=?, updated_at=? "
                             "where thread_id=? and lease_owner=?",
                             (status, json.dumps(result, ensure_ascii=False) if result is not None else None,
                              json.dumps(error) if error else None, now, thread_id, lease_owner))
            return cur.rowcount == 1

    def get_thread(self, thread_id: str) -> dict | None:
        with self._lock:
            r = self._db.execute("select thread_id, owner, status, run_id, lease_owner, lease_until, cancel_requested, attempts, "
                                 "result, error, created_at, updated_at from threads where thread_id=?", (thread_id,)).fetchone()
        if r is None:
            return None
        keys = ("thread_id", "owner", "status", "run_id", "lease_owner", "lease_until", "cancel_requested", "attempts",
                "result", "error", "created_at", "updated_at")
        d = dict(zip(keys, r))
        d["result"] = json.loads(d["result"]) if d["result"] else None
        d["error"] = json.loads(d["error"]) if d["error"] else None
        d["cancel_requested"] = bool(d["cancel_requested"])
        return d

    def request_cancel(self, thread_id: str, owner: str) -> str:
        with self._tx() as db:
            row = db.execute("select owner, status from threads where thread_id=?", (thread_id,)).fetchone()
            if row is None or row[0] != owner:
                return "NOT_FOUND"
            if row[1] in FINAL:
                return "ALREADY_FINAL"
            db.execute("update threads set cancel_requested=1, updated_at=? where thread_id=?", (self.clock(), thread_id))
            return "REQUESTED"

    def cancel_requested(self, thread_id: str) -> bool:
        with self._lock:
            r = self._db.execute("select cancel_requested from threads where thread_id=?", (thread_id,)).fetchone()
        return bool(r and r[0])

    def mark_uncertain(self, thread_id: str, lease_owner: str, error: dict) -> bool:
        return self.release(thread_id, lease_owner, "UNCERTAIN", None, error)

    # ---------------- paid-call ledger + cumulative caps ----------------
    def begin_call(self, run_id: str, call_key: str, kind: str, scope: str, cap: int | None) -> dict:
        """status GO (PENDING written, cap reserved) | DONE (completed before: `result` is the stored outcome, nothing is
        sent again) | UNCERTAIN (PENDING from a crashed attempt) | CAP (cumulative cap reached; nothing written)."""
        now = self.clock()
        with self._tx() as db:
            row = db.execute("select status, result from calls where run_id=? and call_key=?", (run_id, call_key)).fetchone()
            if row is not None:
                if row[0] == "DONE":
                    return {"status": "DONE", "result": json.loads(row[1]) if row[1] else None}
                if row[0] in ("PENDING", "UNCERTAIN"):
                    return {"status": "UNCERTAIN"}
                # FAILED with a known error response: a new attempt is a new paid call (counted again)
            used = (db.execute("select used from usage where scope=? and kind=?", (scope, kind)).fetchone() or (0,))[0]
            if cap is not None and used >= cap:
                return {"status": "CAP", "used": used}
            db.execute("insert into usage values (?,?,1) on conflict(scope, kind) do update set used=used+1", (scope, kind))
            db.execute("insert into calls values (?,?,?,?,'PENDING',null,?,?) on conflict(run_id, call_key) do update set "
                       "status='PENDING', updated_at=excluded.updated_at", (run_id, call_key, kind, scope, now, now))
            return {"status": "GO", "used": used + 1}

    def end_call(self, run_id: str, call_key: str, status: str, result=None) -> None:
        assert status in ("DONE", "FAILED", "UNCERTAIN")
        with self._tx() as db:
            db.execute("update calls set status=?, result=?, updated_at=? where run_id=? and call_key=?",
                       (status, json.dumps(result, ensure_ascii=False) if result is not None else None, self.clock(),
                        run_id, call_key))

    def usage(self, scope: str) -> dict:
        with self._lock:
            return dict(self._db.execute("select kind, used from usage where scope=?", (scope,)).fetchall())

    def calls(self, run_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute("select call_key, kind, status from calls where run_id=? order by created_at", (run_id,)).fetchall()
        return [{"call_key": a, "kind": b, "status": c} for a, b, c in rows]

    # ---------------- checkpoints ----------------
    def put_checkpoint(self, row: dict) -> None:
        with self._tx() as db:
            db.execute("insert or replace into checkpoints values (?,?,?,?,?,?,?,?)",
                       (row["thread_id"], row["checkpoint_ns"], row["checkpoint_id"], row.get("parent_checkpoint_id"),
                        row["type"], row["checkpoint"], json.dumps(row["metadata"], ensure_ascii=False), self.clock()))

    def get_checkpoint(self, thread_id: str, ns: str, checkpoint_id: str | None) -> dict | None:
        rows = self.list_checkpoints(thread_id, ns, checkpoint_id=checkpoint_id, limit=1)
        return rows[0] if rows else None

    def list_checkpoints(self, thread_id: str, ns: str | None, *, checkpoint_id: str | None = None,
                         before: str | None = None, limit: int | None = None) -> list[dict]:
        q, args = "select thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata from checkpoints where thread_id=?", [thread_id]
        if ns is not None:
            q += " and checkpoint_ns=?"; args.append(ns)
        if checkpoint_id:
            q += " and checkpoint_id=?"; args.append(checkpoint_id)
        if before:
            q += " and checkpoint_id<?"; args.append(before)
        q += " order by checkpoint_id desc"
        if limit:
            q += f" limit {int(limit)}"
        with self._lock:
            rows = self._db.execute(q, args).fetchall()
        keys = ("thread_id", "checkpoint_ns", "checkpoint_id", "parent_checkpoint_id", "type", "checkpoint", "metadata")
        return [{**dict(zip(keys, r)), "metadata": json.loads(r[6])} for r in rows]

    def put_writes(self, rows: list[dict], *, overwrite: bool) -> None:
        with self._tx() as db:
            for r in rows:
                db.execute(("insert or replace" if overwrite else "insert or ignore") + " into writes values (?,?,?,?,?,?,?,?,?)",
                           (r["thread_id"], r["checkpoint_ns"], r["checkpoint_id"], r["task_id"], r["idx"], r["channel"],
                            r["type"], r["value"], r.get("task_path", "")))

    def get_writes(self, thread_id: str, ns: str, checkpoint_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute("select task_id, idx, channel, type, value, task_path from writes where thread_id=? and "
                                    "checkpoint_ns=? and checkpoint_id=? order by task_id, idx", (thread_id, ns, checkpoint_id)).fetchall()
        return [dict(zip(("task_id", "idx", "channel", "type", "value", "task_path"), r)) for r in rows]

    # ---------------- memory + events ----------------
    def put_memory(self, owner: str, thread_id: str, kind: str, content: str) -> str:
        ref = content_ref(owner, content)
        with self._tx() as db:
            db.execute("insert or ignore into memory values (?,?,?,?,?,?)", (owner, ref, thread_id, kind, content, self.clock()))
        return ref

    def get_memory(self, owner: str, ref: str) -> str | None:
        with self._lock:
            r = self._db.execute("select content from memory where owner=? and ref=?", (owner, ref)).fetchone()
        if r is None:
            return None
        if content_ref(owner, r[0]) != ref:          # integrity: the reference is the content hash
            raise ValueError("memory integrity check failed")
        return r[0]

    def list_memory(self, owner: str, thread_id: str, kind: str, limit: int = 10) -> list[str]:
        with self._lock:
            rows = self._db.execute("select content from memory where owner=? and thread_id=? and kind=? order by created_at desc, rowid desc limit ?",
                                    (owner, thread_id, kind, limit)).fetchall()
        return [r[0] for r in reversed(rows)]

    def put_event(self, thread_id: str, run_id: str, seq: int, node: str, payload: dict) -> None:
        with self._tx() as db:
            db.execute("insert or replace into events values (?,?,?,?,?,?)",
                       (thread_id, run_id, seq, node, json.dumps(payload, ensure_ascii=False), self.clock()))

    def events(self, thread_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute("select run_id, seq, node, payload from events where thread_id=? order by created_at, seq",
                                    (thread_id,)).fetchall()
        return [{"run_id": a, "seq": b, "node": c, "payload": json.loads(d)} for a, b, c, d in rows]


class PostgresAgentStore:
    """Same interface over PostgreSQL (psycopg). Every query is counted in `counter["db"]`."""

    def __init__(self, dsn: str, *, counter: dict | None = None, timeout_s: float = 10.0, connect=None):
        self.dsn = dsn
        self.counter = counter if counter is not None else {}
        self.timeout_s = timeout_s
        self._connect_fn = connect

    def _connect(self):
        self.counter["db"] = self.counter.get("db", 0) + 1
        if self._connect_fn is not None:
            return self._connect_fn()
        import psycopg
        from psycopg.rows import dict_row
        return psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=max(int(self.timeout_s), 1))

    @staticmethod
    def _iso(val):
        from datetime import datetime, timezone
        if isinstance(val, datetime):
            return (val if val.tzinfo else val.replace(tzinfo=timezone.utc)).isoformat()
        return val

    # threads
    def claim(self, thread_id, owner, lease_owner, lease_s, *, create, question_sha=None, run_id=None):
        with self._connect() as conn:
            row = conn.execute(
                "select public.poc_agent_claim(%s, %s, %s, %s, %s, %s, %s) as res",
                (thread_id, owner, lease_owner, int(lease_s), bool(create), question_sha, run_id),
            ).fetchone()
            conn.commit()
        return row["res"]

    def renew(self, thread_id, lease_owner, lease_s):
        with self._connect() as conn:
            row = conn.execute(
                "select public.poc_agent_renew(%s, %s, %s) as res",
                (thread_id, lease_owner, int(lease_s)),
            ).fetchone()
            conn.commit()
        return bool(row and row["res"])

    def release(self, thread_id, lease_owner, status, result=None, error=None):
        with self._connect() as conn:
            row = conn.execute(
                "select public.poc_agent_release(%s, %s, %s, %s::jsonb, %s::jsonb) as res",
                (thread_id, lease_owner, status,
                 json.dumps(result, ensure_ascii=False) if result is not None else None,
                 json.dumps(error, ensure_ascii=False) if error is not None else None),
            ).fetchone()
            conn.commit()
        return bool(row and row["res"])

    def get_thread(self, thread_id):
        with self._connect() as conn:
            row = conn.execute(
                "select thread_id, owner, status, run_id, lease_owner, lease_until, cancel_requested, attempts, "
                "result, error, created_at, updated_at from public.poc_agent_threads where thread_id = %s",
                (thread_id,),
            ).fetchone()
        return {k: self._iso(v) for k, v in row.items()} if row else None

    def request_cancel(self, thread_id, owner):
        with self._connect() as conn:
            row = conn.execute("select public.poc_agent_cancel(%s, %s) as res", (thread_id, owner)).fetchone()
            conn.commit()
        return row["res"]

    def cancel_requested(self, thread_id):
        with self._connect() as conn:
            row = conn.execute(
                "select cancel_requested from public.poc_agent_threads where thread_id = %s", (thread_id,)
            ).fetchone()
        return bool(row and row["cancel_requested"])

    def mark_uncertain(self, thread_id, lease_owner, error):
        return self.release(thread_id, lease_owner, "UNCERTAIN", None, error)

    # ledger
    def begin_call(self, run_id, call_key, kind, scope, cap):
        with self._connect() as conn:
            row = conn.execute(
                "select public.poc_agent_begin_call(%s, %s, %s, %s, %s) as res",
                (run_id, call_key, kind, scope, cap),
            ).fetchone()
            conn.commit()
        return row["res"]

    def end_call(self, run_id, call_key, status, result=None):
        assert status in ("DONE", "FAILED", "UNCERTAIN")
        with self._connect() as conn:
            conn.execute(
                "select public.poc_agent_end_call(%s, %s, %s, %s::jsonb)",
                (run_id, call_key, status, json.dumps(result, ensure_ascii=False) if result is not None else None),
            )
            conn.commit()

    def usage(self, scope):
        with self._connect() as conn:
            rows = conn.execute("select kind, used from public.poc_agent_usage where scope = %s", (scope,)).fetchall()
        return {r["kind"]: r["used"] for r in rows}

    def calls(self, run_id):
        with self._connect() as conn:
            rows = conn.execute(
                "select call_key, kind, status from public.poc_agent_calls where run_id = %s order by created_at",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # checkpoints
    def put_checkpoint(self, row):
        with self._connect() as conn:
            conn.execute(
                "insert into public.poc_agent_checkpoints "
                "(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
                "values (%s, %s, %s, %s, %s, %s, %s::jsonb) "
                "on conflict (thread_id, checkpoint_ns, checkpoint_id) do update set "
                "parent_checkpoint_id = excluded.parent_checkpoint_id, type = excluded.type, "
                "checkpoint = excluded.checkpoint, metadata = excluded.metadata",
                (row["thread_id"], row["checkpoint_ns"], row["checkpoint_id"], row.get("parent_checkpoint_id"),
                 row["type"], row["checkpoint"], json.dumps(row["metadata"], ensure_ascii=False)),
            )
            conn.commit()

    def get_checkpoint(self, thread_id, ns, checkpoint_id):
        rows = self.list_checkpoints(thread_id, ns, checkpoint_id=checkpoint_id, limit=1)
        return rows[0] if rows else None

    def list_checkpoints(self, thread_id, ns, *, checkpoint_id=None, before=None, limit=None):
        q = ("select thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata "
             "from public.poc_agent_checkpoints where thread_id = %s")
        args = [thread_id]
        if ns is not None:
            q += " and checkpoint_ns = %s"
            args.append(ns)
        if checkpoint_id:
            q += " and checkpoint_id = %s"
            args.append(checkpoint_id)
        if before:
            q += " and checkpoint_id < %s"
            args.append(before)
        q += " order by checkpoint_id desc"
        if limit:
            q += f" limit {int(limit)}"
        with self._connect() as conn:
            rows = conn.execute(q, args).fetchall()
        return [dict(r) for r in rows]

    def put_writes(self, rows, *, overwrite):
        if not rows:
            return
        conflict = ("do update set channel = excluded.channel, type = excluded.type, "
                    "value = excluded.value, task_path = excluded.task_path"
                    if overwrite else "do nothing")
        with self._connect() as conn:
            for r in rows:
                conn.execute(
                    "insert into public.poc_agent_writes "
                    "(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, value, task_path) "
                    f"values (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    f"on conflict (thread_id, checkpoint_ns, checkpoint_id, task_id, idx) {conflict}",
                    (r["thread_id"], r["checkpoint_ns"], r["checkpoint_id"], r["task_id"], int(r["idx"]),
                     r["channel"], r["type"], r["value"], r.get("task_path", "")),
                )
            conn.commit()

    def get_writes(self, thread_id, ns, checkpoint_id):
        with self._connect() as conn:
            rows = conn.execute(
                "select task_id, idx, channel, type, value, task_path from public.poc_agent_writes "
                "where thread_id = %s and checkpoint_ns = %s and checkpoint_id = %s order by task_id, idx",
                (thread_id, ns, checkpoint_id),
            ).fetchall()
        return [dict(r) for r in rows]

    # memory + events
    def put_memory(self, owner, thread_id, kind, content):
        ref = content_ref(owner, content)
        with self._connect() as conn:
            conn.execute(
                "insert into public.poc_agent_memory (owner, ref, thread_id, kind, content) "
                "values (%s, %s, %s, %s, %s) on conflict (owner, ref) do nothing",
                (owner, ref, thread_id, kind, content),
            )
            conn.commit()
        return ref

    def get_memory(self, owner, ref):
        with self._connect() as conn:
            row = conn.execute(
                "select content from public.poc_agent_memory where owner = %s and ref = %s",
                (owner, ref),
            ).fetchone()
        if not row:
            return None
        if content_ref(owner, row["content"]) != ref:
            raise ValueError("memory integrity check failed")
        return row["content"]

    def list_memory(self, owner, thread_id, kind, limit=10):
        with self._connect() as conn:
            rows = conn.execute(
                "select content from public.poc_agent_memory "
                "where owner = %s and thread_id = %s and kind = %s order by created_at desc limit %s",
                (owner, thread_id, kind, int(limit)),
            ).fetchall()
        return [r["content"] for r in reversed(rows)]

    def put_event(self, thread_id, run_id, seq, node, payload):
        with self._connect() as conn:
            conn.execute(
                "insert into public.poc_agent_events (thread_id, run_id, seq, node, payload) "
                "values (%s, %s, %s, %s, %s::jsonb) "
                "on conflict (thread_id, run_id, seq) do update set node = excluded.node, payload = excluded.payload",
                (thread_id, run_id, int(seq), node, json.dumps(payload, ensure_ascii=False)),
            )
            conn.commit()

    def events(self, thread_id):
        with self._connect() as conn:
            rows = conn.execute(
                "select run_id, seq, node, payload from public.poc_agent_events "
                "where thread_id = %s order by created_at, seq",
                (thread_id,),
            ).fetchall()
        return [dict(r) for r in rows]
