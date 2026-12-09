"""Audit log: every deadline expiry and every cancellation goes to PostgreSQL (table dispatcher.request_events, see schema.sql).

Metadata only (ids, queue, timings, counts, status): never prompt text, answers or keys.

The same pipeline also carries the per-request log (table dispatcher.request_log, `audit.request_log: true`): one row per finished
request with its wait, service time, token counts and speeds. Those rows have `"kind": "request"`; they have a rate budget of their own and
may use only part of the buffer and of the spool, so a flood of requests can never push out the deadline and cancel events.

The request path only calls `AuditLogger.emit()`, which appends to a bounded in-memory buffer and returns (never blocks, never raises).
A background task writes the buffer in batches (every `flush_interval_s` or `batch_rows` rows) in one transaction through a sink.
When the database fails or hangs, the batch goes to a spool directory (JSON lines, bounded) and is replayed oldest first when the
database is back; a spooled row is deleted only after the transaction that inserted it committed. The insert is
`ON CONFLICT DO NOTHING` (the unique index is on request_id, event, stage), so a replay (or a retry after a timeout whose outcome is unknown) never duplicates.

The sink is pluggable: `PgSink` talks to PostgreSQL with psycopg 3 (async); the tests use a fake sink.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import random
import socket
import time
import uuid
from datetime import datetime, timezone

from config import ConfigError

log = logging.getLogger("dispatcher.audit")

def _in_credentials_directory(path):
    """True when path is inside systemd's private credentials directory ($CREDENTIALS_DIRECTORY).
    That directory is readable by the service only, whatever the mode bits of the files in it say."""
    base = os.environ.get("CREDENTIALS_DIRECTORY")
    if not base:
        return False
    try:
        real, root = os.path.realpath(path), os.path.realpath(base)
    except (OSError, ValueError):
        return False
    return real.startswith(root.rstrip(os.sep) + os.sep)


EVENTS = ("deadline_expired", "cancel_requested", "client_disconnected", "upstream_aborted")
STAGES = ("queued", "running")
SEGMENT_BYTES = 4 * 1024 * 1024
COLUMNS = ("ts", "event", "stage", "request_id", "client_id", "queue", "model", "priority", "enqueued_at", "deadline_at", "waited_ms",
           "ran_ms", "tokens_out", "http_status", "detail", "host")
REQUEST_KIND = "request"
OUTCOMES = ("served", "error", "dropped")
REQUEST_COLUMNS = ("ts", "request_id", "client_id", "queue", "model", "priority", "stream", "outcome", "http_status", "enqueued_at", "waited_ms",
                   "ran_ms", "total_ms", "prompt_tokens", "prompt_cached_tokens", "completion_tokens", "prefill_tps", "decode_tps", "prompt_ms",
                   "predicted_ms", "host")
REQUEST_BUFFER_SHARE = 0.75         # request-log rows are refused when the buffer is this full: the rest is for the audit events
REQUEST_SPOOL_SHARE = 0.75          # ... and they may use this much of the spool
MAX_MS_INT = 2_000_000_000          # integer column
# ON CONFLICT DO NOTHING without a conflict target: with a target "(request_id, event, stage)" PostgreSQL also needs SELECT on those columns
# (verified: "permission denied for table request_events" for the INSERT-only role). The only unique index besides the identity primary key
# is request_events_once (request_id, event, stage), so the effect is the same.
INSERT_SQL = (f"INSERT INTO dispatcher.request_events ({', '.join(COLUMNS)}) VALUES ({', '.join(['%s'] * len(COLUMNS))}) "
              "ON CONFLICT DO NOTHING")
# Same for dispatcher.request_log: its only unique index (besides the identity primary key) is request_log_once (request_id).
REQUEST_SQL = (f"INSERT INTO dispatcher.request_log ({', '.join(REQUEST_COLUMNS)}) VALUES ({', '.join(['%s'] * len(REQUEST_COLUMNS))}) "
               "ON CONFLICT DO NOTHING")


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds")


def make_event(event, stage, request_id, client_id, queue, *, model=None, priority=None, enqueued_at=None, deadline_at=None, waited_ms=None,
               ran_ms=None, tokens_out=None, http_status=None, detail=None, host=None, now=None):
    """One audit row as a JSON-friendly dict (times are epoch seconds in `enqueued_at`/`deadline_at`/`now`, stored as ISO text)."""
    def clip(s, n):
        return None if s is None else str(s)[:n]
    return {
        "ts": iso(now if now is not None else time.time()), "event": event, "stage": stage, "request_id": str(request_id),
        "client_id": clip(client_id, 200) or "unknown", "queue": queue, "model": clip(model, 200), "priority": priority,
        "enqueued_at": None if enqueued_at is None else iso(enqueued_at), "deadline_at": None if deadline_at is None else iso(deadline_at),
        "waited_ms": None if waited_ms is None else max(0, int(waited_ms)), "ran_ms": None if ran_ms is None else max(0, int(ran_ms)),
        "tokens_out": tokens_out, "http_status": http_status, "detail": clip(detail, 500), "host": clip(host or socket.gethostname(), 100),
    }


def _clamp_ms(v):
    return None if v is None else max(0, min(int(v), MAX_MS_INT))


def make_request_row(request_id, client_id, queue, *, model=None, priority=None, stream=False, outcome="error", http_status=None, enqueued_at=None,
                     waited_ms=0, ran_ms=None, numbers=None, host=None, now=None):
    """One request-log row as a JSON-friendly dict. Numbers and ids only. `numbers` is the result of timings.extract() (or None).
    `total_ms` is what the caller saw: the wait plus the time at the model."""
    n = numbers or {}

    def clip(s, k):
        return None if s is None else str(s)[:k]

    def real(v):
        return None if v is None else round(float(v), 3)
    waited = _clamp_ms(waited_ms) or 0
    ran = _clamp_ms(ran_ms)
    return {
        "kind": REQUEST_KIND, "ts": iso(now if now is not None else time.time()), "request_id": str(request_id),
        "client_id": clip(client_id, 200) or "unknown", "queue": queue, "model": clip(model, 200), "priority": priority, "stream": bool(stream),
        "outcome": outcome, "http_status": http_status, "enqueued_at": None if enqueued_at is None else iso(enqueued_at),
        "waited_ms": waited, "ran_ms": ran, "total_ms": _clamp_ms(waited + (ran or 0)),
        "prompt_tokens": n.get("prompt_tokens"), "prompt_cached_tokens": n.get("prompt_cached_tokens"),
        "completion_tokens": n.get("completion_tokens"), "prefill_tps": real(n.get("prefill_tps")), "decode_tps": real(n.get("decode_tps")),
        "prompt_ms": real(n.get("prompt_ms")), "predicted_ms": real(n.get("predicted_ms")), "host": clip(host or socket.gethostname(), 100),
    }


def is_request_row(row):
    return isinstance(row, dict) and row.get("kind") == REQUEST_KIND


def prepare_audit(a):
    """Start-up checks of the audit settings: reads the password file (never logged) and makes sure the spool directory is usable.
    Returns the password. Raises ConfigError."""
    try:
        st = os.stat(a.password_file)
        with open(a.password_file, "r", encoding="utf-8") as f:
            password = f.readline().rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"cannot read the audit password file {a.password_file}: {getattr(e, 'strerror', None) or type(e).__name__}") from None
    if not password:
        raise ConfigError(f"the audit password file {a.password_file} is empty")
    if st.st_mode & 0o077 and not _in_credentials_directory(a.password_file):
        log.warning("audit password file %s can be read by other users; chmod 600 it", a.password_file)
    try:
        os.makedirs(a.spool, mode=0o700, exist_ok=True)
    except OSError as e:
        raise ConfigError(f"cannot create the audit spool directory {a.spool}: {e.strerror}") from None
    if not os.access(a.spool, os.W_OK | os.X_OK):
        raise ConfigError(f"the audit spool directory {a.spool} is not writable")
    return password


# ---------------------------------------------------------------------- sinks
class PgSink:
    """psycopg 3 async sink. Opens its connection lazily and drops it on any failure (the logger reconnects with backoff)."""

    def __init__(self, cfg, password):
        try:
            import psycopg
            from psycopg import errors
        except ImportError as e:
            raise RuntimeError("the audit log needs psycopg 3 (Debian package python3-psycopg) for this Python") from e
        self._pg = psycopg
        self._errors = errors
        # A row the database refuses for good: bad data or a violated constraint. For request-log rows also a table that is not there yet
        # or an INSERT that is not granted yet (the admin has not applied part 4 of schema.sql): those rows are dropped and counted, they
        # must neither block the audit events in the same batch nor make the whole database look down.
        self._bad_row = (errors.DataError, errors.IntegrityError)
        self._bad_request_row = (errors.DataError, errors.IntegrityError, errors.UndefinedTable, errors.InsufficientPrivilege)
        self.cfg = cfg
        self._password = password
        self._conn = None

    def __repr__(self):
        return f"PgSink({self.cfg.host}:{self.cfg.port}/{self.cfg.dbname} as {self.cfg.user})"      # never the password

    def connect_kwargs(self):
        """Keyword arguments of the connection (never a DSN string, which could be logged with the password in it)."""
        c = self.cfg
        kw = {"host": c.host, "port": c.port, "dbname": c.dbname, "user": c.user, "password": self._password, "sslmode": c.sslmode,
              "application_name": c.application_name, "connect_timeout": int(max(1, c.connect_timeout_s)),
              "require_auth": "scram-sha-256", "keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3,
              "tcp_user_timeout": int(c.write_timeout_s * 1000)}
        if c.sslrootcert:
            kw["sslrootcert"] = c.sslrootcert
        return kw

    async def _connection(self):
        if self._conn is not None and not self._conn.closed:
            return self._conn
        self._conn = await self._pg.AsyncConnection.connect(autocommit=True, **self.connect_kwargs())
        return self._conn

    async def _drop(self):
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await asyncio.wait_for(conn.close(), 2)
            except BaseException as e:
                self._finish(conn)
                if isinstance(e, asyncio.CancelledError):
                    raise

    @staticmethod
    def _finish(conn):
        """Close the socket at once, without talking to the server (which may be frozen)."""
        try:
            conn.pgconn.finish()
        except Exception:
            pass

    def abort(self):
        """Called by the logger when a write hangs: kill the connection so the stuck call ends (a rollback would wait for the server)."""
        conn, self._conn = self._conn, None
        if conn is not None:
            self._finish(conn)

    @staticmethod
    def params(row):
        """Row dict -> insert parameters. Raises ValueError/KeyError/TypeError for a row that can never be inserted."""
        def ts(v):
            return None if v is None else datetime.fromisoformat(v)
        if row["event"] not in EVENTS or row["stage"] not in STAGES:
            raise ValueError("bad event or stage")
        return (ts(row["ts"]), row["event"], row["stage"], uuid.UUID(row["request_id"]), row["client_id"], row["queue"], row.get("model"),
                row.get("priority"), ts(row.get("enqueued_at")), ts(row.get("deadline_at")), row.get("waited_ms"), row.get("ran_ms"),
                row.get("tokens_out"), row.get("http_status"), row.get("detail"), row["host"])

    @staticmethod
    def request_params(row):
        """Request-log row dict -> insert parameters. Raises ValueError/KeyError/TypeError for a row that can never be inserted."""
        def ts(v):
            return datetime.fromisoformat(v)

        def num(k, kinds=(int,)):
            v = row.get(k)
            if v is not None and (isinstance(v, bool) or not isinstance(v, kinds)):
                raise TypeError(f"{k} must be a number")
            return v
        if row["outcome"] not in OUTCOMES or not isinstance(row["stream"], bool):
            raise ValueError("bad outcome or stream")
        ints = [num(k) for k in ("priority", "http_status", "waited_ms", "ran_ms", "total_ms", "prompt_tokens", "prompt_cached_tokens", "completion_tokens")]
        reals = [num(k, (int, float)) for k in ("prefill_tps", "decode_tps", "prompt_ms", "predicted_ms")]
        priority, http_status, waited, ran, total, prompt, cached, completion = ints
        return (ts(row["ts"]), uuid.UUID(row["request_id"]), row["client_id"], row["queue"], row.get("model"), priority, row["stream"], row["outcome"],
                http_status, ts(row["enqueued_at"]), waited, ran, total, prompt, cached, completion, *reals, row["host"])

    @classmethod
    def statement(cls, row):
        """(SQL, parameters) of one row: an audit event or a request-log row."""
        if is_request_row(row):
            return REQUEST_SQL, cls.request_params(row)
        return INSERT_SQL, cls.params(row)

    async def write_batch(self, rows):
        """Insert the rows in one transaction. Returns the rows the database refused for good (data or constraint errors); raises on
        anything transient (the logger spools the batch and retries)."""
        stmts, rejected = [], []
        for r in rows:
            try:
                stmts.append((*self.statement(r), r))
            except (ValueError, KeyError, TypeError):
                rejected.append(r)
        if not stmts:
            return rejected
        groups = {}
        for sql, params, _ in stmts:
            groups.setdefault(sql, []).append(params)
        has_requests = REQUEST_SQL in groups
        conn = await self._connection()
        try:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    for sql, plist in groups.items():
                        await cur.executemany(sql, plist)
            return rejected
        except self._bad_request_row if has_requests else self._bad_row:
            pass                                            # one bad row must not block the others: retry row by row
        except BaseException:
            await self._drop()
            raise
        try:
            for sql, params, r in stmts:
                try:
                    async with conn.transaction():
                        await conn.execute(sql, params)
                except self._bad_request_row if sql == REQUEST_SQL else self._bad_row:
                    rejected.append(r)
            return rejected
        except BaseException:
            await self._drop()
            raise

    async def ping(self):
        conn = await self._connection()
        try:
            await conn.execute("SELECT 1")
        except BaseException:
            await self._drop()
            raise

    async def close(self):
        await self._drop()


# ---------------------------------------------------------------------- spool
class Spool:
    """Append-only JSON-lines segments in one directory, replayed oldest first. Used from one task only (through threads)."""

    def __init__(self, directory, max_bytes):
        self.dir = directory
        self.max_bytes = max_bytes
        self.rows = 0                # rows (lines) waiting
        self.bytes = 0
        self.active = None           # path of the segment appended to
        self.read_path = None        # oldest segment, being replayed
        self.read_off = 0
        os.makedirs(directory, mode=0o700, exist_ok=True)

    def segments(self):
        return sorted(os.path.join(self.dir, n) for n in os.listdir(self.dir) if n.startswith("audit-") and n.endswith(".jsonl"))

    def scan(self):
        self.rows = self.bytes = 0
        for p in self.segments():
            try:
                with open(p, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            self.rows += data.count(b"\n")
            self.bytes += len(data)

    def append(self, rows):
        """Returns (written, dropped): rows that do not fit in `max_bytes` are dropped (newest first). A request-log row only fits while the
        spool is below REQUEST_SPOOL_SHARE of `max_bytes`: the rest is kept for the audit events."""
        lines = [(json.dumps(r, separators=(",", ":")) + "\n").encode("utf-8") for r in rows]
        request_max = int(self.max_bytes * REQUEST_SPOOL_SHARE)
        keep = []
        size = self.bytes
        for r, ln in zip(rows, lines, strict=True):
            if size + len(ln) > (request_max if is_request_row(r) else self.max_bytes):
                continue
            keep.append(ln)
            size += len(ln)
        if keep:
            if self.active is None or os.path.getsize(self.active) >= SEGMENT_BYTES:
                self.active = os.path.join(self.dir, f"audit-{int(time.time() * 1000):013d}-{os.getpid()}-{random.randrange(10**6):06d}.jsonl")
            fd = os.open(self.active, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, b"".join(keep))
                os.fsync(fd)
            finally:
                os.close(fd)
            self.rows += len(keep)
            self.bytes += sum(len(k) for k in keep)
        return len(keep), len(lines) - len(keep)

    def peek(self, max_rows):
        """(rows, token) of the next rows of the oldest segment. Unreadable lines (a torn write) are skipped. ([], None) when empty."""
        while True:
            segs = self.segments()
            if not segs:
                self.rows = self.bytes = 0
                return [], None
            path = segs[0]
            if path != self.read_path:
                self.read_path, self.read_off = path, 0
            try:
                with open(path, "rb") as f:
                    f.seek(self.read_off)
                    data = f.read(max_rows * 2048 + 65536)
            except OSError:
                data = b""
            end = data.rfind(b"\n") + 1
            lines = data[:end].split(b"\n")[:-1][:max_rows] if end else []
            consumed = sum(len(ln) + 1 for ln in lines)
            rows = []
            for ln in lines:
                try:
                    r = json.loads(ln)
                    if isinstance(r, dict):
                        rows.append(r)
                except ValueError:
                    log.warning("skipping an unreadable line in the audit spool")
            if lines:
                return rows, (path, self.read_off + consumed, len(lines), consumed)
            size = os.path.getsize(path) if os.path.exists(path) else 0
            if self.read_off >= size or path != self.active:
                # fully replayed, vanished, or only a torn last line of an earlier run is left: the segment is done
                if self.read_off < size:
                    log.warning("dropping a torn last line of the audit spool")
                self._unlink(path)
                continue
            return [], None

    def commit(self, token):
        """The rows returned by peek() are in the database: advance, and delete a segment that is used up."""
        path, new_off, n_lines, n_bytes = token
        self.read_off = new_off
        self.rows = max(0, self.rows - n_lines)
        self.bytes = max(0, self.bytes - n_bytes)
        try:
            if new_off >= os.path.getsize(path):
                self._unlink(path)
        except OSError:
            pass

    def _unlink(self, path):
        try:
            os.unlink(path)
        except OSError:
            pass
        if path == self.active:
            self.active = None
        if path == self.read_path:
            self.read_path, self.read_off = None, 0


# ---------------------------------------------------------------------- logger
class NullAudit:
    enabled = False
    request_log = False

    def emit(self, row, owner=""):
        pass

    async def start(self):
        pass

    async def close(self, timeout=0):
        pass

    def gauges(self):
        return {}


class AuditLogger:
    enabled = True

    def __init__(self, sink, spool_dir, metrics, *, buffer_max=10000, batch_rows=200, flush_interval_s=1.0, spool_max_bytes=100 * 1024 * 1024,
                 write_timeout_s=10.0, probe_interval_s=30.0, max_backoff_s=30.0, key_rate_per_min=0, request_log=False, request_rate_per_min=0):
        self.sink = sink
        self.metrics = metrics
        self.buffer = collections.deque()
        self.buffer_max = buffer_max
        self.batch_rows = batch_rows
        self.flush_interval_s = flush_interval_s
        self.write_timeout_s = write_timeout_s
        self.probe_interval_s = probe_interval_s
        self.max_backoff_s = max_backoff_s
        self.spool = Spool(spool_dir, spool_max_bytes)
        self.key_rate = key_rate_per_min              # audit rows the callers of one key file may produce per minute (0 = no limit)
        self._windows = {}                            # key file -> [start of its minute, rows in it]
        self.request_log = request_log                # the dispatcher also emits one row per finished request
        self.request_rate = request_rate_per_min      # request-log rows the callers of one key file may produce per minute (0 = no limit)
        self._request_windows = {}                    # the same for request-log rows: a budget of its own
        self.db_up = 0
        self.fails = 0
        self.next_attempt = 0.0
        self._rejected_log_at = -1e9
        self._rejected_skipped = 0
        self.task = None
        self._closing = False
        self._wake = asyncio.Event()
        self._full = asyncio.Event()
        m = self.metrics
        m.touch("dispatcher_audit_events_logged_total")
        m.touch("dispatcher_audit_events_spooled_total")
        m.touch("dispatcher_audit_events_rejected_total")
        m.touch("dispatcher_audit_events_rate_limited_total")
        for reason in ("buffer_full", "spool_full", "spool_error"):
            m.touch("dispatcher_audit_events_dropped_total", reason=reason)
        if request_log:
            m.touch("dispatcher_request_log_rate_limited_total")

    # ---- request path
    def _within_rate(self, owner, windows=None, limit=None):
        """At most `limit` rows per key file per minute (fixed window); the rest is only counted. The table is bounded. The limit is on the
        key file, never on the client id: that id is chosen by the caller (it could burn a victim's budget, or rotate to have none)."""
        windows = self._windows if windows is None else windows
        limit = self.key_rate if limit is None else limit
        now = time.monotonic()
        w = windows.get(owner)
        if w is None or now - w[0] >= 60.0:
            if len(windows) >= 20000:
                for k in [k for k, v in windows.items() if now - v[0] >= 60.0] or [next(iter(windows))]:
                    del windows[k]
            windows[owner] = [now, 1]
            return True
        if w[1] >= limit:
            return False
        w[1] += 1
        return True

    def emit(self, row, owner=""):
        """Never blocks, never raises. A full buffer drops the newest row (counted); the callers of a key file over its rate are counted only.
        A request-log row (`kind: request`) has a rate budget of its own and is refused earlier than an audit event when the buffer fills up."""
        try:
            if is_request_row(row):
                if self.request_rate and not self._within_rate(owner, self._request_windows, self.request_rate):
                    self.metrics.inc("dispatcher_request_log_rate_limited_total")
                    return
                if len(self.buffer) >= self.buffer_max * REQUEST_BUFFER_SHARE:
                    self.metrics.inc("dispatcher_audit_events_dropped_total", reason="buffer_full")
                    return
            elif self.key_rate and not self._within_rate(owner):
                self.metrics.inc("dispatcher_audit_events_rate_limited_total")
                return
            if len(self.buffer) >= self.buffer_max:
                self.metrics.inc("dispatcher_audit_events_dropped_total", reason="buffer_full")
                return
            self.buffer.append(row)
            self._wake.set()
            if len(self.buffer) >= self.batch_rows:
                self._full.set()
        except Exception:
            log.exception("audit emit failed")

    def gauges(self):
        return {"dispatcher_audit_events_spooled": [((), self.spool.rows)], "dispatcher_audit_db_up": [((), self.db_up)],
                "dispatcher_audit_buffer_length": [((), len(self.buffer))]}

    # ---- life cycle
    async def start(self):
        await asyncio.to_thread(self.spool.scan)
        if self.spool.rows:
            log.info("audit spool holds %d rows from an earlier run", self.spool.rows)
        self.task = asyncio.ensure_future(self._run())

    async def close(self, timeout=5.0):
        """Flush what is buffered (one attempt); whatever cannot be written goes to the spool. Never raises."""
        self._closing = True
        self._wake.set()
        self._full.set()
        task = self.task
        if task is not None and not task.done():
            await asyncio.wait({task}, timeout=timeout)       # does not raise the task's own errors
            if not task.done():
                task.cancel()                                 # a write that hangs: its rows are spooled on the way out
                await asyncio.gather(task, return_exceptions=True)
        rest = list(self.buffer)
        self.buffer.clear()
        if rest:
            await self._spool(rest)
        try:
            await asyncio.wait_for(self.sink.close(), 3)
        except Exception:
            pass

    # ---- writer task
    async def _guarded(self, coro):
        """Run a sink call with a hard time limit. A call that hangs (frozen server, lost network) is abandoned: the sink is told to kill its
        connection so the call ends, instead of waiting for a rollback that never comes."""
        task = asyncio.ensure_future(coro)
        task.add_done_callback(lambda t: t.cancelled() or t.exception())          # the error of an abandoned call is not interesting
        try:
            done, _ = await asyncio.wait({task}, timeout=self.write_timeout_s)
        except asyncio.CancelledError:
            self._abandon(task)
            raise
        if not done:
            self._abandon(task)
            await asyncio.wait({task}, timeout=2.0)
            raise asyncio.TimeoutError(f"no answer within {self.write_timeout_s:g} s")
        return task.result()

    def _abandon(self, task):
        abort = getattr(self.sink, "abort", None)
        if abort is not None:
            try:
                abort()
            except Exception:
                pass
        task.cancel()

    async def _run(self):
        try:
            await self._probe()
            while True:
                if self._closing:
                    if self.buffer:
                        await self._attempt(final=True)
                    return
                if not self.buffer and not self.spool.rows:
                    self._wake.clear()
                    try:
                        await asyncio.wait_for(self._wake.wait(), self.probe_interval_s)
                    except asyncio.TimeoutError:
                        await self._probe()
                    continue
                if self.buffer and len(self.buffer) < self.batch_rows:
                    try:
                        await asyncio.wait_for(self._full.wait(), self.flush_interval_s)
                    except asyncio.TimeoutError:
                        pass
                self._full.clear()
                now = time.monotonic()
                if now < self.next_attempt and not self._closing:
                    # the database is believed down: park new rows in the spool and sleep until the next try
                    if self.buffer:
                        await self._spool(self._take(len(self.buffer)))
                    self._wake.clear()
                    try:
                        await asyncio.wait_for(self._wake.wait(), min(self.next_attempt - now, self.flush_interval_s))
                    except asyncio.TimeoutError:
                        pass
                    continue
                await self._attempt()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("audit writer stopped unexpectedly")
            self.db_up = 0

    def _take(self, n):
        return [self.buffer.popleft() for _ in range(min(n, len(self.buffer)))]

    async def _attempt(self, final=False):
        rows = self._take(self.batch_rows)
        ok = True
        if rows and final and time.monotonic() < self.next_attempt:
            await self._spool(rows)                       # shutting down and the database is known to be down: do not wait for it
            return
        if rows:
            ok = await self._write(rows)
        if ok and not final and self.spool.rows:
            await self._replay()

    async def _write(self, rows):
        try:
            rejected = await self._guarded(self.sink.write_batch(rows))
        except asyncio.CancelledError:
            await self._spool(rows)                       # shutdown cut the write short: keep the rows
            raise
        except Exception as e:
            self._down(e)
            await self._spool(rows)
            return False
        self._up()
        self.metrics.inc("dispatcher_audit_events_logged_total", len(rows) - len(rejected))
        if rejected:
            self.metrics.inc("dispatcher_audit_events_rejected_total", len(rejected))
            self._log_rejected(len(rejected))
        return True

    def _log_rejected(self, n):
        """One error line per 30 s at most (a request_log table that is not there yet would refuse every request-log row)."""
        self._rejected_skipped += n
        now = time.monotonic()
        if now - self._rejected_log_at >= 30.0:
            log.error("the database refused %d audit rows for good (constraint or data error, or a request_log table that is missing or "
                      "not granted); dropped", self._rejected_skipped)
            self._rejected_log_at, self._rejected_skipped = now, 0

    async def _replay(self):
        rows, token = await asyncio.to_thread(self.spool.peek, self.batch_rows)
        if token is None:
            await asyncio.sleep(0.2)
            return
        if rows:
            try:
                rejected = await self._guarded(self.sink.write_batch(rows))
            except Exception as e:
                self._down(e)
                return
            self._up()
            self.metrics.inc("dispatcher_audit_events_logged_total", len(rows) - len(rejected))
            if rejected:
                self.metrics.inc("dispatcher_audit_events_rejected_total", len(rejected))
                self._log_rejected(len(rejected))
        await asyncio.to_thread(self.spool.commit, token)          # only now the rows leave the spool

    async def _spool(self, rows):
        try:
            written, dropped = await asyncio.to_thread(self.spool.append, rows)
        except Exception:
            log.exception("audit spool write failed")
            self.metrics.inc("dispatcher_audit_events_dropped_total", len(rows), reason="spool_error")
            return
        if written:
            self.metrics.inc("dispatcher_audit_events_spooled_total", written)
        if dropped:
            self.metrics.inc("dispatcher_audit_events_dropped_total", dropped, reason="spool_full")

    async def _probe(self):
        try:
            await self._guarded(self.sink.ping())
        except Exception as e:
            self._down(e)
            return
        self._up()

    def _up(self):
        if not self.db_up:
            log.info("audit database reachable")
        self.db_up = 1
        self.fails = 0
        self.next_attempt = 0.0

    def _down(self, exc):
        if self.db_up or self.fails == 0:
            log.warning("audit database not available (%s); events go to the spool", _brief(exc))
        self.db_up = 0
        self.fails += 1
        backoff = min(self.max_backoff_s, 2.0 ** min(self.fails, 6) / 2)
        self.next_attempt = time.monotonic() + backoff * (0.75 + random.random() / 2)


def _brief(exc):
    return f"{type(exc).__name__}: {str(exc).splitlines()[0][:120] if str(exc) else ''}"
