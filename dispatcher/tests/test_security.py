"""Regression tests for the findings of the security review. Each test names the finding it guards.

Uses the same harness as the other end-to-end tests (mock llama-servers, throwaway keys, ports 18100-18199 on 127.0.0.1).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time
import tracemalloc
import unittest
from unittest import mock

from helpers import DISP, DispatcherTestCase, FakeSink, build_request, chat_body, http, read_head, text

import dispatcher
from audit import AuditLogger, PgSink
from config import AuditCfg, ConfigError, KeyGroup, load_config, parse_config
from dispatcher import KeyStore, sanitize_slots, scrub_prompts
from metrics import Metrics

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


async def raw(payload, wait=0.7, port=DISP):
    """Send bytes, return what comes back (b"<CLOSED>" appended when the server closed the connection)."""
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(payload)
    await w.drain()
    out = b""
    try:
        while True:
            d = await asyncio.wait_for(r.read(65536), wait)
            if not d:
                out += b"<CLOSED>"
                break
            out += d
    except asyncio.TimeoutError:
        pass
    w.close()
    return out


def status_of(out):
    return int(out.split(b" ", 2)[1]) if out.startswith(b"HTTP/1.1 ") else None


# ---------------------------------------------------------------------------------------------------------------------------------
class KeyRevocation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="keys-", dir=os.environ.get("DISPATCHER_TEST_TMP") or None)
        self.a, self.b = os.path.join(self.tmp, "a.key"), os.path.join(self.tmp, "b.key")
        self.write(self.a, "a" * 20 + "\n")
        self.write(self.b, "b" * 20 + "\n")
        self.store = KeyStore([KeyGroup("a", self.a, 1), KeyGroup("b", self.b, 2)])

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def write(path, content):
        with open(path, "w") as f:
            f.write(content)
        os.chmod(path, 0o600)

    def reload(self):
        self.store.last_check = 0
        self.store.reload_if_changed(0)

    def test_emptying_a_key_file_revokes_its_keys(self):
        """YELLOW 9: an empty file kept the old keys valid (the reload failed and 'kept the old keys')."""
        self.assertIsNotNone(self.store.check("a" * 20))
        self.write(self.a, "")
        self.reload()
        self.assertIsNone(self.store.check("a" * 20))
        self.assertEqual(self.store.check("b" * 20).name, "b")           # the other file is not affected

    def test_a_comment_only_file_revokes_too(self):
        self.write(self.a, "# revoked 2026-12-05\n")
        self.reload()
        self.assertIsNone(self.store.check("a" * 20))

    def test_deleting_a_key_file_revokes_its_keys_and_recreating_restores(self):
        os.unlink(self.a)
        self.reload()
        self.assertIsNone(self.store.check("a" * 20))
        self.write(self.a, "c" * 20 + "\n")
        self.reload()
        self.assertEqual(self.store.check("c" * 20).name, "a")
        self.assertIsNone(self.store.check("a" * 20))

    def test_every_key_revoked_means_everything_is_refused(self):
        self.write(self.a, "")
        self.write(self.b, "")
        self.reload()
        self.assertIsNone(self.store.check("a" * 20))
        self.assertIsNone(self.store.check("b" * 20))

    def test_a_bad_line_does_not_revoke_the_good_ones_on_reload_but_stops_a_start(self):
        self.write(self.a, "short\n" + "d" * 20 + "\n")
        self.reload()
        self.assertEqual(self.store.check("d" * 20).name, "a")
        with self.assertRaises(ConfigError):
            KeyStore([KeyGroup("a", self.a, 1)])

    def test_start_needs_at_least_one_key_but_not_in_every_file(self):
        self.write(self.a, "")
        store = KeyStore([KeyGroup("a", self.a, 1), KeyGroup("b", self.b, 2)])       # an emptied file does not stop a restart
        self.assertIsNone(store.check("a" * 20))
        self.write(self.b, "")
        with self.assertRaises(ConfigError):
            KeyStore([KeyGroup("a", self.a, 1), KeyGroup("b", self.b, 2)])


class KeyRevocationInTheServer(DispatcherTestCase):
    async def test_sighup_after_emptying_the_key_file_refuses_the_old_key(self):
        await self.boot()
        self.assertEqual((await self.chat("light", text("one"), client="c", key=self.key_job)).status, 200)
        with open(os.path.join(self.tmp, "job.key"), "w"):
            pass                                                 # the operator revokes the job key by emptying its file
        self.app.reload_keys()                                   # what SIGHUP does
        r = await self.chat("light", text("two"), client="c", key=self.key_job)
        self.assertEqual(r.status, 401)
        self.assertEqual((await self.chat("light", text("three"), client="c", key=self.key)).status, 200)


# ---------------------------------------------------------------------------------------------------------------------------------
class RelayedUpstreamState(DispatcherTestCase):
    async def test_slots_and_props_never_show_a_prompt(self):
        """YELLOW 12: /slots relayed whatever llama-server sent, including the prompt being processed."""
        await self.boot()
        slots = await http("GET", "/slots", key=self.key)
        self.assertEqual(slots.status, 200)
        data = slots.json()
        self.assertEqual((data[0]["id"], data[0]["n_ctx"]), (0, 8192))
        self.assertEqual(data[0]["params"], {"n_predict": 5, "temperature": 0.5})
        self.assertEqual(data[0]["next_token"], {"n_remain": 3})
        props = await http("GET", "/props", key=self.key)
        for r in (slots, props, await http("GET", "/slots?queue=HEAVY", key=self.key)):
            self.assertNotIn(b"SECRET", r.body)
        self.assertEqual(props.json()["default_generation_settings"]["n_ctx"], 8192)
        self.assertNotIn("system_prompt", props.json())

    def test_the_slot_allow_list(self):
        self.assertEqual(sanitize_slots([{"id": 1, "is_processing": True, "prompt": "x", "unknown": 5, "params": {"top_k": 40, "stop": [1], "text": "t"}}, "junk"]),
                         [{"id": 1, "is_processing": True, "params": {"top_k": 40}}])
        self.assertEqual(sanitize_slots({"error": {"message": "m" * 500, "code": 501, "prompt": "p"}}), {"error": {"message": "m" * 200}})
        self.assertEqual(sanitize_slots("surprise"), {})
        self.assertEqual(scrub_prompts({"a": {"Prompt_x": 1, "b": [{"system_prompt": 2, "c": 3}]}}), {"a": {"b": [{"c": 3}]}})


# ---------------------------------------------------------------------------------------------------------------------------------
class RequestShape(DispatcherTestCase):
    async def test_content_type_must_be_json(self):
        """GREEN: content-type validation."""
        await self.boot()
        body = chat_body("light", text("ct"))
        for ctype, expected in (("text/plain", 415), ("application/x-www-form-urlencoded", 415), ("Application/JSON; charset=utf-8", 200), ("application/json", 200)):
            r = await http("POST", "/v1/chat/completions", key=self.key, headers={"Content-Type": ctype}, body=body)
            self.assertEqual(r.status, expected, ctype)
        out = await raw(f"POST /v1/chat/completions HTTP/1.1\r\nHost: a\r\nAuthorization: Bearer {self.key}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        self.assertEqual(status_of(out), 415)                      # no Content-Type at all

    async def test_odd_json_gets_a_400_and_the_connection_goes_on(self):
        """GREEN: RecursionError, invalid UTF-8 and lone surrogates dropped the connection without an answer."""
        await self.boot()
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        cases = [
            (b'{"model":"light","a":' + b"[" * 100_000 + b"]" * 100_000 + b"}", 400),
            (b'{"model":"light","x":"\xff\xfe"}', 400),
            (b"\xef\xbb\xbf" + chat_body("light", text("bom")), 400),
            (b'{"model":"\\ud800x"}', 404),
            (b'{"model":"light","messages":[{"role":"user","content":"lone \\ud800 surrogate"}]}', 200),
            (b'[1, 2]', 400),
        ]
        for body, expected in cases:
            writer.write(build_request("POST", "/v1/chat/completions", {"Content-Type": "application/json"}, body, self.key, close=False))
            await writer.drain()
            status, headers = await asyncio.wait_for(read_head(reader), 10)
            length = int(headers.get("content-length", "0"))
            await reader.readexactly(length)
            self.assertEqual(status, expected, body[:40])
        self.assertEqual(self.light.starts, ["lone \ud800 surrogate"])
        writer.close()

    async def test_default_body_limit_is_one_mib(self):
        """YELLOW 3: the limit was 4 MiB."""
        await self.boot()
        out = await raw(f"POST /v1/chat/completions HTTP/1.1\r\nHost: a\r\nAuthorization: Bearer {self.key}\r\nContent-Type: application/json\r\n"
                        f"Content-Length: {1024 * 1024 + 1}\r\nConnection: close\r\n\r\n".encode())
        self.assertEqual(status_of(out), 413)

    async def test_queued_requests_keep_the_bytes_not_the_parsed_json(self):
        """YELLOW 3: the parsed body (about 26 times its size) lived for the whole wait."""
        await self.boot()
        z = await self.start_blocker("light", self.light, delay=1.5)
        item = b"{}," * 100_000
        big = b'{"model":"light","messages":[{"role":"user","content":"queued big"}],"x":[' + item[:-1] + b"]}"
        tracemalloc.start()
        try:
            base = tracemalloc.get_traced_memory()[0]
            tasks = [asyncio.ensure_future(http("POST", "/v1/chat/completions", key=self.key, headers={"X-Client-Id": f"m{i}", "Content-Type": "application/json"}, body=big))
                     for i in range(4)]
            await self.until(lambda: self.queued("LIGHT") == 4, timeout=10, what="four big requests to be queued")
            await asyncio.sleep(0.2)
            grown = tracemalloc.get_traced_memory()[0] - base
        finally:
            tracemalloc.stop()
        # four copies in the client (the test's own tasks) + four in the server = 8 x len(big); the parsed objects would add ~25 x each
        self.assertLess(grown, 12 * len(big), f"{grown / len(big):.1f} x the body")
        await z
        for t in tasks:
            t.cancel()


class TokenLimit(DispatcherTestCase):
    async def asked(self, queue_model, **extra):
        r = await self.chat(queue_model, None, body=chat_body(queue_model, text("T"), **extra))
        return r, ((self.light if queue_model == "light" else self.heavy).records or [{}])[-1]

    async def test_max_tokens_is_clamped_or_set(self):
        """YELLOW 11: no limit on the length of an answer (a slot could be held for 1800 s)."""
        await self.boot()
        r, rec = await self.asked("light", max_tokens=999_999)
        self.assertEqual((r.status, rec["max_tokens"]), (200, 4096))
        r, rec = await self.asked("light")
        self.assertEqual(rec["max_tokens"], 4096)                  # a request that asks for none gets the cap
        r, rec = await self.asked("light", max_tokens=100)
        self.assertEqual(rec["max_tokens"], 100)                   # below the cap: untouched
        for odd in (-1, 0):
            r, rec = await self.asked("light", max_tokens=odd)
            self.assertEqual(rec["max_tokens"], 4096, odd)         # -1 and 0 mean "no limit" to llama.cpp
        r, rec = await self.asked("light", max_tokens=None)
        self.assertEqual(rec["max_tokens"], 4096)
        r, rec = await self.asked("light", n_predict=50_000)
        self.assertEqual((rec["n_predict"], rec["max_tokens"]), (4096, None))
        r, rec = await self.asked("light", max_completion_tokens=10 ** 9)
        self.assertEqual(rec["max_completion_tokens"], 4096)
        r, rec = await self.asked("heavy", max_tokens=10 ** 6)
        self.assertEqual(rec["max_tokens"], 4096)                  # every queue defaults to 4096
        nan = b'{"model":"light","max_tokens":NaN,"messages":[{"role":"user","content":"nan"}]}'
        self.assertEqual((await self.chat("light", None, body=nan)).status, 200)
        self.assertEqual(self.light.records[-1]["max_tokens"], 4096)
        for bad in ('"10"', "true", "[5]"):
            r = await self.chat("light", None, body=f'{{"model":"light","max_tokens":{bad},"messages":[]}}'.encode())
            self.assertEqual(r.status, 400, bad)
        m = await self.metrics()
        self.assertGreaterEqual(m['dispatcher_max_tokens_clamped_total{queue="LIGHT"}'], 5)

    async def test_the_limit_is_configurable_per_queue(self):
        await self.boot({"queues": {"LIGHT": {"max_tokens": 50}}})
        r, rec = await self.asked("light", max_tokens=400)
        self.assertEqual(rec["max_tokens"], 50)


class QueueCaps(DispatcherTestCase):
    async def test_one_client_cannot_fill_the_queue(self):
        """YELLOW 5."""
        await self.boot({"queues": {"LIGHT": {"client_max_queue": 2}}})
        z = await self.start_blocker("light", self.light, delay=0.9)
        a = [await self.enqueue("LIGHT", "light", text(f"A{i}"), client="greedy") for i in range(2)]
        r = await self.chat("light", text("A2"), client="greedy")
        self.assertEqual(r.status, 429)
        self.assertIn("client", r.json()["error"]["message"])
        self.assertIn("retry-after", r.headers)
        other = await self.enqueue("LIGHT", "light", text("B0"), client="polite")             # somebody else still gets in
        self.assertEqual([x.status for x in await asyncio.gather(z, *a, other)], [200] * 4)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_requests_rejected_total{queue="LIGHT",reason="client_limit"}'], 1)

    async def test_one_key_file_cannot_fill_the_queue(self):
        """YELLOW 5: callers sharing the job key share one cap."""
        await self.boot({"queues": {"LIGHT": {"key_max_queue": 3}}})
        z = await self.start_blocker("light", self.light, delay=0.9)
        jobs = [await self.enqueue("LIGHT", "light", text(f"C{i}"), client=f"job:repo{i}", key=self.key_job) for i in range(3)]
        r = await self.chat("light", text("C3"), client="job:repo3", key=self.key_job)
        self.assertEqual(r.status, 429)
        self.assertIn("key", r.json()["error"]["message"])
        mine = await self.enqueue("LIGHT", "light", text("M0"), client="session-1")           # the other key file has its own share
        self.assertEqual([x.status for x in await asyncio.gather(z, *jobs, mine)], [200] * 5)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_requests_rejected_total{queue="LIGHT",reason="key_limit"}'], 1)

    async def test_fresh_client_ids_do_not_jump_the_queue(self):
        """YELLOW 5: a new X-Client-Id on every request always beat every client that had been served before."""
        await self.boot({"queues": {"LIGHT": {"max_queue": 20}}})
        await self.chat("light", text("warmup"), client="legit")
        z = await self.start_blocker("light", self.light, delay=0.6)
        legit = await self.enqueue("LIGHT", "light", text("LEGIT-2nd"), client="legit")
        evil = [await self.enqueue("LIGHT", "light", text(f"evil-{i}"), client=f"evil-{i}") for i in range(4)]
        await asyncio.gather(z, legit, *evil)
        order = [t for t in self.light.starts if t not in ("warmup", "Z")]
        self.assertEqual(order, ["LEGIT-2nd"] + [f"evil-{i}" for i in range(4)])


class CancelByCapability(DispatcherTestCase):
    async def test_cancel_needs_a_key_of_the_same_key_file(self):
        """YELLOW 4 (the audit tests cover the rest): the job key cannot cancel what the Claude key started, nor the other way round."""
        await self.boot(light_delay=2.0)
        import uuid
        rid = str(uuid.uuid4())
        t = asyncio.ensure_future(self.chat("light", text("V"), client="job:repoA", key=self.key_job, headers={"X-Request-Id": rid}))
        await self.until(lambda: self.light.cur == 1)
        self.assertEqual((await http("DELETE", f"/v1/requests/{rid}", key=self.key, headers={"X-Client-Id": "job:repoA"})).status, 404)
        self.assertEqual((await http("DELETE", f"/v1/requests/{rid}", key=self.key_job)).status, 200)
        self.assertEqual((await t).status, 499)


# ---------------------------------------------------------------------------------------------------------------------------------
class HttpHardening(DispatcherTestCase):
    async def test_the_path_is_matched_exactly(self):
        """YELLOW 8: '//x/metrics' and '/me<TAB>trics' reached /metrics (and so bypassed a proxy's deny rules)."""
        await self.boot()
        auth = f"Authorization: Bearer {self.key}\r\n"
        expected = {"/metrics": 200, "/metrics?x=1": 200, "//x/metrics": 400, "//metrics": 400, "/me\ttrics": 400, "/metrics#frag": 400,
                    "/metrics\\": 400, "/café": 400, "/%6detrics": 404, "/metrics/": 404, "/metrics/..": 404, "/v1/chat/completions/../../metrics": 404,
                    "/v1//models": 400, "/x?a=//b": 404}
        for target, want in expected.items():
            payload = f"GET {target} HTTP/1.1\r\nHost: a\r\n{auth}Connection: close\r\n\r\n".encode("utf-8")
            out = await raw(payload, wait=1.0)
            self.assertEqual(status_of(out), want, repr(target))

    async def test_blank_lines_cannot_hold_a_connection_open(self):
        """YELLOW 7: a CRLF every 1.5 s reset the header timer for ever."""
        await self.boot({"limits": {"header_timeout_s": 1, "keepalive_timeout_s": 1}})
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        closed = asyncio.ensure_future(reader.read(1))
        t0 = time.monotonic()
        while not closed.done() and time.monotonic() - t0 < 4:
            writer.write(b"\r\n")
            await asyncio.sleep(0.2)
        self.assertTrue(closed.done(), "the connection was still open after 4 s of blank lines")
        self.assertLess(time.monotonic() - t0, 2.0)
        writer.close()
        # the same after a finished request on a keep-alive connection
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(b"GET /health HTTP/1.1\r\nHost: a\r\n\r\n")
        status, headers = await read_head(reader)
        await reader.readexactly(int(headers["content-length"]))
        closed = asyncio.ensure_future(reader.read(1))
        t0 = time.monotonic()
        while not closed.done() and time.monotonic() - t0 < 4:
            writer.write(b"\r\n")
            await asyncio.sleep(0.2)
        self.assertTrue(closed.done())
        self.assertLess(time.monotonic() - t0, 2.0)
        writer.close()

    async def test_a_silent_connection_is_closed_after_the_header_timeout(self):
        await self.boot({"limits": {"header_timeout_s": 0.5, "keepalive_timeout_s": 30}})
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        t0 = time.monotonic()
        self.assertEqual(await asyncio.wait_for(reader.read(1), 3), b"")
        self.assertLess(time.monotonic() - t0, 1.5)
        writer.close()

    async def test_a_dribbled_head_is_cut_at_an_absolute_deadline(self):
        await self.boot({"limits": {"header_timeout_s": 1}})
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        t0 = time.monotonic()
        data = b""
        for ch in b"GET /health HTTP/1.1\r\nHost: a\r\nX-A: " + b"b" * 50:
            writer.write(bytes([ch]))
            await writer.drain()
            await asyncio.sleep(0.1)
            try:
                data = await asyncio.wait_for(reader.read(1000), 0.001)
                break
            except asyncio.TimeoutError:
                pass
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertTrue(data == b"" or data.startswith(b"HTTP/1.1 408"), data[:30])
        writer.close()

    async def test_idle_connections_are_evicted_oldest_first(self):
        """YELLOW 7: idle sockets used up max_connections and locked real callers out."""
        await self.boot({"limits": {"max_idle_connections": 4, "max_connections": 50, "header_timeout_s": 30, "keepalive_timeout_s": 30}})
        socks = []
        for _ in range(10):
            socks.append(await asyncio.open_connection("127.0.0.1", DISP))
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.3)
        async def is_closed(r):
            try:
                return await asyncio.wait_for(r.read(1), 0.05) == b""
            except asyncio.TimeoutError:
                return False
        closed = [await is_closed(r) for r, _ in socks]
        open_ones = [i for i, c in enumerate(closed) if not c]
        self.assertLessEqual(len(open_ones), 4)
        self.assertEqual(open_ones, sorted(open_ones))
        self.assertTrue(all(i >= 6 for i in open_ones), open_ones)                  # the newest ones survive
        self.assertEqual((await http("GET", "/health")).status, 200)
        m = await self.metrics()
        self.assertGreaterEqual(m['dispatcher_connections_evicted_total{reason="idle_limit"}'], 6)
        for _, w in socks:
            w.close()

    async def test_a_full_server_still_serves_a_real_request(self):
        await self.boot({"limits": {"max_connections": 6, "max_idle_connections": 100, "header_timeout_s": 30}})
        socks = [await asyncio.open_connection("127.0.0.1", DISP) for _ in range(6)]
        await asyncio.sleep(0.2)
        r = await self.chat("light", text("real"), client="real")
        self.assertEqual(r.status, 200)
        m = await self.metrics()
        self.assertGreaterEqual(m['dispatcher_connections_evicted_total{reason="connection_limit"}'], 1)
        for _, w in socks:
            w.close()

    async def test_a_caller_sending_its_body_is_not_an_idle_connection(self):
        await self.boot({"limits": {"max_idle_connections": 2, "max_connections": 50, "header_timeout_s": 30, "body_timeout_s": 30}})
        body = chat_body("light", text("slowly"))
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(f"POST /v1/chat/completions HTTP/1.1\r\nHost: a\r\nAuthorization: Bearer {self.key}\r\nContent-Type: application/json\r\n"
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body[:10])
        await writer.drain()
        await asyncio.sleep(0.1)
        socks = []
        for _ in range(8):                                                    # a flood of silent sockets
            socks.append(await asyncio.open_connection("127.0.0.1", DISP))
            await asyncio.sleep(0.02)
        writer.write(body[10:])
        status, _ = await asyncio.wait_for(read_head(reader), 5)
        self.assertEqual(status, 200)
        writer.close()
        for _, w in socks:
            w.close()


# ---------------------------------------------------------------------------------------------------------------------------------
class AnonymousRequestsHoldNothing(DispatcherTestCase):
    """Round 2, YELLOW 1: /health needs no key and a declared body made the connection 'busy' (never evicted) for body_timeout_s."""

    async def test_a_body_on_health_is_refused_at_once(self):
        await self.boot({"limits": {"body_timeout_s": 20}})
        for head in ("POST /health HTTP/1.1\r\nHost: a\r\nContent-Length: 10\r\n\r\n",
                     "POST /v1/health HTTP/1.1\r\nHost: a\r\nContent-Length: 10\r\n\r\n",
                     "GET /health HTTP/1.1\r\nHost: a\r\nContent-Length: 10\r\n\r\n",
                     "POST /health HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: chunked\r\n\r\n",
                     "POST /health HTTP/1.1\r\nHost: a\r\nContent-Length: 10\r\nExpect: 100-continue\r\n\r\n"):
            t0 = time.monotonic()
            out = await raw(head.encode(), wait=2.0)
            self.assertEqual(status_of(out), 400, head)
            self.assertTrue(out.endswith(b"<CLOSED>"), head)
            self.assertLess(time.monotonic() - t0, 1.5, head)                 # not after body_timeout_s
        self.assertEqual(status_of(await raw(b"POST /health HTTP/1.1\r\nHost: a\r\nContent-Length: 0\r\n\r\n")), 405)   # an empty POST is only the wrong method

    async def test_get_and_delete_with_a_body_are_refused_at_once(self):
        await self.boot({"limits": {"body_timeout_s": 20}})
        auth = f"Authorization: Bearer {self.key}\r\n"
        rid = "11111111-2222-4333-8444-555555555555"
        for head in (f"GET /metrics HTTP/1.1\r\nHost: a\r\n{auth}Content-Length: 10\r\n\r\n",
                     f"GET /v1/models HTTP/1.1\r\nHost: a\r\n{auth}Content-Length: 10\r\n\r\n",
                     f"GET /slots HTTP/1.1\r\nHost: a\r\n{auth}Transfer-Encoding: chunked\r\n\r\n",
                     f"DELETE /v1/requests/{rid} HTTP/1.1\r\nHost: a\r\n{auth}Content-Length: 10\r\n\r\n"):
            t0 = time.monotonic()
            out = await raw(head.encode(), wait=2.0)
            self.assertEqual(status_of(out), 400, head)
            self.assertLess(time.monotonic() - t0, 1.5, head)

    async def test_twelve_bodiless_posts_to_health_cannot_lock_the_server(self):
        """The PoC: max_connections sockets, each 'POST /health, Content-Length: 10', no body."""
        await self.boot({"limits": {"max_connections": 12, "max_connections_per_key": 4, "body_timeout_s": 20, "header_timeout_s": 20}})
        socks = []
        for _ in range(12):
            r, w = await asyncio.open_connection("127.0.0.1", DISP)
            w.write(b"POST /health HTTP/1.1\r\nHost: a\r\nContent-Length: 10\r\n\r\n")
            await w.drain()
            socks.append((r, w))
        await asyncio.sleep(0.5)
        self.assertEqual((await http("GET", "/health")).status, 200)
        self.assertEqual((await self.chat("light", text("meanwhile"))).status, 200)
        for _, w in socks:
            w.close()

    async def test_an_unauthenticated_request_is_never_busy(self):
        """Even a head that stops half way, or a 401 with a declared body, leaves the connection evictable."""
        await self.boot({"limits": {"max_connections": 8, "max_idle_connections": 100, "header_timeout_s": 30, "body_timeout_s": 30}})
        socks = []
        for i in range(8):
            r, w = await asyncio.open_connection("127.0.0.1", DISP)
            w.write(b"POST /v1/chat/completions HTTP/1.1\r\nHost: a\r\nContent-Length: 10\r\n\r\n" if i % 2 else b"GET /health HTTP/1.1\r\nHost: a\r\nX-Partial:")
            await w.drain()
            socks.append((r, w))
        await asyncio.sleep(0.3)
        self.assertEqual((await self.chat("light", text("meanwhile"))).status, 200)
        for _, w in socks:
            w.close()


class KeyConnectionShare(DispatcherTestCase):
    """Round 2, YELLOW 2: one key file's queued + in-flight requests could use every connection (150 per queue x 2 > max_connections)."""

    async def flood(self, n, key, delay, prefix="job:evil"):
        return [asyncio.ensure_future(self.chat("light" if i % 2 else "heavy", text(f"f{i}", delay=delay), client=f"{prefix}{i}", key=key)) for i in range(n)]

    async def test_a_flooding_key_file_cannot_push_other_keys_out(self):
        await self.boot({"limits": {"max_connections": 12, "max_connections_per_key": 4}})
        flood = await self.flood(10, self.key_job, 1.0)
        await asyncio.sleep(0.5)
        r = await self.chat("light", text("session"), client="session-1", key=self.key)         # the Claude key has its own share
        self.assertEqual(r.status, 200)
        done = await asyncio.gather(*flood)
        codes = sorted(d.status for d in done)
        self.assertEqual(codes.count(429), 6, codes)                                              # 4 held a slot, the rest were told to retry
        self.assertEqual(codes.count(200), 4, codes)
        refused = next(d for d in done if d.status == 429)
        self.assertEqual(refused.headers.get("retry-after"), "2")
        m = await self.metrics()
        self.assertEqual(m['dispatcher_key_connection_limit_total{key="job"}'], 6)
        self.assertEqual(m['dispatcher_key_connection_limit_total{key="claude"}'], 0)
        await self.until(lambda: not self.app.key_slots, what="all slots released")

    async def test_the_share_is_per_key_file_not_per_client_id_or_queue(self):
        await self.boot({"limits": {"max_connections_per_key": 3}})
        flood = await self.flood(8, self.key, 0.6, prefix="s")                                    # eight client ids, two queues, one key file
        done = await asyncio.gather(*flood)
        self.assertEqual(sorted(d.status for d in done).count(429), 5)

    async def test_cancel_and_cached_reads_work_when_the_key_is_at_its_limit(self):
        await self.boot({"limits": {"max_connections_per_key": 2}}, light_delay=3.0)
        import uuid
        rid = str(uuid.uuid4())
        t1 = asyncio.ensure_future(self.chat("light", text("one"), client="a", key=self.key_job, headers={"X-Request-Id": rid}))
        t2 = asyncio.ensure_future(self.chat("light", text("two"), client="b", key=self.key_job))
        await self.until(lambda: self.app.key_slots.get(self.app.cfg.key_groups[1].path) == 2, what="two requests in flight")
        self.assertEqual((await self.chat("light", text("three"), client="c", key=self.key_job)).status, 429)
        self.assertEqual((await http("GET", "/v1/models", key=self.key_job)).status, 200)
        self.assertEqual((await http("DELETE", f"/v1/requests/{rid}", key=self.key_job)).status, 200)
        self.assertEqual((await t1).status, 499)
        await self.until(lambda: self.app.key_slots.get(self.app.cfg.key_groups[1].path) == 1, what="the cancelled slot back")
        t2.cancel()

    async def test_the_slot_is_released_whatever_ends_the_request(self):
        await self.boot({"limits": {"body_timeout_s": 0.6}})
        import uuid
        slots = self.app.key_slots
        self.assertEqual((await self.chat("light", None, body=b"{not json")).status, 400)
        self.assertEqual((await self.chat("nonexistent-model", text("x"))).status, 404)
        self.assertEqual((await self.chat("light", text("plain"), client="x")).status, 200)
        # a deadline that passes in the queue
        blocker = asyncio.ensure_future(self.chat("light", text("blocker", delay=1.5), client="z"))
        await self.until(lambda: self.light.cur == 1)
        self.assertEqual((await self.chat("light", text("x"), client="y", headers={"X-Deadline-S": "0.05"})).status, 504)
        # a cancelled request and a caller that hangs up while queued
        rid = str(uuid.uuid4())
        q = asyncio.ensure_future(self.chat("light", text("q"), client="q", headers={"X-Request-Id": rid}))
        await self.until(lambda: self.queued("LIGHT") == 1)
        self.assertEqual((await http("DELETE", f"/v1/requests/{rid}", key=self.key)).status, 200)
        self.assertEqual((await q).status, 499)
        r, w = await asyncio.open_connection("127.0.0.1", DISP)
        body = chat_body("light", text("gone"))
        w.write(build_request("POST", "/v1/chat/completions", {"Content-Type": "application/json", "X-Client-Id": "gone"}, body, self.key))
        await w.drain()
        await self.until(lambda: self.queued("LIGHT") == 1)
        w.close()
        await blocker
        # a caller that stops sending its body, one that hangs up inside it
        out = await raw(f"POST /v1/chat/completions HTTP/1.1\r\nHost: a\r\nAuthorization: Bearer {self.key}\r\nContent-Type: application/json\r\nContent-Length: 50\r\n\r\nabc".encode(), wait=2.0)
        self.assertEqual(status_of(out), 408)
        r, w = await asyncio.open_connection("127.0.0.1", DISP)
        w.write(f"POST /v1/chat/completions HTTP/1.1\r\nHost: a\r\nAuthorization: Bearer {self.key}\r\nContent-Type: application/json\r\nContent-Length: 50\r\n\r\nabc".encode())
        await w.drain()
        await asyncio.sleep(0.1)
        self.assertEqual(sum(slots.values()), 1)                                               # held while the body is being sent
        w.close()
        await self.until(lambda: not slots, what="every slot released")

    def test_the_defaults_leave_most_connections_to_everybody_else(self):
        base = {"auth": {"key_files": ["/k"]}, "queues": {"LIGHT": {"upstream": "http://127.0.0.1:1", "models": ["a"]}}}
        c = parse_config(base)
        self.assertEqual((c.max_connections, c.max_connections_per_key), (1024, 96))
        self.assertEqual(parse_config({**base, "limits": {"max_connections_per_key": 10}}).max_connections_per_key, 10)
        with self.assertRaises(ConfigError):
            parse_config({**base, "limits": {"max_connections_per_key": 0}})


class OneAnswerOnly(DispatcherTestCase):
    async def test_n_is_clamped_to_one(self):
        """Round 2 GREEN: n=1000 asked the model for 1000 answers in one slot."""
        await self.boot()
        for n in (1000, 2, 0, -1, "5", 1.5, True, None, [3]):
            r = await self.chat("light", None, body=chat_body("light", text("n"), n=n))
            self.assertEqual(r.status, 200, n)
            self.assertEqual(self.light.records[-1]["request"]["n"], 1, n)
        r = await self.chat("light", None, body=chat_body("light", text("n"), n=1))
        self.assertEqual(self.light.records[-1]["request"]["n"], 1)
        await self.chat("light", None, body=chat_body("light", text("no n")))
        self.assertNotIn("n", self.light.records[-1]["request"])                                 # not asked, not added
        m = await self.metrics()
        self.assertEqual(m['dispatcher_n_clamped_total{queue="LIGHT"}'], 9)


# ---------------------------------------------------------------------------------------------------------------------------------
class AuditRate(unittest.IsolatedAsyncioTestCase):
    async def test_rows_per_key_file_and_minute_are_limited_and_the_rest_counted(self):
        """YELLOW 11: a client could write an unlimited number of audit rows. Round 2: the limit is on the key file, not on the client id."""
        from audit import make_event
        import uuid
        tmp = tempfile.mkdtemp(prefix="audit-rate-", dir=os.environ.get("DISPATCHER_TEST_TMP") or None)
        sink, metrics = FakeSink(), Metrics()
        lg = AuditLogger(sink, os.path.join(tmp, "spool"), metrics, flush_interval_s=0.02, key_rate_per_min=5)
        await lg.start()
        try:
            def row(client):
                return make_event("deadline_expired", "queued", uuid.uuid4(), client, "LIGHT")
            for _ in range(20):
                lg.emit(row("noisy"), "/keys/job.key")
            for _ in range(3):
                lg.emit(row("quiet"), "/keys/claude.key")                         # another key file: its own budget
            end = time.monotonic() + 5
            while len(sink.rows) < 8 and time.monotonic() < end:
                await asyncio.sleep(0.02)
            self.assertEqual(sorted(r["client_id"] for r in sink.rows), ["noisy"] * 5 + ["quiet"] * 3)
            self.assertEqual(metrics.value("dispatcher_audit_events_rate_limited_total"), 15)
            lg._windows["/keys/job.key"][0] -= 61                                  # the minute is over
            lg.emit(row("noisy"), "/keys/job.key")
            end = time.monotonic() + 5
            while len(sink.rows) < 9 and time.monotonic() < end:
                await asyncio.sleep(0.02)
            self.assertEqual(len(sink.rows), 9)
        finally:
            await lg.close(2)
            shutil.rmtree(tmp, ignore_errors=True)

    async def test_the_window_table_is_bounded(self):
        from audit import make_event
        import uuid
        tmp = tempfile.mkdtemp(prefix="audit-rate-", dir=os.environ.get("DISPATCHER_TEST_TMP") or None)
        lg = AuditLogger(FakeSink(), os.path.join(tmp, "spool"), Metrics(), buffer_max=100, key_rate_per_min=5)
        try:
            for i in range(25_000):
                lg.emit(make_event("deadline_expired", "queued", uuid.uuid4(), "c", "LIGHT"), f"/k/{i}")
            self.assertLessEqual(len(lg._windows), 20_001)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class AuditRateInTheServer(DispatcherTestCase):
    async def test_a_caller_cannot_burn_another_clients_audit_rows_by_claiming_its_id(self):
        """Round 2 YELLOW 3: 68 expiries as 'job:victim' suppressed the victim's own row; rotating ids had no limit at all."""
        sink = FakeSink()
        await self.boot({"audit": {"key_rate_per_min": 20}}, sink=sink)
        blocker = asyncio.ensure_future(self.chat("light", text("blocker", delay=4.0), client="z"))
        await asyncio.sleep(0.3)

        async def expire(client, key):
            r = await self.chat("light", "x", client=client, key=key, headers={"X-Deadline-S": "0.05"})
            self.assertEqual(r.status, 504)
        # the attacker holds the job key and claims the victim's client id, which lives on the claude key
        await asyncio.gather(*[expire("job:victim", self.key_job) for _ in range(30)])
        await asyncio.sleep(0.4)
        job_rows = len(sink.find("deadline_expired"))
        self.assertEqual(job_rows, 20)                                              # the job key's budget, not more
        await expire("victim", self.key)                                           # the victim's own key file: its own budget
        await asyncio.sleep(0.4)
        self.assertEqual(len(sink.find("deadline_expired")), job_rows + 1)
        # rotating client ids buys nothing: the budget follows the key file
        await asyncio.gather(*[expire(f"rot-{i}", self.key_job) for i in range(30)])
        await asyncio.sleep(0.4)
        self.assertEqual(len(sink.find("deadline_expired")), job_rows + 1)
        self.assertEqual((await self.metrics())["dispatcher_audit_events_rate_limited_total"], 40)        # 10 of the first 30, all of the next 30
        await blocker


class DatabaseConnection(unittest.TestCase):
    def test_the_server_must_prove_itself_with_scram(self):
        """GREEN: require_auth=scram-sha-256 (no downgrade to a weaker method), TLS with certificate check, password not in repr."""
        a = AuditCfg(enabled=True, host="h", dbname="d", user="u", password_file="/p", sslrootcert="/ca", spool="/s")
        sink = PgSink(a, "SECRET-PASSWORD-VALUE")
        kw = sink.connect_kwargs()
        self.assertEqual((kw["require_auth"], kw["sslmode"], kw["sslrootcert"]), ("scram-sha-256", "verify-ca", "/ca"))
        self.assertNotIn("SECRET-PASSWORD-VALUE", repr(sink))
        self.assertNotIn("dsn", kw)


class ConfigPaths(unittest.TestCase):
    BASE = {"auth": {"key_files": ["/k"]}, "queues": {"LIGHT": {"upstream": "http://127.0.0.1:1", "models": ["a"]}}}

    def test_defaults_per_queue(self):
        c = parse_config({**self.BASE, "queues": {"HEAVY": {"upstream": "http://127.0.0.1:1", "models": ["r"]}, "LIGHT": {"upstream": "http://127.0.0.1:2", "models": ["l"]}}})
        self.assertEqual((c.queues["HEAVY"].max_tokens, c.queues["LIGHT"].max_tokens), (4096, 4096))
        self.assertEqual((c.queues["LIGHT"].client_max_queue, c.queues["LIGHT"].key_max_queue), (32, 150))
        self.assertEqual(c.limits.max_body_bytes, 1024 * 1024)
        self.assertEqual((c.audit.key_rate_per_min, c.max_idle_connections), (300, 128))

    def test_systemd_directories_can_be_used_in_paths(self):
        cfg = {"auth": {"key_files": ["/etc/axiworker/dispatcher/keys/c.key"]},
               "queues": {"LIGHT": {"upstream": "http://127.0.0.1:1", "models": ["a"], "upstream_key_file": "${CREDENTIALS_DIRECTORY}/up.key"}},
               "audit": {"enabled": True, "host": "h", "dbname": "d", "user": "u", "password_file": "${CREDENTIALS_DIRECTORY}/pg.pass",
                         "sslrootcert": "${CREDENTIALS_DIRECTORY}/ca.crt", "spool": "${STATE_DIRECTORY}/spool"}}
        with mock.patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": "/run/credentials/x.service", "STATE_DIRECTORY": "/var/lib/axiworker/dispatcher"}):
            c = parse_config(cfg)
        self.assertEqual(c.queues["LIGHT"].key_file, "/run/credentials/x.service/up.key")
        self.assertEqual((c.audit.password_file, c.audit.sslrootcert, c.audit.spool),
                         ("/run/credentials/x.service/pg.pass", "/run/credentials/x.service/ca.crt", "/var/lib/axiworker/dispatcher/spool"))
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(ConfigError):
            parse_config(cfg)                                                  # not under systemd: a clear error, not a wrong path

    def test_the_example_config_loads_under_systemd_variables(self):
        with mock.patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": "/run/credentials/x", "STATE_DIRECTORY": "/var/lib/axiworker/dispatcher"}):
            c = load_config(os.path.join(ROOT, "config.example.json"))
        self.assertEqual(c.audit.spool, "/var/lib/axiworker/dispatcher/spool")
        self.assertEqual(list(c.queues), ["LIGHT"])
        self.assertEqual(c.queues["LIGHT"].max_tokens, 4096)


class UnitFile(unittest.TestCase):
    def test_the_unit_has_its_own_user_and_the_hardening(self):
        """YELLOW 10 and GREEN: own user, root-owned code, credentials, state directory, syscall filter and friends."""
        with open(os.path.join(ROOT, "dispatcher.service"), encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith("#")]
        text_ = "\n".join(lines)
        for want in ("User=llmdisp", "Group=llmdisp", "StateDirectory=axiworker/dispatcher", "StateDirectoryMode=0700", "SystemCallFilter=@system-service",
                     "ProtectProc=invisible", "ProtectClock=yes", "ProtectHostname=yes", "ProtectKernelLogs=yes", "RemoveIPC=yes", "LimitCORE=0",
                     "IPAddressDeny=any", "IPAddressAllow=localhost", "IPAddressAllow=192.0.2.10", "NoNewPrivileges=yes", "ProtectSystem=strict"):
            self.assertIn(want, lines, want)
        self.assertIn("LoadCredential=", text_)
        self.assertNotIn("User=root", text_)
        self.assertNotIn("ReadWritePaths=/media", text_)
        self.assertIn("/opt/axiworker/dispatcher/dispatcher.py", text_)
        self.assertEqual([ln for ln in lines if ln.startswith("IPAddressAllow=")], ["IPAddressAllow=localhost", "IPAddressAllow=192.0.2.10"])


if __name__ == "__main__":
    unittest.main()
