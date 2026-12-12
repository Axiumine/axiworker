#!/usr/bin/python3
"""LLM request dispatcher: a queue in front of llama-server models (`parallel` requests in flight per model, default 1).

    /usr/bin/python3 dispatcher.py /path/to/config.json [--check-config]

Standard library only (plus psycopg 3 for the optional audit log). See README.md for the design, the headers, the metrics and the limits.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import hashlib
import hmac
import json
import logging
import math
import os
import re
import signal
import socket
import sys
import time
import uuid
from types import SimpleNamespace

import timings
from audit import AuditLogger, NullAudit, PgSink, make_event, make_request_row, prepare_audit
from config import Config, ConfigError, load_config
from httpio import ClientGone, Conn, HttpError, UpstreamError
from metrics import DECODE_TPS_BUCKETS, PREFILL_TPS_BUCKETS, SERVICE_BUCKETS, TOTAL_BUCKETS, WAIT_BUCKETS, Metrics
from scheduler import CLASSES, Policy, QueueFull, QueueScheduler
from upstream import Upstream, read_key_file

log = logging.getLogger("dispatcher")

COMPLETION_PATHS = {"/v1/chat/completions": "/v1/chat/completions", "/chat/completions": "/v1/chat/completions",
                    "/v1/completions": "/v1/completions", "/completions": "/v1/completions"}
MIN_KEY_LEN = 16
MAX_UPSTREAM_RESPONSE = 32 * 1024 * 1024
# What llama-server answers (HTTP 400) when the prompt does not fit the context of a slot: the error type of recent builds, and the older message.
CONTEXT_EXCEEDED = re.compile(rb"exceed_context_size_error|exceeds the available context size")
CLIENT_ID_BAD = re.compile(r"[^A-Za-z0-9._:@/+=-]")
FORWARDED_OK = re.compile(r"[0-9A-Fa-f:.]{2,45}")
UUID_RE = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
TOKEN_FIELDS = ("max_tokens", "max_completion_tokens", "n_predict")      # how a caller limits the length of the answer
RECENT_ID_SECONDS = 3600          # a caller-chosen request id may not be used again for this long after it finished
RECENT_ID_MAX = 100_000
SLOT_FIELDS = {"id", "id_task", "n_ctx", "speculative", "is_processing"}      # what /slots may show of a slot (never text)
SLOT_SUB = ("params", "next_token")
SECRETISH_NAME = re.compile(r"prompt|text|grammar|stop|schema|template|content|message|bias|input|system", re.I)


def sanitize_slots(obj):
    """/slots of llama-server can carry the prompt of the request being processed: relay only numbers and flags of a fixed set of fields."""
    def scalar(v):
        return isinstance(v, (bool, int, float))
    if isinstance(obj, list):
        out = []
        for slot in obj[:64]:
            if not isinstance(slot, dict):
                continue
            d = {k: v for k, v in slot.items() if k in SLOT_FIELDS and scalar(v)}
            for sub in SLOT_SUB:
                v = slot.get(sub)
                if isinstance(v, dict):
                    d[sub] = {k: x for k, x in v.items() if isinstance(k, str) and scalar(x) and not SECRETISH_NAME.search(k)}
            out.append(d)
        return out
    if isinstance(obj, dict) and isinstance(obj.get("error"), dict) and isinstance(obj["error"].get("message"), str):
        return {"error": {"message": obj["error"]["message"][:200]}}
    return {}


def scrub_prompts(obj, depth=0):
    """Drop every field whose name mentions a prompt (the /props of older llama-server builds had `system_prompt`)."""
    if depth > 8:
        return None
    if isinstance(obj, dict):
        return {k: scrub_prompts(v, depth + 1) for k, v in obj.items() if not (isinstance(k, str) and "prompt" in k.lower())}
    if isinstance(obj, list):
        return [scrub_prompts(v, depth + 1) for v in obj[:256]]
    return obj


# ---------------------------------------------------------------------- client keys
class KeyStore:
    """Accepted bearer keys, read from key files (one key per line). Only SHA-256 digests are kept; nothing is ever logged.

    An empty, deleted or unreadable key file means zero keys from that file: emptying a file revokes its keys (SIGHUP, or the next failed
    login, re-reads the files). At start a problem is an error only when no key at all would be left, or a line is malformed."""

    def __init__(self, groups):
        self.groups = groups
        self.entries = []
        self.sigs = {}
        self.last_check = 0.0
        self.load(strict=True)

    @staticmethod
    def _sig(path):
        """What identifies the content of a key file (a digest: a rewrite within the same clock tick is seen too); None when it cannot be read."""
        try:
            with open(path, "rb") as f:
                return hashlib.sha256(f.read(1 << 20)).digest()
        except OSError:
            return None

    def load(self, strict=False):
        entries, sigs = [], {}
        for g in self.groups:
            sigs[g.path] = self._sig(g.path)
            try:
                with open(g.path, "r", encoding="utf-8") as f:
                    lines = f.read().splitlines()
                st = os.stat(g.path)
            except (OSError, UnicodeDecodeError) as e:
                log.error("key file %s cannot be read (%s): no keys from it", g.path, getattr(e, "strerror", None) or type(e).__name__)
                continue
            n = 0
            for i, line in enumerate(lines, 1):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if len(line) < MIN_KEY_LEN or re.search(r"\s", line):
                    msg = f"{g.path} line {i}: a key needs at least {MIN_KEY_LEN} characters and no spaces"
                    if strict:
                        raise ConfigError(msg)
                    log.error("%s (line ignored)", msg)
                    continue
                entries.append((hashlib.sha256(line.encode("utf-8")).digest(), g))
                n += 1
            if n == 0:
                log.warning("key file %s holds no key: every key from it is revoked", g.path)
            if st.st_mode & 0o007:
                log.warning("key file %s can be read by other users; chmod 600 it", g.path)
        if strict and not entries:
            raise ConfigError("the key files hold no usable key")
        if not entries:
            log.error("no key is valid any more: every request will be refused")
        self.entries, self.sigs = entries, sigs

    def check(self, token):
        """The key group of a valid key, else None."""
        digest = hashlib.sha256(token.encode("utf-8", "replace")).digest()
        found = None
        for d, g in self.entries:                   # no early exit: the time does not depend on which key matched
            if hmac.compare_digest(digest, d) and found is None:
                found = g
        return found

    def reload_if_changed(self, min_interval=5.0):
        now = time.monotonic()
        if now - self.last_check < min_interval:
            return
        self.last_check = now
        if all(self._sig(g.path) == self.sigs.get(g.path) for g in self.groups):
            return
        self.load(strict=False)
        log.info("key files reloaded")


# ---------------------------------------------------------------------- runtime state of a queue
class QueueRt:
    def __init__(self, cfg, app, loop):
        self.cfg = cfg
        self.name = cfg.name
        self.app = app
        self.upstream = Upstream(cfg.name, cfg.host, cfg.port, cfg.key_file, cfg.connect_timeout_s)
        c = app.cfg
        policy = Policy(max_queue=cfg.max_queue, class_max_queue=cfg.class_max_queue, class2_every=c.class2_every,
                        burst_max_requests=c.burst_max_requests, burst_max_seconds=c.burst_max_seconds,
                        burst_overdue_factor=c.burst_overdue_factor, burst_grace_s=c.burst_grace_s,
                        burst_follow_window_s=c.burst_follow_window_s,
                        initial_service_s=cfg.initial_service_s, parallel=cfg.parallel,
                        client_max_queue=cfg.client_max_queue, key_max_queue=cfg.key_max_queue)
        self.sched = QueueScheduler(cfg.name, policy, loop.time, loop.call_later, hook=self._hook)

    def _hook(self, event, **kw):
        m = self.app.metrics
        if event == "granted":
            m.observe("dispatcher_queue_wait_seconds", kw["wait_s"], WAIT_BUCKETS, queue=self.name, priority=str(kw["cls"]))
        elif event == "burst_continue":
            m.inc("dispatcher_burst_continued_total", queue=self.name)
        elif event == "burst_end":
            m.inc("dispatcher_burst_cut_total", queue=self.name, reason=kw["reason"])


# ---------------------------------------------------------------------- the server
class Dispatcher:
    def __init__(self, cfg: Config, audit_sink=None):
        self.cfg = cfg
        self.audit_sink = audit_sink              # tests plug a fake sink in; None = PostgreSQL from cfg.audit
        self.audit = NullAudit()
        self.host = socket.gethostname()
        self.active = {}                          # request id -> request context (waiting or running)
        self.recent_ids = collections.OrderedDict()   # caller-chosen request ids that finished lately -> finish time (monotonic)
        self.metrics = Metrics()
        self.keys = KeyStore(cfg.key_groups)
        self.queues = {}
        self.handlers = set()
        self.conns = {}                           # handler task -> Conn
        self.key_slots = {}                       # key file -> requests in flight (counted from the end of the headers to the end of the answer)
        self.server = None
        self.pollers = []
        self.stopping = False
        self.start_ts = time.time()
        self.auth_log_at = 0.0
        self.auth_log_skipped = 0

    # ------------------------------------------------------------------ lifecycle
    async def start(self):
        loop = asyncio.get_running_loop()
        for name, qc in self.cfg.queues.items():
            try:
                self.queues[name] = QueueRt(qc, self, loop)
            except OSError as e:
                raise ConfigError(f"cannot read the upstream key file of queue {name}: {e.strerror}") from None
        m = self.metrics
        for name in self.queues:
            for c in CLASSES:
                m.touch("dispatcher_requests_served_total", queue=name, priority=str(c))
            for reason in ("deadline", "deadline_running", "disconnected", "aborted", "cancelled", "cancelled_running", "shutdown"):
                m.touch("dispatcher_requests_dropped_total", queue=name, reason=reason)
            for reason in ("queue_full", "class_limit", "client_limit", "key_limit", "upstream_down"):
                m.touch("dispatcher_requests_rejected_total", queue=name, reason=reason)
            m.touch("dispatcher_max_tokens_clamped_total", queue=name)
            m.touch("dispatcher_n_clamped_total", queue=name)
            m.touch("dispatcher_burst_continued_total", queue=name)
            m.touch("dispatcher_context_exceeded_total", queue=name)
            m.touch("dispatcher_upstream_errors_total", queue=name, kind="bad_request")
            for counter in ("dispatcher_prompt_tokens_total", "dispatcher_prompt_cached_tokens_total", "dispatcher_completion_tokens_total",
                            "dispatcher_timings_missing_total"):
                m.touch(counter, queue=name)
        m.touch("dispatcher_auth_failures_total")
        m.touch("dispatcher_bad_requests_total")
        for r in ("accepted", "not_found"):
            m.touch("dispatcher_cancel_requests_total", result=r)
        for r in ("idle_limit", "connection_limit"):
            m.touch("dispatcher_connections_evicted_total", reason=r)
        for g in self.cfg.key_groups:
            m.touch("dispatcher_key_connection_limit_total", key=g.name)
        if len(self.cfg.key_groups) * self.cfg.max_connections_per_key >= self.cfg.max_connections:
            log.warning("%d key files x max_connections_per_key %d reach max_connections %d: authenticated requests alone could fill the server",
                        len(self.cfg.key_groups), self.cfg.max_connections_per_key, self.cfg.max_connections)
        a = self.cfg.audit
        if a.request_log and not a.enabled:
            log.warning("audit.request_log is on but audit.enabled is off: no request log is written (the speed metrics still work)")
        if a.enabled:
            sink = self.audit_sink
            if sink is None:
                try:
                    sink = PgSink(a, prepare_audit(a))
                except RuntimeError as e:
                    raise ConfigError(str(e)) from None
            self.audit = AuditLogger(sink, a.spool, m, buffer_max=a.buffer_max, batch_rows=a.batch_rows, flush_interval_s=a.flush_interval_s,
                                     spool_max_bytes=a.spool_max_bytes, write_timeout_s=a.write_timeout_s, probe_interval_s=a.probe_interval_s, max_backoff_s=a.max_backoff_s,
                                     key_rate_per_min=a.key_rate_per_min, request_log=a.request_log, request_rate_per_min=a.request_log_rate_per_min)
            await self.audit.start()
        self.server = await asyncio.start_server(self._on_connect, self.cfg.host, self.cfg.port, limit=1 << 16, backlog=256)
        for q in self.queues.values():
            self.pollers.append(asyncio.ensure_future(q.upstream.run(self.cfg.poll_interval_s)))
        log.info("listening on %s:%d, queues: %s", self.cfg.host, self.cfg.port,
                 ", ".join(f"{n}->{q.cfg.host}:{q.cfg.port}" for n, q in self.queues.items()))

    async def stop(self):
        self.stopping = True
        if self.server is not None:
            self.server.close()
        for p in self.pollers:
            p.cancel()
        for q in self.queues.values():
            q.sched.close()                       # waiting requests get 503 and Retry-After
        for t, c in list(self.conns.items()):
            if not c.busy:
                t.cancel()                        # idle keep-alive connections end now
        deadline = time.monotonic() + self.cfg.shutdown_grace_s
        while self.handlers and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        for t in list(self.handlers):
            t.cancel()
        if self.handlers:
            await asyncio.gather(*self.handlers, return_exceptions=True)
        await asyncio.gather(*self.pollers, return_exceptions=True)
        await self.audit.close()                  # flush the audit buffer; what cannot be written is spooled
        if self.server is not None:
            try:
                await asyncio.wait_for(self.server.wait_closed(), 2)
            except asyncio.TimeoutError:
                pass

    def reload_keys(self):
        try:
            self.keys.load(strict=False)
            for q in self.queues.values():
                q.upstream.reload_key()
            log.info("key files reloaded")
        except (ConfigError, OSError) as e:
            log.error("key reload failed, keeping the old keys: %s", e)

    # ------------------------------------------------------------------ connections
    def _make_room(self, task):
        """Called for every new connection. Connections that are not in the middle of a request are evicted, oldest first, when there are
        more than `max_idle_connections` of them or the server is full: silent sockets cannot starve real callers. False = no room."""
        lim = self.cfg
        idle = sorted(((c.last_active, id(t), t, c) for t, c in self.conns.items() if not c.busy and t is not task), key=lambda x: x[:2])
        evict = []
        if len(idle) >= lim.max_idle_connections:
            evict = [(t, "idle_limit") for _, _, t, _ in idle[: len(idle) - lim.max_idle_connections + 1]]
        over = len(self.handlers) - len(evict) - lim.max_connections
        if over > 0:
            rest = idle[len(evict): len(evict) + over]
            evict += [(t, "connection_limit") for _, _, t, _ in rest]
        for t, reason in evict:
            t.cancel()
            self.metrics.inc("dispatcher_connections_evicted_total", reason=reason)
        return len(self.handlers) - len(evict) <= lim.max_connections

    async def _on_connect(self, reader, writer):
        task = asyncio.current_task()
        self.handlers.add(task)
        conn = Conn(reader, writer, self.cfg.limits)
        self.conns[task] = conn
        conn.status_hook = lambda s: self.metrics.inc("dispatcher_responses_total", code=str(s))
        try:
            if not self._make_room(task):
                await conn.send_error(503, "too many connections", {"Retry-After": "2"}, keep_alive=False)
                return
            await self._serve(conn)
        except (ClientGone, ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("unexpected error on a connection")
        finally:
            self.handlers.discard(task)
            self.conns.pop(task, None)
            self._release(conn)
            await conn.close()

    async def _serve(self, conn):
        while True:
            conn.request_id = None                      # no id of an earlier request on this connection may leak into this one's answers
            conn.last_active = asyncio.get_running_loop().time()
            try:
                req = await conn.read_request(lambda m, p, h: self._precheck(conn, m, p, h))
            except HttpError as e:
                conn.close_after = True
                if e.status == 400:
                    self.metrics.inc("dispatcher_bad_requests_total")
                await conn.send_error(e.status, e.message, e.headers, e.etype, keep_alive=False)
                return
            if req is None:
                return
            conn.busy = True
            conn.sent_head = False
            try:
                await self._route(conn, req)
            except HttpError as e:
                if e.close:
                    conn.close_after = True
                if e.status == 400:
                    self.metrics.inc("dispatcher_bad_requests_total")
                await conn.send_error(e.status, e.message, e.headers, e.etype)
            except (ClientGone, ConnectionError, OSError, asyncio.CancelledError):
                raise
            except Exception:
                log.exception("unexpected error while handling a request")
                conn.close_after = True
                if not conn.sent_head:                              # the caller gets an answer, not a closed connection
                    await conn.send_error(500, "internal error", keep_alive=False)
            finally:
                conn.busy = False
                self._release(conn)
                conn.last_active = asyncio.get_running_loop().time()
            await conn.stop_watch()
            if self.stopping or conn.close_after or not req.keep_alive or conn.eof.is_set() or conn.writer.is_closing():
                return

    # ------------------------------------------------------------------ routing
    async def _route(self, conn, req):
        path = req.path
        if path in ("/health", "/v1/health"):
            self._method(req, "GET")
            return await self._h_health(conn)
        group = req.pre
        if path in COMPLETION_PATHS:
            self._method(req, "POST")
            return await self._h_completion(conn, req, group, COMPLETION_PATHS[path])
        if path.startswith("/v1/requests/"):
            self._method(req, "DELETE")
            return await self._h_cancel(group, conn, path[len("/v1/requests/"):][:100])
        self._method(req, "GET")
        if path in ("/v1/models", "/models"):
            return await self._json(conn, 200, self._models_doc())
        if path == "/props":
            return await self._h_cached(conn, req, "props")
        if path == "/slots":
            return await self._h_cached(conn, req, "slots")
        if path == "/metrics":
            return await conn.send(200, self._render_metrics().encode("utf-8"), "text/plain; version=0.0.4; charset=utf-8")
        raise HttpError(404, f"no such endpoint: {path[:100]}", etype="not_found_error")

    @staticmethod
    def _method(req, allowed):
        if req.method != allowed:
            raise HttpError(405, f"use {allowed} on {req.path[:100]}", {"Allow": allowed})

    async def _json(self, conn, status, obj, headers=None):
        await conn.send(status, json.dumps(obj, ensure_ascii=True, separators=(",", ":")).encode("ascii"), headers=headers)

    # ------------------------------------------------------------------ auth, identity, priority
    def _precheck(self, conn, method, path, headers):
        """Runs before the request body is read: everything except /health needs a valid key. A POST of an authenticated caller is charged
        to its key file's in-flight allowance from here until its answer is sent (reading the body, waiting in a queue, running)."""
        if path in ("/health", "/v1/health"):
            return None
        group = self._authenticate(conn, headers)
        if method == "POST":
            self._charge(conn, group)
        return group

    def _charge(self, conn, group):
        """One connection slot per request in flight, at most `max_connections_per_key` per key file: a key that floods (a CI runner with a
        queue of its own) cannot take the connections the Claude sessions need. Cancels (DELETE) and the cached GETs are not charged:
        they answer at once and a flooded key must still be able to cancel."""
        n = self.key_slots.get(group.path, 0)
        if n >= self.cfg.max_connections_per_key:
            self.metrics.inc("dispatcher_key_connection_limit_total", key=group.name)
            raise HttpError(429, "too many requests of this key are in flight, retry later", {"Retry-After": "2"})
        self.key_slots[group.path] = n + 1
        conn.slot = group.path

    def _release(self, conn):
        path, conn.slot = conn.slot, None
        if path is None:
            return
        n = self.key_slots.get(path, 0) - 1
        if n > 0:
            self.key_slots[path] = n
        else:
            self.key_slots.pop(path, None)

    def _authenticate(self, conn, headers):
        h = headers.get("authorization", "")
        m = re.fullmatch(r"(?i)bearer[ \t]+(\S+)", h.strip())
        group = self.keys.check(m.group(1)) if m else None
        if group is None:
            self.keys.reload_if_changed()                 # a key added since the last start works without a restart
            group = self.keys.check(m.group(1)) if m else None
        if group is None:
            self.metrics.inc("dispatcher_auth_failures_total")
            now = time.monotonic()
            if now - self.auth_log_at > 10:
                log.warning("refused a request without a valid key from %s (%d more since the last line)", conn.peer_ip, self.auth_log_skipped)
                self.auth_log_at, self.auth_log_skipped = now, 0
            else:
                self.auth_log_skipped += 1
            raise HttpError(401, "missing or invalid API key", {"WWW-Authenticate": 'Bearer realm="dispatcher"'}, etype="authentication_error")
        return group

    def _client_id(self, conn, req):
        raw = req.headers.get("x-client-id", "").strip()
        if raw:
            cid = CLIENT_ID_BAD.sub("_", raw)[:64]
            if cid:
                return cid
        ip = conn.peer_ip
        if ip in self.cfg.trusted_proxies:
            fwd = req.headers.get("x-forwarded-for", "").split(",")[-1].strip()
            if fwd and FORWARDED_OK.fullmatch(fwd):
                ip = fwd
        return "ip:" + ip

    def _priority(self, req, cid, group):
        h = req.headers.get("x-priority")
        if h is not None:
            if h.strip() not in ("1", "2", "3"):
                raise HttpError(400, "X-Priority must be 1, 2 or 3")
            p = int(h)
        else:
            p = self.cfg.default_class
            for prefix, c in self.cfg.client_prefix:
                if cid.startswith(prefix):
                    p = c
                    break
        return max(p, group.best_priority)          # a key never buys a better class than its group allows

    def _deadline(self, req, cls):
        h = req.headers.get("x-deadline-s")
        if h is None:
            return min(self.cfg.deadline_s[cls], self.cfg.max_deadline_s)
        try:
            v = float(h)
        except ValueError:
            v = float("nan")
        if not math.isfinite(v) or v <= 0:
            raise HttpError(400, "X-Deadline-S must be a positive number of seconds")
        return min(max(v, 0.01), self.cfg.max_deadline_s)

    # ------------------------------------------------------------------ informational endpoints (never queued)
    def _models_doc(self):
        data = [{"id": alias, "object": "model", "created": int(self.start_ts), "owned_by": "dispatcher", "queue": q.name}
                for q in self.queues.values() for alias in q.cfg.models]
        return {"object": "list", "data": data}

    async def _h_health(self, conn):
        qs = {}
        for name, q in self.queues.items():
            qs[name] = {"upstream": q.upstream.health, "queued": q.sched.queued(), "in_flight": q.sched.in_flight_count(), "parallel": q.cfg.parallel}
        ok = sum(1 for v in qs.values() if v["upstream"] in ("ok", "unknown"))
        status = "ok" if ok == len(qs) else ("degraded" if ok else "error")
        await self._json(conn, 503 if status == "error" else 200, {"status": status, "queues": qs})

    def _info_queue(self, req):
        sel = (req.query.get("model") or req.query.get("queue") or [None])[0]
        if sel is None:
            name = self.cfg.default_queue or next(iter(self.queues))
        else:
            name = self.cfg.alias_map.get(sel) or next((n for n in self.queues if n.lower() == sel.lower()), None)
            if name is None:
                raise HttpError(404, "unknown model or queue", etype="not_found_error")
        return self.queues[name]

    async def _h_cached(self, conn, req, what):
        q = self._info_queue(req)
        entry = q.upstream.cached(what)
        if entry is None:
            raise HttpError(503, f"{what} of queue {q.name} not known yet (the upstream has not answered)", {"Retry-After": "2"})
        status, obj, age = entry
        if what == "slots":
            obj = sanitize_slots(obj)
        elif what == "props" and isinstance(obj, dict):
            obj = scrub_prompts(obj)
            obj["dispatcher"] = {"queue": q.name, "models": q.cfg.models, "upstream": q.upstream.health}
        await self._json(conn, status, obj, {"X-Dispatcher-Queue": q.name, "X-Dispatcher-Cache-Age-S": f"{age:.1f}"})

    def _render_metrics(self):
        g = {}
        now_gauges = {k: [] for k in ("dispatcher_queue_length", "dispatcher_queue_oldest_wait_seconds", "dispatcher_in_flight",
                                      "dispatcher_service_estimate_seconds", "dispatcher_upstream_up", "dispatcher_queue_parallel")}
        for name, q in self.queues.items():
            s = q.sched
            for c in CLASSES:
                lab = (("queue", name), ("priority", str(c)))
                now_gauges["dispatcher_queue_length"].append((lab, s.queued(c)))
                now_gauges["dispatcher_queue_oldest_wait_seconds"].append((lab, s.oldest_wait(c)))
            now_gauges["dispatcher_in_flight"].append(((("queue", name),), s.in_flight_count()))
            now_gauges["dispatcher_queue_parallel"].append(((("queue", name),), q.cfg.parallel))
            now_gauges["dispatcher_service_estimate_seconds"].append(((("queue", name),), s.service_estimate()))
            now_gauges["dispatcher_upstream_up"].append(((("queue", name),), 1 if q.upstream.health == "ok" else 0))
        g.update(now_gauges)
        g.update(self.audit.gauges())
        g["dispatcher_connections"] = [((), len(self.handlers))]
        g["dispatcher_start_time_seconds"] = [((), int(self.start_ts))]
        return self.metrics.render(g)

    # ------------------------------------------------------------------ completions (queued)
    def _request_id(self, req):
        """(id, chosen by the caller). The caller may send its own UUID; the id is also the capability to cancel the request. An id that is
        in flight, or finished within the last hour, is refused (409): a reused id would be swallowed by the unique audit row."""
        h = req.headers.get("x-request-id")
        if h is None:
            return str(uuid.uuid4()), False
        h = h.strip()
        if not UUID_RE.fullmatch(h):
            raise HttpError(400, "X-Request-Id must be a UUID like 123e4567-e89b-42d3-a456-426614174000")
        rid = h.lower()
        now = time.monotonic()
        while self.recent_ids:
            oldest, at = next(iter(self.recent_ids.items()))
            if now - at < RECENT_ID_SECONDS and len(self.recent_ids) <= RECENT_ID_MAX:
                break
            del self.recent_ids[oldest]
        if rid in self.active or rid in self.recent_ids:
            raise HttpError(409, "X-Request-Id was already used (a request id may be used once)")
        return rid, True

    @staticmethod
    def _limit_tokens(j, cap):
        """Clamp the answer length a request asks for to `cap`; a request that asks for none gets `cap`. Returns (changed, clamped)."""
        changed = clamped = False
        present = False
        for k in TOKEN_FIELDS:
            if k not in j:
                continue
            v = j[k]
            if v is None:
                del j[k]
                changed = True
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise HttpError(400, f"{k} must be a number")
            present = True
            if not 1 <= v <= cap:                       # also -1 and 0 (unlimited in llama.cpp), NaN and infinity
                j[k] = cap
                changed = clamped = True
        if not present:
            j["max_tokens"] = cap
            changed = True
        return changed, clamped

    async def _h_completion(self, conn, req, group, upstream_path):
        media = req.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media != "application/json":
            raise HttpError(415, "Content-Type must be application/json")
        rid, chosen = self._request_id(req)
        conn.request_id = rid                              # every answer to this request, errors included, carries X-Request-Id
        try:
            j = json.loads(req.body.decode("utf-8"))
        except (ValueError, RecursionError):               # also invalid UTF-8 and absurdly deep nesting
            raise HttpError(400, "the request body is not valid JSON") from None
        if not isinstance(j, dict):
            raise HttpError(400, "the request body must be a JSON object")
        model = j.get("model")
        if model is None or model == "":
            qname = self.cfg.default_queue
            if qname is None:
                raise HttpError(400, "the model field is required")
        elif not isinstance(model, str):
            raise HttpError(400, "the model field must be a string")
        else:
            qname = self.cfg.alias_map.get(model)
            if qname is None:
                raise HttpError(404, f"model not found: {model[:100]}", etype="not_found_error")
        q = self.queues[qname]
        cid = self._client_id(conn, req)
        cls = self._priority(req, cid, group)
        deadline_s = self._deadline(req, cls)
        label = self.metrics.client_label(cid)
        body = req.body
        changed, clamped = self._limit_tokens(j, q.cfg.max_tokens)
        if "n" in j and not (type(j["n"]) is int and j["n"] == 1):       # n answers cost n times the slot (and the answer is relayed as one)
            j["n"] = 1
            changed = n_clamped = True
        else:
            n_clamped = False
        if q.cfg.upstream_model is not None and model != q.cfg.upstream_model:
            j["model"] = q.cfg.upstream_model
            changed = True
        stream = j.get("stream") is True
        if changed:
            try:
                body = json.dumps(j, ensure_ascii=True, separators=(",", ":")).encode("ascii")
            except (ValueError, RecursionError):
                raise HttpError(400, "the request body is not valid JSON") from None
        del j                                              # a parsed body is many times its size: nothing but the bytes waits in the queue
        req.body = b""
        if clamped:
            self.metrics.inc("dispatcher_max_tokens_clamped_total", queue=q.name)
        if n_clamped:
            self.metrics.inc("dispatcher_n_clamped_total", queue=q.name)
        if self.stopping:
            raise HttpError(503, "the dispatcher is shutting down", {"Retry-After": "5"})
        if q.upstream.dead:
            self._rejected(q, label, "upstream_down")
            raise HttpError(503, f"the {q.name} model server is not answering", {"Retry-After": "5"})
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        try:
            ticket = q.sched.submit(cid, cls, deadline_s, lambda r: fut.done() or fut.set_result(r), owner=group.path)
        except QueueFull as e:
            self._rejected(q, label, e.reason)
            status = 503 if e.reason == "shutdown" else 429
            what = {"client_limit": f"too many requests of this client are waiting in queue {q.name}",
                    "key_limit": f"too many requests of this key are waiting in queue {q.name}"}.get(e.reason, f"queue {q.name} is full")
            raise HttpError(status, f"{what}, retry later" if status == 429 else "the dispatcher is shutting down",
                            {"Retry-After": str(e.retry_after)}) from None
        wall = time.time()
        ctx = SimpleNamespace(q=q, cid=cid, label=label, cls=cls, stream=stream, path=upstream_path, rid=rid, ticket=ticket,
                              owner=group.path, cancel_fut=loop.create_future(), stage="queued", model=model if model else q.cfg.models[0],
                              enq_wall=wall, deadline_wall=wall + deadline_s, tokens=0, upstream_done=False,
                              wait_s=0.0, status=None, outcome="error", t0=loop.time(), tail=None, sent_status=None)
        self.active[rid] = ctx
        conn.start_watch()
        try:
            res = await self._wait_grant(conn, fut, ctx)
            if res == "disconnected":
                ctx.outcome = "dropped:disconnected"
                self._audit(ctx, "client_disconnected", "queued", detail="caller closed the connection while waiting")
            elif res == "expired":
                ctx.outcome = "dropped:deadline"
                status = ctx.sent_status = await self._try_error(conn, 504, f"deadline of {deadline_s:g} s passed while waiting in queue {q.name}", {"Retry-After": "1"}, "timeout")
                self._audit(ctx, "deadline_expired", "queued", status, f"deadline {deadline_s:g} s passed in the queue")
            elif res == "cancelled":
                ctx.outcome = "dropped:cancelled"
                status = ctx.sent_status = await self._try_error(conn, 499, "request cancelled by the caller")
                self._audit(ctx, "cancel_requested", "queued", status, "DELETE /v1/requests")
            elif res == "shutdown":
                ctx.outcome = "dropped:shutdown"
                ctx.sent_status = await self._try_error(conn, 503, "the dispatcher is shutting down", {"Retry-After": "5"})
            else:
                ctx.wait_s = ticket.wait_s
                ctx.stage = "running"
                ctx.outcome = await self._run(conn, ctx, body)
        except ClientGone:
            conn.close_after = True
            if ctx.stage == "running":
                ctx.outcome = "dropped:aborted"
                self._audit(ctx, "client_disconnected", "running", detail="the caller stopped reading or closed the connection")
                if not ctx.upstream_done:
                    self._audit(ctx, "upstream_aborted", "running", detail="caller gone")
            else:
                ctx.outcome = "dropped:disconnected"
                self._audit(ctx, "client_disconnected", "queued", detail="caller closed the connection")
        finally:
            self.active.pop(rid, None)
            if chosen:
                self.recent_ids[rid] = time.monotonic()
            ok = ctx.outcome == "served" and ctx.status is not None and 200 <= ctx.status < 300
            service_s = q.sched.finish(ticket, ok=ok)
            self._record(ctx, service_s)

    async def _try_error(self, conn, status, message, headers=None, etype=None):
        """Send an error answer; the status that reached the caller, or None when the caller is gone."""
        try:
            await conn.send_error(status, message, headers, etype)
            return status
        except ClientGone:
            conn.close_after = True
            return None

    async def _wait_grant(self, conn, fut, ctx):
        eof = asyncio.ensure_future(conn.eof.wait())
        try:
            await asyncio.wait({fut, eof, ctx.cancel_fut}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            eof.cancel()
        if ctx.cancel_fut.done():
            return "cancelled"
        if conn.eof.is_set():
            conn.close_after = True
            return "disconnected"
        return fut.result()

    async def _run(self, conn, ctx, body):
        """Hold the slot while the upstream answers. The upstream request is aborted when the caller hangs up, cancels it, or the deadline
        (counted from arrival, queue wait included) passes."""
        loop = asyncio.get_running_loop()
        task = asyncio.ensure_future(self._proxy(conn, ctx, body))
        eof = asyncio.ensure_future(conn.eof.wait())
        try:
            remaining = max(0.0, ctx.ticket.deadline_at - loop.time())
            done, _ = await asyncio.wait({task, eof, ctx.cancel_fut}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return task.result()
            if ctx.cancel_fut.done():
                reason = "cancelled_running"
            elif eof in done:
                reason = "aborted"
            else:
                reason = "deadline_running"
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)        # closes the upstream connection: llama-server stops generating
            return await self._interrupted(conn, ctx, reason)
        finally:
            eof.cancel()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _interrupted(self, conn, ctx, reason):
        status = None
        if reason == "aborted":
            conn.close_after = True
            self._audit(ctx, "client_disconnected", "running", detail="caller closed the connection while the model worked")
        else:
            if conn.sent_head:                                        # a stream was already started: its status stays, the connection is cut
                conn.abort()
                status = ctx.status
            elif reason == "deadline_running":
                status = await self._try_error(conn, 504, "the deadline passed while the model was working; the request was aborted", {"Retry-After": "1"}, "timeout")
            else:
                status = await self._try_error(conn, 499, "request cancelled by the caller")
            ctx.sent_status = status
            if reason == "deadline_running":
                self._audit(ctx, "deadline_expired", "running", status, "deadline passed while the model worked")
            else:
                self._audit(ctx, "cancel_requested", "running", status, "DELETE /v1/requests")
        if not ctx.upstream_done:
            self._audit(ctx, "upstream_aborted", "running", status,
                        {"deadline_running": "model request closed: deadline", "cancelled_running": "model request closed: cancel",
                         "aborted": "model request closed: caller gone"}[reason])
        return "dropped:" + reason

    async def _proxy(self, conn, ctx, body):
        q = ctx.q
        info = {"X-Dispatcher-Queue": q.name, "X-Dispatcher-Priority": ctx.cls, "X-Dispatcher-Wait-Ms": int(ctx.wait_s * 1000)}
        try:
            async with asyncio.timeout(q.cfg.upstream_timeout_s):
                resp = await q.upstream.client.request("POST", ctx.path, body)
                try:
                    ctx.status = resp.status
                    if resp.status == 200 and resp.is_event_stream:
                        # Streamed answers are passed through piece by piece and never touched.
                        await conn.start_stream(200, resp.content_type, {**info, "X-Accel-Buffering": "no"})
                        tail = bytearray()                              # the end of the stream: the last chunk carries `timings` (numbers only, see timings.py)
                        async for piece in resp.iter_body():
                            ctx.tokens += piece.count(b"data: {")      # one event is about one token
                            await conn.write_stream(piece)              # the caller first, the bookkeeping after
                            tail += piece
                            if len(tail) > 2 * timings.TAIL_BYTES:
                                del tail[:-timings.TAIL_BYTES]
                        ctx.upstream_done = True
                        ctx.tail = bytes(tail[-timings.TAIL_BYTES:])
                        await conn.end_stream()
                        return "served"
                    data = await resp.read_all(MAX_UPSTREAM_RESPONSE)
                    ctx.upstream_done = True
                    if resp.status == 200:
                        ctx.tail = data[-timings.TAIL_BYTES:]       # `timings` and `usage` are at the end of the answer; read in _record, after delivery
                    ctype = resp.content_type or "application/json"
                    retry = resp.headers.get("retry-after")
                finally:
                    resp.close()
            status = ctx.status
            if status in (401, 403):
                log.error("queue %s: the upstream rejected the dispatcher's key (HTTP %d)", q.name, status)
                self.metrics.inc("dispatcher_upstream_errors_total", queue=q.name, kind="auth")
                ctx.status = 502
                await conn.send_error(502, f"the {q.name} model server rejected the dispatcher's key", {**info, "Retry-After": "30"})
                return "upstream_error"
            if status >= 500:
                self.metrics.inc("dispatcher_upstream_errors_total", queue=q.name, kind="http_5xx")
            elif status == 400:                                 # every 400 of the model is counted once: the context size, or any other reason
                if CONTEXT_EXCEEDED.search(data):
                    self.metrics.inc("dispatcher_context_exceeded_total", queue=q.name)   # only a count: the body is relayed as it is and never kept
                else:
                    self.metrics.inc("dispatcher_upstream_errors_total", queue=q.name, kind="bad_request")
            if not (retry and re.fullmatch(r"[0-9]{1,6}", retry)):
                retry = "5" if status in (429, 503) else None
            if retry:
                info["Retry-After"] = retry
            await conn.send(status, data, ctype, info)
            return "upstream_error" if status >= 500 else "served"
        except ClientGone:
            raise
        except UpstreamError as e:
            return await self._upstream_failed(conn, ctx, info, e.kind, str(e))
        except TimeoutError:
            return await self._upstream_failed(conn, ctx, info, "timeout", f"the {q.name} model server did not finish within {q.cfg.upstream_timeout_s:g} s")

    async def _upstream_failed(self, conn, ctx, info, kind, message):
        q = ctx.q
        log.warning("queue %s: upstream failure (%s): %s", q.name, kind, message)
        self.metrics.inc("dispatcher_upstream_errors_total", queue=q.name, kind=kind)
        if conn.sent_head:
            conn.abort()                                   # a streamed answer was cut: let the caller see the error
            ctx.status = ctx.status or 502
        else:
            ctx.status = 504 if kind == "timeout" else 502
            await conn.send_error(ctx.status, message, {**info, "Retry-After": "5"})
        return "upstream_error"

    # ------------------------------------------------------------------ cancel API and the caller's own requests
    async def _h_cancel(self, group, conn, rid_text):
        """DELETE /v1/requests/<id>: cancel a waiting or running request. The request id is the capability: whoever knows it may cancel, but
        only with a key of the key file that made the request. Unknown, foreign and finished ids all answer the same 404."""
        rid = rid_text.lower() if UUID_RE.fullmatch(rid_text) else None
        ctx = self.active.get(rid) if rid else None
        if ctx is None or ctx.owner != group.path:
            self.metrics.inc("dispatcher_cancel_requests_total", result="not_found")
            raise HttpError(404, "no such request", etype="not_found_error")
        if not ctx.cancel_fut.done():
            ctx.cancel_fut.set_result("cancel")
        self.metrics.inc("dispatcher_cancel_requests_total", result="accepted")
        await self._json(conn, 200, {"id": rid, "cancelled": True, "stage": ctx.stage})

    # ------------------------------------------------------------------ audit rows
    def _audit(self, ctx, event, stage, http_status=None, detail=None):
        """One audit row (metadata only). Never blocks: the logger buffers it."""
        if not self.audit.enabled:
            return
        t = ctx.ticket
        now = asyncio.get_running_loop().time()
        waited = t.wait_s if t.wait_s is not None else now - t.enq_at
        ran = now - t.started_at if stage == "running" and t.started_at is not None else None
        self.audit.emit(owner=ctx.owner, row=make_event(
            event, stage, ctx.rid, ctx.cid, ctx.q.name, model=ctx.model, priority=ctx.cls, enqueued_at=ctx.enq_wall, deadline_at=ctx.deadline_wall,
            waited_ms=waited * 1000, ran_ms=None if ran is None else ran * 1000, tokens_out=ctx.tokens if (stage == "running" and ctx.stream) else None,
            http_status=http_status, detail=detail, host=self.host))

    # ------------------------------------------------------------------ accounting
    def _rejected(self, q, label, reason):
        self.metrics.inc("dispatcher_requests_rejected_total", queue=q.name, reason=reason)
        self.metrics.inc("dispatcher_client_requests_total", queue=q.name, client=label, outcome="rejected")

    def _record(self, ctx, service_s):
        m, q = self.metrics, ctx.q
        outcome = ctx.outcome
        if outcome == "served":
            m.inc("dispatcher_requests_served_total", queue=q.name, priority=str(ctx.cls))
            m.inc("dispatcher_client_requests_total", queue=q.name, client=ctx.label, outcome="served")
        elif outcome.startswith("dropped:"):
            m.inc("dispatcher_requests_dropped_total", queue=q.name, reason=outcome[8:])
            m.inc("dispatcher_client_requests_total", queue=q.name, client=ctx.label, outcome="dropped")
        else:
            m.inc("dispatcher_client_requests_total", queue=q.name, client=ctx.label, outcome="error")
        if service_s is not None:
            m.observe("dispatcher_service_seconds", service_s, SERVICE_BUCKETS, queue=q.name)
            m.observe("dispatcher_request_total_seconds", (ctx.ticket.wait_s or 0.0) + service_s, TOTAL_BUCKETS, queue=q.name)
        numbers = None
        try:                                             # bookkeeping must never touch the request that is already answered
            numbers = self._speed(ctx)
        except Exception:
            log.exception("request speed accounting failed")
        try:
            self._log_request(ctx, service_s, numbers)
        except Exception:
            log.exception("request log row failed")
        log.info("queue=%s client=%s prio=%d wait=%.3fs service=%s status=%s outcome=%s stream=%d%s",
                 q.name, ctx.cid, ctx.cls, ctx.wait_s, f"{service_s:.3f}s" if service_s is not None else "-",
                 ctx.status or "-", outcome, ctx.stream, self._speed_text(numbers))

    def _speed(self, ctx):
        """Token counts and speeds of a finished answer: read from the end of the answer (timings.py, numbers only), counted in the metrics.
        None when the request did not end with a complete 200 answer. Runs after the caller has been answered."""
        tail, ctx.tail = ctx.tail, None
        if tail is None:
            return None
        m, q = self.metrics, ctx.q.name
        n = timings.extract(tail)
        if n["source"] != "timings":
            m.inc("dispatcher_timings_missing_total", queue=q)
        for field, counter in (("prompt_tokens", "dispatcher_prompt_tokens_total"), ("prompt_cached_tokens", "dispatcher_prompt_cached_tokens_total"),
                               ("completion_tokens", "dispatcher_completion_tokens_total")):
            if n[field]:
                m.inc(counter, n[field], queue=q)
        if n["prefill_tps"] is not None:
            m.observe("dispatcher_prefill_tokens_per_second", n["prefill_tps"], PREFILL_TPS_BUCKETS, queue=q)
        if n["decode_tps"] is not None:
            m.observe("dispatcher_decode_tokens_per_second", n["decode_tps"], DECODE_TPS_BUCKETS, queue=q)
        return n

    @staticmethod
    def _speed_text(n):
        if not n or n["source"] is None:
            return ""
        return " prompt_tokens=%s cached=%s completion_tokens=%s prefill_tps=%s decode_tps=%s" % (
            n["prompt_tokens"], n["prompt_cached_tokens"], n["completion_tokens"], n["prefill_tps"], n["decode_tps"])

    def _log_request(self, ctx, service_s, numbers):
        """One row of the per-request log (numbers and ids only). Never blocks: the audit logger buffers it."""
        if not (self.audit.enabled and self.audit.request_log):
            return
        t = ctx.ticket
        waited = t.wait_s if t.wait_s is not None else max(0.0, asyncio.get_running_loop().time() - t.enq_at)     # dropped in the queue: until it left
        status = ctx.sent_status
        if status is None and ctx.outcome in ("served", "upstream_error"):
            status = ctx.status
        if ctx.outcome == "served":
            outcome = "served" if status is not None and 200 <= status < 300 else "error"
        elif ctx.outcome.startswith("dropped:"):
            outcome = "dropped"
        else:
            outcome = "error"
        self.audit.emit(owner=ctx.owner, row=make_request_row(
            ctx.rid, ctx.cid, ctx.q.name, model=ctx.model, priority=ctx.cls, stream=ctx.stream, outcome=outcome, http_status=status,
            enqueued_at=ctx.enq_wall, waited_ms=waited * 1000, ran_ms=None if service_s is None else service_s * 1000, numbers=numbers,
            host=self.host))


# ---------------------------------------------------------------------- entry point
async def serve(cfg):
    d = Dispatcher(cfg)
    await d.start()
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    loop.add_signal_handler(signal.SIGINT, stop.set)
    loop.add_signal_handler(signal.SIGHUP, d.reload_keys)
    await stop.wait()
    log.info("shutting down")
    await d.stop()


def main(argv=None):
    ap = argparse.ArgumentParser(description="LLM request dispatcher (queue in front of llama-server models)")
    ap.add_argument("config", help="path of the JSON config file")
    ap.add_argument("--check-config", action="store_true", help="validate the config and the key files, then exit")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
        KeyStore(cfg.key_groups)
        if cfg.audit.enabled:
            prepare_audit(cfg.audit)
        for q in cfg.queues.values():
            if q.key_file:
                read_key_file(q.key_file)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"config error: cannot read a key file: {e.strerror}", file=sys.stderr)
        return 2
    logging.basicConfig(level=getattr(logging, cfg.log_level), format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    if args.check_config:
        print(f"config ok: {len(cfg.queues)} queues, {sum(len(q.models) for q in cfg.queues.values())} model names, listening on {cfg.host}:{cfg.port}")
        return 0
    try:
        asyncio.run(serve(cfg))
    except (ConfigError, OSError) as e:
        print(f"cannot start: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
