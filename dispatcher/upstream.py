"""One upstream llama-server: client, key, and a cache of its health, /v1/models, /props and /slots (polled in the background).

The cache is what the dispatcher answers the health endpoints from, so a client's preflight never waits behind the
queue (or behind the model's one request in flight).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from httpio import UpstreamClient, UpstreamError

log = logging.getLogger("dispatcher.upstream")
POLL_TIMEOUT_S = 3.0
FAIL_FAST_AFTER = 3          # consecutive failed polls before new requests are refused with 503 instead of queued


def read_key_file(path):
    """First non-empty, non-comment line. Raises OSError; never logs the value."""
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                return line
    return ""


class Upstream:
    def __init__(self, name, host, port, key_file, connect_timeout_s):
        self.name = name
        self.key_file = key_file
        self.client = UpstreamClient(host, port, key="", connect_timeout_s=connect_timeout_s)
        self.reload_key()
        self.health = "unknown"          # unknown | ok | loading | down
        self.fail_count = 0
        self.cache = {}                  # "models" | "props" | "slots" -> (status, object, fetched at monotonic)
        self.last_ok = None

    def reload_key(self):
        self.client.key = read_key_file(self.key_file) if self.key_file else ""

    @property
    def dead(self):
        return self.fail_count >= FAIL_FAST_AFTER

    def cached(self, what):
        e = self.cache.get(what)
        return None if e is None else (e[0], e[1], time.monotonic() - e[2])

    async def _get(self, path):
        async with asyncio.timeout(POLL_TIMEOUT_S):
            resp = await self.client.request("GET", path)
            try:
                body = await resp.read_all(4 * 1024 * 1024)
            finally:
                resp.close()
        return resp.status, body

    async def poll_once(self):
        try:
            status, _ = await self._get("/health")
        except (UpstreamError, TimeoutError):
            self.fail_count += 1
            self.health = "down"
            return
        if status == 200:
            self.fail_count = 0
            self.health = "ok"
            self.last_ok = time.monotonic()
        else:
            self.fail_count += 1
            self.health = "loading" if status == 503 else "down"
            return
        for what, path in (("models", "/v1/models"), ("props", "/props"), ("slots", "/slots")):
            try:
                st, body = await self._get(path)
                try:
                    obj = json.loads(body)
                except ValueError:
                    obj = None
                if obj is not None:
                    self.cache[what] = (st, obj, time.monotonic())
            except (UpstreamError, TimeoutError):
                pass                     # keep the stale entry; its age is reported to the caller

    async def run(self, interval_s):
        while True:
            try:
                before = self.health
                await self.poll_once()
                if before != self.health:
                    log.info("upstream %s is %s", self.name, self.health)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("poll of upstream %s failed", self.name)
            await asyncio.sleep(interval_s)
