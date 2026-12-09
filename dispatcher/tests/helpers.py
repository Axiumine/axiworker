"""Test helpers: a tiny HTTP client (independent of the server code) and a harness that boots the dispatcher with two mock upstreams.

Ports used (all on 127.0.0.1): 18100 dispatcher, 18101 HEAVY mock, 18102 LIGHT mock, 18110 subprocess dispatcher, 18103 closed port.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import secrets
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from config import parse_config          # noqa: E402
from dispatcher import Dispatcher        # noqa: E402
from mock_upstream import MockUpstream   # noqa: E402

logging.getLogger("asyncio").setLevel(logging.ERROR)
logging.getLogger("dispatcher").setLevel(logging.CRITICAL)

DISP, HEAVY_PORT, LIGHT_PORT, CLOSED_PORT, SUBPROC_PORT = 18100, 18101, 18102, 18103, 18110


class Resp:
    def __init__(self, status, headers, body, elapsed):
        self.status, self.headers, self.body, self.elapsed = status, headers, body, elapsed

    def json(self):
        return json.loads(self.body)

    @property
    def content(self):
        return self.json()["choices"][0]["message"]["content"]


async def read_head(reader):
    head = await reader.readuntil(b"\r\n\r\n")
    lines = head[:-4].decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        headers[k.strip().lower()] = v.strip()
    return status, headers


async def read_chunk(reader):
    """Next decoded chunk of a chunked body, or None at the end."""
    size = int((await reader.readline()).split(b";")[0].strip() or b"0", 16)
    if size == 0:
        await reader.readline()
        return None
    data = await reader.readexactly(size)
    await reader.readexactly(2)
    return data


async def read_body(reader, headers):
    if "chunked" in headers.get("transfer-encoding", ""):
        out = b""
        while True:
            c = await read_chunk(reader)
            if c is None:
                return out
            out += c
    if "content-length" in headers:
        return await reader.readexactly(int(headers["content-length"]))
    return await reader.read()


def build_request(method, path, headers=None, body=b"", key=None, close=True):
    h = {"Host": "127.0.0.1"}
    if key:
        h["Authorization"] = "Bearer " + key
    if close:
        h["Connection"] = "close"
    if body:
        h["Content-Type"] = "application/json"
        h["Content-Length"] = str(len(body))
    h.update(headers or {})
    return (f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n").encode() + body


async def http(method, path, *, key=None, headers=None, body=b"", port=DISP, timeout=30):
    t0 = time.monotonic()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(build_request(method, path, headers, body, key))
        await writer.drain()
        status, hdrs = await asyncio.wait_for(read_head(reader), timeout)
        data = await asyncio.wait_for(read_body(reader, hdrs), timeout)
        return Resp(status, hdrs, data, time.monotonic() - t0)
    finally:
        writer.close()


def chat_body(model, text, stream=False, **extra):
    return json.dumps({"model": model, "messages": [{"role": "user", "content": text}], "stream": stream, **extra}).encode()


def text(tag, delay=None, mode=None):
    s = tag
    if delay is not None:
        s += f" [delay={delay}]"
    if mode:
        s += f" [mode={mode}]"
    return s


def sse_content(body):
    out = ""
    for line in body.decode().split("\n"):
        if line.startswith("data: ") and line != "data: [DONE]":
            out += json.loads(line[6:])["choices"][0]["delta"]["content"]
    return out


def deep_merge(a, b):
    out = copy.deepcopy(a)
    for k, v in (b or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


class FakeSink:
    """Stands in for PostgreSQL: keeps the rows (unique on request_id, event, stage like the real index) and can be told to fail, hang,
    lose the answer after committing, or refuse rows. Request-log rows (`kind: request`) are kept apart in `requests` (unique on request_id)."""

    def __init__(self):
        self.rows = []
        self.keys = set()
        self.requests = []
        self.request_keys = set()
        self.fail = False
        self.hang = False
        self.lose_answer = False            # commit, then raise (the logger cannot know the rows are in)
        self.refuse = lambda row: False
        self.calls = 0
        self.closed = False

    async def write_batch(self, rows):
        self.calls += 1
        if self.hang:
            await asyncio.Event().wait()
        if self.fail:
            raise ConnectionError("database down")
        rejected = []
        for r in rows:
            if self.refuse(r):
                rejected.append(r)
                continue
            if r.get("kind") == "request":
                if r["request_id"] not in self.request_keys:
                    self.request_keys.add(r["request_id"])
                    self.requests.append(r)
                continue
            k = (r["request_id"], r["event"], r["stage"])
            if k not in self.keys:
                self.keys.add(k)
                self.rows.append(r)
        if self.lose_answer:
            raise ConnectionError("connection lost after commit")
        return rejected

    async def ping(self):
        if self.fail or self.hang:
            raise ConnectionError("database down")

    async def close(self):
        self.closed = True

    def find_request(self, request_id=None, **eq):
        return [r for r in self.requests if (request_id is None or r["request_id"] == request_id) and all(r.get(k) == v for k, v in eq.items())]

    def find(self, event=None, stage=None, request_id=None):
        return [r for r in self.rows if (event is None or r["event"] == event) and (stage is None or r["stage"] == stage)
                and (request_id is None or r["request_id"] == request_id)]


class DispatcherTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dtest-", dir=os.environ.get("DISPATCHER_TEST_TMP") or None)
        self.key = secrets.token_hex(16)            # throwaway keys, generated per test, never printed
        self.key_job = secrets.token_hex(16)
        self.up_light = secrets.token_hex(16)
        self.up_heavy = secrets.token_hex(16)
        for name, val in (("claude.key", self.key), ("job.key", self.key_job), ("up-light.key", self.up_light), ("up-heavy.key", self.up_heavy)):
            p = os.path.join(self.tmp, name)
            with open(os.open(p, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
                f.write(val + "\n")
        self.light = MockUpstream(LIGHT_PORT, self.up_light, "light-mock")
        self.heavy = MockUpstream(HEAVY_PORT, self.up_heavy, "heavy-mock")
        self.app = None
        self.started = []

    async def asyncTearDown(self):
        if self.app is not None:
            await self.app.stop()
        for m in self.started:
            await m.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def base_config(self):
        p = lambda n: os.path.join(self.tmp, n)  # noqa: E731
        return {
            "listen": {"host": "127.0.0.1", "port": DISP},
            "auth": {"key_files": [{"path": p("claude.key"), "name": "claude", "best_priority": 1},
                                   {"path": p("job.key"), "name": "job", "best_priority": 2}]},
            "queues": {
                "LIGHT": {"upstream": f"http://127.0.0.1:{LIGHT_PORT}", "upstream_key_file": p("up-light.key"),
                          "models": ["light", "bonsai"], "initial_service_s": 0.1, "upstream_timeout_s": 20},
                "HEAVY": {"upstream": f"http://127.0.0.1:{HEAVY_PORT}", "upstream_key_file": p("up-heavy.key"),
                           "models": ["heavy", "heavy-model"], "upstream_model": None,
                           "initial_service_s": 0.1, "upstream_timeout_s": 20},
            },
            "default_queue": "LIGHT",
            "priority": {"client_prefix": {"job:": 2, "batch:": 3}},
            "burst": {"max_requests": 4, "max_seconds": 10, "overdue_factor": 2.0, "grace_s": 0},
            "limits": {"header_timeout_s": 2, "body_timeout_s": 5, "write_timeout_s": 5, "keepalive_timeout_s": 5},
            "poll_interval_s": 0.2,
            "shutdown_grace_s": 3,
        }

    async def boot(self, overrides=None, light=True, heavy=True, light_delay=0.1, heavy_delay=0.1, wait_ready=True, sink=None):
        self.light.delay, self.heavy.delay = light_delay, heavy_delay
        if sink is not None:
            pw = os.path.join(self.tmp, "audit.pass")
            with open(os.open(pw, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
                f.write("throwaway-" + secrets.token_hex(8) + "\n")
            overrides = deep_merge({"audit": {"enabled": True, "host": "db.invalid", "dbname": "llm_dispatcher", "user": "llm_dispatcher",
                                              "password_file": pw, "sslrootcert": os.path.join(self.tmp, "ca.crt"),
                                              "spool": os.path.join(self.tmp, "spool"), "flush_interval_s": 0.05, "max_backoff_s": 0.2,
                                              "probe_interval_s": 0.2, "write_timeout_s": 1.0}}, overrides or {})
        for m, on in ((self.light, light), (self.heavy, heavy)):
            if on:
                await m.start()
                self.started.append(m)
        cfg = parse_config(deep_merge(self.base_config(), overrides))
        self.app = Dispatcher(cfg, audit_sink=sink)
        await self.app.start()
        if wait_ready:
            await self.until(lambda: all(q.upstream.health == "ok" and q.upstream.cached("slots") and q.upstream.cached("props")
                                         for q in self.app.queues.values() if (q.name == "LIGHT" and light) or (q.name == "HEAVY" and heavy)))
        return self.app

    async def until(self, cond, timeout=5.0, what="condition"):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return
            await asyncio.sleep(0.01)
        self.fail(f"timed out waiting for {what}")

    def queued(self, name):
        return self.app.queues[name].sched.queued()

    async def chat(self, model, content, *, client="c", key=None, prio=None, deadline=None, stream=False, headers=None, path="/v1/chat/completions", body=None):
        h = {"X-Client-Id": client} if client else {}
        if prio is not None:
            h["X-Priority"] = str(prio)
        if deadline is not None:
            h["X-Deadline-S"] = str(deadline)
        h.update(headers or {})
        return await http("POST", path, key=key or self.key, headers=h, body=body if body is not None else chat_body(model, content, stream))

    async def enqueue(self, queue, model, content, **kw):
        """Start a request and wait until it sits in the queue (or has been answered)."""
        before = self.queued(queue)
        task = asyncio.ensure_future(self.chat(model, content, **kw))
        await self.until(lambda: self.queued(queue) > before or task.done(), what=f"{content} to be queued")
        return task

    async def start_blocker(self, model, mock, tag="Z", delay=0.5, client="z"):
        """A request that occupies the slot of one queue for `delay` seconds."""
        task = asyncio.ensure_future(self.chat(model, text(tag, delay=delay), client=client))
        await self.until(lambda: mock.cur == 1, what="the blocker to reach the upstream")
        return task

    async def metrics(self):
        r = await http("GET", "/metrics", key=self.key)
        assert r.status == 200, r.status
        out = {}
        for line in r.body.decode().splitlines():
            if line and not line.startswith("#"):
                name, _, val = line.rpartition(" ")
                out[name] = float(val)
        return out
