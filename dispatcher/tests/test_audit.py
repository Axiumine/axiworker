"""Audit log tests: deadline expiry and cancellation rows, the cancel API, the spool and the writer.

Everything here runs against a fake sink. The real-database tests at the end run only with DISPATCHER_PG_TEST=1 (see README).
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import socket
import tempfile
import time
import unittest
import uuid
from unittest import mock

from helpers import DISP, FakeSink, DispatcherTestCase, build_request, chat_body, http, read_body, read_head, text

from audit import AuditLogger, PgSink, Spool, make_event, prepare_audit, _in_credentials_directory
from config import AuditCfg, ConfigError, load_config, parse_config
from metrics import Metrics

HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE = os.path.join(os.path.dirname(HERE), "config.example.json")
HOST = socket.gethostname()


def row(i=0, event="deadline_expired", stage="queued", client="c", **kw):
    return make_event(event, stage, uuid.uuid4(), client, "LIGHT", model="light", priority=1, enqueued_at=time.time() - 1,
                      deadline_at=time.time(), waited_ms=1000, **kw)


class AuditRows(DispatcherTestCase):
    """The dispatcher writes the right rows for every way a request can end early."""

    async def boot_audit(self, sink=None, overrides=None, **kw):
        self.sink = sink or FakeSink()
        return await self.boot(overrides, sink=self.sink, **kw)

    async def rows(self, event, stage, n=1, timeout=3.0):
        await self.until(lambda: len(self.sink.find(event, stage)) >= n, timeout=timeout, what=f"{event}/{stage} row")
        return self.sink.find(event, stage)

    def no_row(self, event, stage=None):
        self.assertEqual(self.sink.find(event, stage), [], f"unexpected {event} row")

    async def test_deadline_expires_while_queued(self):
        await self.boot_audit()
        z = await self.start_blocker("light", self.light, delay=1.2)
        r = await self.chat("light", text("PROMPT-SECRET-TEXT"), client="dl", deadline=0.3)
        self.assertEqual(r.status, 504)
        rid = r.headers["x-request-id"]
        (row_,) = await self.rows("deadline_expired", "queued")
        self.assertEqual(row_["request_id"], rid)
        self.assertEqual((row_["client_id"], row_["queue"], row_["model"], row_["priority"]), ("dl", "LIGHT", "light", 1))
        self.assertEqual(row_["http_status"], 504)
        self.assertGreaterEqual(row_["waited_ms"], 250)
        self.assertLess(row_["waited_ms"], 1500)
        self.assertIsNone(row_["ran_ms"])
        self.assertIsNone(row_["tokens_out"])
        self.assertEqual(row_["host"], HOST)
        self.assertLess(row_["enqueued_at"], row_["deadline_at"])
        self.assertNotIn("PROMPT-SECRET-TEXT", self.light.starts)
        self.no_row("upstream_aborted")                       # it never reached the model
        self.assertEqual((await z).status, 200)
        blob = json.dumps(self.sink.rows)
        for secret in ("PROMPT-SECRET-TEXT", self.key, self.key_job, self.up_light):
            self.assertNotIn(secret, blob)                   # metadata only
        self.assertEqual(set(row_), {"ts", "event", "stage", "request_id", "client_id", "queue", "model", "priority", "enqueued_at",
                                     "deadline_at", "waited_ms", "ran_ms", "tokens_out", "http_status", "detail", "host"})

    async def test_deadline_expires_while_the_model_works(self):
        await self.boot_audit(light_delay=5.0)
        r = await self.chat("light", text("D"), client="dr", deadline=0.5)
        self.assertEqual(r.status, 504)
        self.assertLess(r.elapsed, 2.5)                       # aborted at the deadline, not after the model finished
        self.assertIn("deadline", r.json()["error"]["message"])
        rid = r.headers["x-request-id"]
        (d,) = await self.rows("deadline_expired", "running")
        (a,) = await self.rows("upstream_aborted", "running")
        for x in (d, a):
            self.assertEqual((x["request_id"], x["client_id"], x["queue"], x["http_status"]), (rid, "dr", "LIGHT", 504))
        self.assertGreaterEqual(d["ran_ms"], 100)
        self.assertLess(d["waited_ms"], 300)
        self.assertEqual(self.light.aborted, ["D"])
        self.assertIsNone(self.app.queues["LIGHT"].sched.in_flight)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_requests_dropped_total{queue="LIGHT",reason="deadline_running"}'], 1)
        self.light.delay = 0.05
        self.assertEqual((await self.chat("light", text("next"), client="n")).status, 200)      # the slot is free again

    async def test_deadline_expires_while_streaming(self):
        await self.boot_audit(light_delay=1.5)
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "st", "X-Deadline-S": "0.8"}, chat_body("light", text("S"), True), self.key))
        await writer.drain()
        status, headers = await read_head(reader)
        self.assertEqual(status, 200)
        rid = headers["x-request-id"]                         # the id is in the head of a stream, before any token
        data = await asyncio.wait_for(reader.read(-1), 5)     # the dispatcher cuts the connection at the deadline
        self.assertNotIn(b"[DONE]", data)
        writer.close()
        (d,) = await self.rows("deadline_expired", "running")
        (a,) = await self.rows("upstream_aborted", "running")
        self.assertEqual((d["request_id"], d["http_status"]), (rid, 200))        # the status the caller got is the one already sent
        self.assertIsInstance(d["tokens_out"], int)
        self.assertGreaterEqual(d["tokens_out"], 1)
        self.assertLessEqual(d["tokens_out"], 2)
        self.assertEqual(a["tokens_out"], d["tokens_out"])
        self.assertEqual(self.light.aborted, ["S"])

    async def test_disconnect_while_queued(self):
        await self.boot_audit()
        z = await self.start_blocker("light", self.light, delay=1.0)
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "gone"}, chat_body("light", text("Q")), self.key))
        await writer.drain()
        await self.until(lambda: self.queued("LIGHT") == 1)
        writer.close()
        (x,) = await self.rows("client_disconnected", "queued")
        self.assertEqual((x["client_id"], x["queue"], x["http_status"], x["ran_ms"]), ("gone", "LIGHT", None, None))
        self.assertGreaterEqual(x["waited_ms"], 0)
        self.no_row("upstream_aborted")
        self.assertEqual((await z).status, 200)
        self.assertNotIn("Q", self.light.starts)

    async def test_disconnect_while_the_model_works(self):
        await self.boot_audit(light_delay=5.0)
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "w"}, chat_body("light", text("W")), self.key))
        await writer.drain()
        await self.until(lambda: self.light.cur == 1)
        await asyncio.sleep(0.15)
        writer.close()
        (x,) = await self.rows("client_disconnected", "running")
        (a,) = await self.rows("upstream_aborted", "running")
        self.assertEqual(x["request_id"], a["request_id"])
        self.assertGreaterEqual(x["ran_ms"], 100)
        self.assertEqual(a["queue"], "LIGHT")
        self.assertIn("W", self.light.aborted)

    async def test_disconnect_while_streaming_counts_tokens(self):
        await self.boot_audit(light_delay=3.0)
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "s"}, chat_body("light", text("S"), True), self.key))
        await writer.drain()
        status, _ = await read_head(reader)
        self.assertEqual(status, 200)
        await asyncio.wait_for(reader.readuntil(b"\n\n"), 5)       # at least one event came through
        writer.close()
        (x,) = await self.rows("client_disconnected", "running")
        await self.rows("upstream_aborted", "running")
        self.assertGreaterEqual(x["tokens_out"], 1)

    async def test_cancel_queued_request(self):
        await self.boot_audit()
        z = await self.start_blocker("light", self.light, delay=1.0)
        rid = str(uuid.uuid4())
        t = await self.enqueue("LIGHT", "light", text("Q"), client="a", headers={"X-Request-Id": rid})
        r = await http("DELETE", f"/v1/requests/{rid}", key=self.key, headers={"X-Client-Id": "a"})
        self.assertEqual(r.status, 200)
        self.assertEqual((r.json()["id"], r.json()["cancelled"], r.json()["stage"]), (rid, True, "queued"))
        orig = await t
        self.assertEqual(orig.status, 499)
        self.assertEqual(orig.headers["x-request-id"], rid)
        (x,) = await self.rows("cancel_requested", "queued")
        self.assertEqual((x["request_id"], x["client_id"], x["http_status"], x["ran_ms"]), (rid, "a", 499, None))
        self.no_row("upstream_aborted")
        self.assertEqual(self.queued("LIGHT"), 0)
        self.assertEqual((await z).status, 200)
        self.assertNotIn("Q", self.light.starts)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_requests_dropped_total{queue="LIGHT",reason="cancelled"}'], 1)
        self.assertEqual(m['dispatcher_cancel_requests_total{result="accepted"}'], 1)

    async def test_cancel_running_request(self):
        await self.boot_audit(light_delay=5.0)
        rid = str(uuid.uuid4())
        t = asyncio.ensure_future(self.chat("light", text("R"), client="a", headers={"X-Request-Id": rid}))
        await self.until(lambda: self.light.cur == 1)
        await asyncio.sleep(0.15)
        r = await http("DELETE", f"/v1/requests/{rid}", key=self.key, headers={"X-Client-Id": "a"})
        self.assertEqual((r.status, r.json()["stage"]), (200, "running"))
        orig = await t
        self.assertEqual((orig.status, orig.headers["x-request-id"]), (499, rid))
        (c,) = await self.rows("cancel_requested", "running")
        (a,) = await self.rows("upstream_aborted", "running")
        self.assertEqual((c["request_id"], a["request_id"], c["http_status"]), (rid, rid, 499))
        self.assertGreaterEqual(c["ran_ms"], 100)
        self.assertEqual(self.light.aborted, ["R"])
        self.assertIsNone(self.app.queues["LIGHT"].sched.in_flight)
        again = await http("DELETE", f"/v1/requests/{rid}", key=self.key, headers={"X-Client-Id": "a"})
        self.assertEqual(again.status, 404)                   # it is gone

    async def test_the_request_id_is_the_capability_to_cancel(self):
        """Review finding: ownership by (key, X-Client-Id) let any job with the shared key list and cancel another job's requests."""
        await self.boot_audit()
        z = await self.start_blocker("light", self.light, delay=0.9)
        rid = str(uuid.uuid4())
        t = await self.enqueue("LIGHT", "light", text("Q"), client="a", headers={"X-Request-Id": rid})
        url = f"/v1/requests/{rid}"
        other_key_file = await http("DELETE", url, key=self.key_job, headers={"X-Client-Id": "a"})       # another key file: refused
        unknown = await http("DELETE", f"/v1/requests/{uuid.uuid4()}", key=self.key, headers={"X-Client-Id": "a"})
        garbage = await http("DELETE", "/v1/requests/not-a-uuid", key=self.key)
        for r in (other_key_file, unknown, garbage):
            self.assertEqual(r.status, 404)
        self.assertEqual(other_key_file.json(), unknown.json())          # a foreign id looks exactly like an unknown one
        self.assertEqual((await http("DELETE", url, headers={"X-Client-Id": "a"})).status, 401)
        # the id alone is enough with a key of the same key file: no X-Client-Id, or any other one, is needed (a reverse proxy may overwrite that header)
        ok = await http("DELETE", url, key=self.key, headers={"X-Client-Id": "somebody-else"})
        self.assertEqual((ok.status, ok.json()["cancelled"]), (200, True))
        self.assertEqual((await t).status, 499)
        self.assertEqual((await z).status, 200)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_cancel_requests_total{result="not_found"}'], 3)
        self.assertEqual(m['dispatcher_cancel_requests_total{result="accepted"}'], 1)
        self.assertEqual(len(self.sink.find("cancel_requested")), 1)

    async def test_requests_cannot_be_listed(self):
        await self.boot_audit()
        for client in ("a", "b"):
            r = await http("GET", "/v1/requests", key=self.key, headers={"X-Client-Id": client})
            self.assertEqual(r.status, 404)

    async def test_request_id_header_and_client_supplied_ids(self):
        await self.boot_audit()
        a = await self.chat("light", text("a"), client="x")
        b = await self.chat("light", text("b"), client="x")
        ids = {a.headers["x-request-id"], b.headers["x-request-id"]}
        self.assertEqual(len(ids), 2)
        for i in ids:
            self.assertEqual(str(uuid.UUID(i)), i)
        bad = await self.chat("light", None, client="x", body=b"{not json")
        self.assertEqual(bad.status, 400)
        self.assertIn("x-request-id", bad.headers)             # errors carry it too
        nomodel = await self.chat("nope", text("c"), client="x")
        self.assertEqual((nomodel.status, "x-request-id" in nomodel.headers), (404, True))
        for nonsense in ("nonsense", "123e4567e89b42d3a456426614174000", "{123e4567-e89b-42d3-a456-426614174000}", " ", "1" * 36):
            r = await self.chat("light", text("d"), client="x", headers={"X-Request-Id": nonsense})
            self.assertEqual(r.status, 400, nonsense)             # only the plain 8-4-4-4-12 form
        chosen = str(uuid.uuid4())
        r = await self.chat("light", text("e"), client="x", headers={"X-Request-Id": chosen.upper()})
        self.assertEqual((r.status, r.headers["x-request-id"]), (200, chosen))       # case does not matter
        # an id that finished is not accepted again for an hour (a reused id would be swallowed by the unique audit row)
        again = await self.chat("light", text("f"), client="x", headers={"X-Request-Id": chosen})
        self.assertEqual(again.status, 409)
        self.assertNotIn("x-request-id", again.headers)       # the refused request does not claim the id
        # and an id that is in flight cannot be taken either
        z = await self.start_blocker("light", self.light, delay=0.6)
        busy = str(uuid.uuid4())
        first = await self.enqueue("LIGHT", "light", text("g"), client="x", headers={"X-Request-Id": busy})
        dup = await self.chat("light", text("h"), client="y", headers={"X-Request-Id": busy})
        self.assertEqual(dup.status, 409)
        self.assertEqual((await first).status, 200)
        await z

    async def test_a_reused_request_id_cannot_hide_a_later_expiry(self):
        """Review finding: with the same id three expiries wrote one audit row. Now the second use is refused."""
        await self.boot_audit()
        z = await self.start_blocker("light", self.light, delay=1.2)
        rid = str(uuid.uuid4())
        codes = []
        for i in range(3):
            r = await self.chat("light", text(f"x{i}"), client="m", deadline=0.2, headers={"X-Request-Id": rid})
            codes.append(r.status)
        self.assertEqual(codes, [504, 409, 409])
        await z
        self.assertEqual(len(self.sink.find("deadline_expired", request_id=rid)), 1)

    async def test_stale_request_id_is_not_sent_on_a_later_error_of_the_same_connection(self):
        await self.boot_audit()
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "k"}, chat_body("light", text("one")), self.key, close=False))
        await writer.drain()
        status, h = await read_head(reader)
        self.assertEqual(status, 200)
        self.assertIn("x-request-id", h)
        await read_body(reader, h)
        writer.write(b"GET /metrics HTTP/1.1\r\nHost: a\r\n\r\n")                 # no key: answered 401 before the request is even read
        await writer.drain()
        status, h2 = await read_head(reader)
        self.assertEqual(status, 401)
        self.assertNotIn("x-request-id", h2)
        writer.close()

    async def test_events_are_flushed_on_shutdown(self):
        sink = FakeSink()
        await self.boot_audit(sink, {"audit": {"flush_interval_s": 30}})
        z = await self.start_blocker("light", self.light, delay=0.8)
        r = await self.chat("light", text("D"), client="d", deadline=0.2)
        self.assertEqual(r.status, 504)
        await asyncio.sleep(0.1)
        self.assertEqual(sink.rows, [])                       # still buffered: the batch interval is 30 s
        await z
        app, self.app = self.app, None
        await app.stop()
        self.assertEqual(len(sink.find("deadline_expired", "queued")), 1)
        self.assertTrue(sink.closed)

    async def test_database_down_then_back(self):
        sink = FakeSink()
        sink.fail = True
        await self.boot_audit(sink)
        z = await self.start_blocker("light", self.light, delay=1.5)
        ids = []
        for i in range(3):
            r = await self.chat("light", text(f"D{i}"), client="d", deadline=0.2)
            self.assertEqual(r.status, 504)
            ids.append(r.headers["x-request-id"])
        await self.until(lambda: self.app.audit.spool.rows == 3, what="the rows to reach the spool")
        self.assertEqual(sink.rows, [])
        m = await self.metrics()
        self.assertEqual(m["dispatcher_audit_db_up"], 0)
        self.assertEqual(m["dispatcher_audit_events_spooled"], 3)
        self.assertEqual(m["dispatcher_audit_events_spooled_total"], 3)
        sink.fail = False
        await self.until(lambda: len(sink.rows) == 3 and self.app.audit.spool.rows == 0, timeout=5, what="the replay")
        self.assertEqual(sorted(r["request_id"] for r in sink.rows), sorted(ids))
        self.assertEqual(os.listdir(os.path.join(self.tmp, "spool")), [])
        m = await self.metrics()
        self.assertEqual((m["dispatcher_audit_db_up"], m["dispatcher_audit_events_logged_total"]), (1, 3))
        await z

    async def test_requests_are_not_slowed_while_the_database_hangs(self):
        sink = FakeSink()
        sink.hang = True
        await self.boot_audit(sink, {"audit": {"write_timeout_s": 0.5}})
        t0 = time.monotonic()
        for i in range(4):                                    # every one of these produces an audit row
            z = await self.start_blocker("light", self.light, delay=0.25)
            r = await self.chat("light", text(f"D{i}"), client="d", deadline=0.1)
            self.assertEqual(r.status, 504)
            self.assertLess(r.elapsed, 0.4)
            await z
        ok = await self.chat("light", text("fine"), client="f")
        self.assertEqual(ok.status, 200)
        self.assertLess(ok.elapsed, 0.6)
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertGreaterEqual(sink.calls, 1)                # the writer did try, and is stuck on it
        sink.hang = False                                     # the database comes back: nothing was lost
        await self.until(lambda: len(sink.find("deadline_expired", "queued")) == 4, timeout=8, what="rows after the hang")


class StubbornSink(FakeSink):
    """A sink whose write ignores cancellation while the server is frozen (a rollback that waits for the server); only abort() frees it."""

    def __init__(self):
        super().__init__()
        self.aborted = 0
        self.release = asyncio.Event()

    async def write_batch(self, rows):
        if self.hang:
            self.calls += 1
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    pass
            raise ConnectionError("connection killed")
        return await super().write_batch(rows)

    def abort(self):
        self.aborted += 1
        self.release.set()


class AuditLoggerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="audit-", dir=os.environ.get("DISPATCHER_TEST_TMP") or None)
        self.spool = os.path.join(self.tmp, "spool")
        self.sink = FakeSink()
        self.metrics = Metrics()
        self.loggers = []

    async def asyncTearDown(self):
        for lg in self.loggers:
            await lg.close(0.5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def logger(self, sink=None, **kw):
        opts = {"flush_interval_s": 0.02, "probe_interval_s": 0.1, "max_backoff_s": 0.1, "write_timeout_s": 0.3}
        opts.update(kw)
        lg = AuditLogger(sink or self.sink, self.spool, self.metrics, **opts)
        self.loggers.append(lg)
        return lg

    async def until(self, cond, timeout=5.0, what="condition"):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return
            await asyncio.sleep(0.01)
        self.fail(f"timed out waiting for {what}")

    def count(self, name, **labels):
        return self.metrics.value(name, **labels)

    async def test_rows_are_written_in_batches(self):
        lg = self.logger(batch_rows=10, flush_interval_s=5)
        await lg.start()
        for _ in range(25):
            lg.emit(row())
        await self.until(lambda: len(self.sink.rows) >= 20, what="two full batches")      # no waiting for the 5 s interval
        await self.until(lambda: len(self.sink.rows) == 25, timeout=8, what="the rest")
        self.assertEqual(self.count("dispatcher_audit_events_logged_total"), 25)

    async def test_buffer_overflow_drops_the_newest_and_counts(self):
        lg = self.logger(buffer_max=10)
        rows = [row(client=f"c{i}") for i in range(25)]
        for r in rows:                                        # no await in between: the writer cannot drain
            lg.emit(r)
        self.assertEqual(self.count("dispatcher_audit_events_dropped_total", reason="buffer_full"), 15)
        await lg.start()
        await self.until(lambda: len(self.sink.rows) == 10, what="the buffered rows")
        self.assertEqual([r["client_id"] for r in self.sink.rows], [f"c{i}" for i in range(10)])    # the oldest were kept

    async def test_emit_never_blocks_even_when_the_database_hangs(self):
        self.sink.hang = True
        lg = self.logger(buffer_max=1000, write_timeout_s=5)
        await lg.start()
        t0 = time.perf_counter()
        for _ in range(20000):
            lg.emit(row())
        self.assertLess(time.perf_counter() - t0, 2.0)
        self.assertGreater(self.count("dispatcher_audit_events_dropped_total", reason="buffer_full"), 18000)

    async def test_database_down_spools_then_replays_without_duplicates(self):
        self.sink.fail = True
        lg = self.logger()
        await lg.start()
        rows = [row(client=f"c{i}") for i in range(7)]
        for r in rows[:4]:
            lg.emit(r)
            await asyncio.sleep(0.05)
        for r in rows[4:]:
            lg.emit(r)
        await self.until(lambda: lg.spool.rows == 7, what="seven spooled rows")
        self.assertEqual(self.sink.rows, [])
        self.assertEqual(lg.db_up, 0)
        files = os.listdir(self.spool)
        self.assertTrue(files and all(f.endswith(".jsonl") for f in files))
        self.assertEqual(oct(os.stat(self.spool).st_mode & 0o777), "0o700")
        self.sink.fail = False
        await self.until(lambda: len(self.sink.rows) == 7 and lg.spool.rows == 0, what="the replay")
        self.assertEqual([r["client_id"] for r in self.sink.rows], [f"c{i}" for i in range(7)])    # oldest first
        self.assertEqual(os.listdir(self.spool), [])
        self.assertEqual(lg.db_up, 1)
        self.assertEqual(self.count("dispatcher_audit_events_logged_total"), 7)
        self.assertEqual(self.count("dispatcher_audit_events_spooled_total"), 7)

    async def test_a_commit_whose_answer_was_lost_is_not_duplicated(self):
        self.sink.lose_answer = True                          # rows are committed, the logger sees an error and spools them
        lg = self.logger()
        await lg.start()
        rows = [row(client=f"c{i}") for i in range(5)]
        for r in rows:
            lg.emit(r)
        await self.until(lambda: lg.spool.rows == 5 and self.sink.calls >= 2, what="spooled rows and a failed replay")
        self.sink.lose_answer = False
        await self.until(lambda: lg.spool.rows == 0, what="the replay to succeed")
        self.assertEqual(len(self.sink.rows), 5)              # the second insert of each row did nothing
        self.assertEqual(len({r["request_id"] for r in self.sink.rows}), 5)

    async def test_rows_the_database_refuses_for_good_are_dropped_and_counted(self):
        self.sink.refuse = lambda r: r["client_id"] == "poison"
        lg = self.logger()
        await lg.start()
        lg.emit(row(client="ok1"))
        lg.emit(row(client="poison"))
        lg.emit(row(client="ok2"))
        await self.until(lambda: len(self.sink.rows) == 2, what="the good rows")
        self.assertEqual(self.count("dispatcher_audit_events_rejected_total"), 1)
        self.assertEqual(self.count("dispatcher_audit_events_logged_total"), 2)
        self.assertEqual((lg.spool.rows, lg.db_up), (0, 1))   # the bad row does not block the queue behind it

    async def test_spool_is_bounded(self):
        self.sink.fail = True
        lg = self.logger(spool_max_bytes=3000)
        await lg.start()
        for i in range(40):
            lg.emit(row(client=f"c{i}"))
        await self.until(lambda: self.count("dispatcher_audit_events_spooled_total") + self.count("dispatcher_audit_events_dropped_total", reason="spool_full") == 40,
                         what="all rows spooled or counted as dropped")
        self.assertGreater(self.count("dispatcher_audit_events_dropped_total", reason="spool_full"), 20)
        self.assertLessEqual(sum(os.path.getsize(os.path.join(self.spool, f)) for f in os.listdir(self.spool)), 3000)
        self.assertGreater(lg.spool.rows, 0)

    async def test_spool_survives_a_restart(self):
        self.sink.fail = True
        lg = self.logger()
        await lg.start()
        for i in range(5):
            lg.emit(row(client=f"c{i}"))
        await self.until(lambda: lg.spool.rows == 5)
        await lg.close(0.5)
        seg = os.path.join(self.spool, sorted(os.listdir(self.spool))[0])
        with open(seg, "ab") as f:
            f.write(b"this is not json\n")                    # a damaged line is skipped, not fatal
        sink2 = FakeSink()
        lg2 = self.logger(sink2)
        await lg2.start()
        await self.until(lambda: len(sink2.rows) == 5 and lg2.spool.rows == 0, what="the replay after the restart")
        self.assertEqual(os.listdir(self.spool), [])

    async def test_close_with_a_hung_database_returns_and_keeps_the_rows(self):
        self.sink.hang = True
        lg = self.logger(write_timeout_s=30)
        await lg.start()
        for i in range(3):
            lg.emit(row(client=f"c{i}"))
        await asyncio.sleep(0.1)
        t0 = time.monotonic()
        await lg.close(0.5)
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertEqual(lg.spool.rows + len(self.sink.rows), 3)
        self.assertEqual(lg.spool.rows, 3)

    async def test_a_write_that_ignores_cancellation_is_abandoned_and_the_connection_killed(self):
        sink = StubbornSink()
        sink.hang = True
        lg = self.logger(sink, write_timeout_s=0.3)
        await lg.start()
        for i in range(2):
            lg.emit(row(client=f"c{i}"))
        await self.until(lambda: lg.spool.rows == 2 and sink.aborted >= 1, timeout=5, what="the stuck write to be abandoned")
        self.assertEqual(lg.db_up, 0)
        sink.hang = False
        await self.until(lambda: len(sink.rows) == 2 and lg.spool.rows == 0, timeout=5, what="the replay after the hang")

    async def test_spool_replays_oldest_segment_first(self):
        sp = Spool(self.spool, 1 << 30)
        sp.append([row(client="old")])
        sp.active = None                                      # force a new segment
        time.sleep(0.01)
        sp.append([row(client="new")])
        self.assertEqual(len(os.listdir(self.spool)), 2)
        got, tok = sp.peek(10)
        self.assertEqual([r["client_id"] for r in got], ["old"])
        sp.commit(tok)
        got, tok = sp.peek(10)
        self.assertEqual([r["client_id"] for r in got], ["new"])
        sp.commit(tok)
        self.assertEqual((sp.peek(10), os.listdir(self.spool)), (([], None), []))


class AuditConfigAndSecrets(unittest.TestCase):
    BASE = {"auth": {"key_files": ["/k"]}, "queues": {"LIGHT": {"upstream": "http://127.0.0.1:1", "models": ["a"]}}}

    def audit(self, **kw):
        return parse_config({**self.BASE, "audit": kw}).audit

    def test_off_by_default(self):
        self.assertFalse(parse_config(self.BASE).audit.enabled)

    def test_example_config_has_the_documented_audit_block(self):
        with mock.patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": "/run/credentials/dispatcher.service", "STATE_DIRECTORY": "/var/lib/axiworker/dispatcher"}):
            a = load_config(EXAMPLE).audit
        self.assertTrue(a.enabled)
        self.assertEqual((a.host, a.port, a.dbname, a.user, a.sslmode, a.application_name),
                         ("db.example.com", 5432, "llm_dispatcher", "llm_dispatcher", "verify-ca", "llm-dispatcher"))
        self.assertEqual(a.sslrootcert, "/run/credentials/dispatcher.service/db-ca.crt")          # the pinned server certificate
        self.assertEqual(a.password_file, "/run/credentials/dispatcher.service/dispatcher-pg.pass")
        self.assertEqual(a.spool, "/var/lib/axiworker/dispatcher/spool")

    def test_validation(self):
        ok = {"enabled": True, "host": "h", "dbname": "d", "user": "u", "password_file": "/p", "sslrootcert": "/ca", "spool": "/s"}
        self.assertEqual(self.audit(**ok).sslmode, "verify-ca")
        for k in ("host", "dbname", "user", "password_file", "spool"):
            with self.assertRaises(ConfigError, msg=k):
                self.audit(**{**ok, k: ""})
        for bad in ({"sslmode": "disable"}, {"sslmode": "prefer"}, {"sslrootcert": ""}, {"spool": "relative/dir"}, {"port": 0}, {"batch_rows": 0},
                    {"nonsense": 1}, {"enabled": "yes"}):
            with self.assertRaises(ConfigError, msg=str(bad)):
                self.audit(**{**ok, **bad})
        self.assertEqual(self.audit(**{**ok, "sslmode": "require", "sslrootcert": ""}).sslmode, "require")

    def test_password_file_is_read_and_never_shown(self):
        d = tempfile.mkdtemp(prefix="audit-pw-", dir=os.environ.get("DISPATCHER_TEST_TMP") or None)
        try:
            pw = "pw-" + secrets.token_hex(8)
            p = os.path.join(d, "pg.pass")
            with open(os.open(p, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
                f.write(pw + "\n")
            a = AuditCfg(enabled=True, host="h", dbname="d", user="u", password_file=p, sslrootcert="/ca", spool=os.path.join(d, "spool"))
            self.assertEqual(prepare_audit(a), pw)
            self.assertTrue(os.path.isdir(a.spool))
            missing = AuditCfg(enabled=True, host="h", dbname="d", user="u", password_file=os.path.join(d, "none"), sslrootcert="/ca", spool=a.spool)
            with self.assertRaises(ConfigError):
                prepare_audit(missing)
            open(p, "w").close()
            with self.assertRaises(ConfigError) as cm:
                prepare_audit(a)
            self.assertNotIn(pw, str(cm.exception))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_pg_sink_does_not_show_the_password(self):
        a = AuditCfg(enabled=True, host="h", dbname="d", user="u", password_file="/p", sslrootcert="/ca", spool="/s")
        sink = PgSink(a, "SECRET-PASSWORD-VALUE")
        self.assertNotIn("SECRET-PASSWORD-VALUE", repr(sink) + str(sink))

    def test_row_to_insert_parameters(self):
        r = row(event="cancel_requested", stage="running", ran_ms=1500.7, tokens_out=12, http_status=499)
        p = PgSink.params(r)
        self.assertEqual((p[1], p[2], p[10], p[11], p[12], p[13]), ("cancel_requested", "running", 1000, 1500, 12, 499))
        self.assertEqual(str(p[3]), r["request_id"])
        self.assertIsNotNone(p[0].tzinfo)                     # timestamps carry their zone
        for bad in ({"event": "made_up"}, {"stage": "later"}, {"request_id": "nope"}):
            with self.assertRaises((ValueError, KeyError, TypeError)):
                PgSink.params({**r, **bad})

    def test_event_text_fields_are_clipped(self):
        r = make_event("deadline_expired", "queued", uuid.uuid4(), "c" * 500, "LIGHT", model="m" * 500, detail="d" * 900)
        self.assertEqual((len(r["client_id"]), len(r["model"]), len(r["detail"])), (200, 200, 500))


# ---------------------------------------------------------------------------------------------------------------------------
# Real database. Off unless DISPATCHER_PG_TEST=1. The writer role can only INSERT, so rows are counted through a second, read-only login.
#   DISPATCHER_PG_AUDIT_JSON   file with the "audit" block of the config, plain paths (default: tests/pg_audit.example.json)
#   DISPATCHER_PG_READER_JSON  optional file with host, port, dbname, user, password_file, sslmode, sslrootcert of a login that may SELECT
#                              (member of llm_dispatcher_read); without it the tests only check that the writes succeed
# ---------------------------------------------------------------------------------------------------------------------------
PG = os.environ.get("DISPATCHER_PG_TEST") == "1"


def _load_json(env, default=None):
    path = os.environ.get(env)
    if not path:
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class PasswordFileModeWarning(unittest.TestCase):
    """The mode warning is for files anywhere else; systemd's private credentials directory is readable by the service only."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="auditmode-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.creds = os.path.join(self.tmp, "creds")
        os.mkdir(self.creds)

    def cfg(self, path):
        return AuditCfg(enabled=True, host="h", port=5432, dbname="d", user="u", password_file=path, sslmode="verify-ca",
                        sslrootcert="/ca", spool=os.path.join(self.tmp, "spool"), request_log=False)

    def pw(self, folder, mode):
        path = os.path.join(folder, "pg.pass")
        with open(path, "w") as f:
            f.write("synthetic\n")
        os.chmod(path, mode)
        return path

    def test_helper(self):
        inside, outside = self.pw(self.creds, 0o644), self.pw(self.tmp, 0o644)
        with mock.patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": self.creds}):
            self.assertTrue(_in_credentials_directory(inside))
            self.assertFalse(_in_credentials_directory(outside))
            self.assertFalse(_in_credentials_directory(self.creds + "-sibling/x"))
        env = {k: v for k, v in os.environ.items() if k != "CREDENTIALS_DIRECTORY"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(_in_credentials_directory(inside))

    def test_warning_only_outside_the_credentials_directory(self):
        inside, outside = self.pw(self.creds, 0o644), self.pw(self.tmp, 0o644)
        with mock.patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": self.creds}):
            with self.assertLogs("dispatcher.audit", level="WARNING") as cm:
                prepare_audit(self.cfg(outside))
            self.assertTrue(any("can be read by other users" in m for m in cm.output))
            with self.assertNoLogs("dispatcher.audit", level="WARNING"):
                prepare_audit(self.cfg(inside))


@unittest.skipUnless(PG, "set DISPATCHER_PG_TEST=1 to run the tests against a real PostgreSQL (see README)")
class RealDatabase(DispatcherTestCase):
    def audit_block(self):
        block = _load_json("DISPATCHER_PG_AUDIT_JSON")
        if block is None:
            with open(os.path.join(HERE, "pg_audit.example.json"), encoding="utf-8") as f:
                block = json.load(f)
        block = {k: v for k, v in block.items() if not k.startswith("_")}
        block.update({"enabled": True, "spool": os.path.join(self.tmp, "pg-spool"), "flush_interval_s": 0.1})
        return block

    def count(self, request_id):
        """Rows for a request, through the read-only login; None when no reader is configured."""
        r = _load_json("DISPATCHER_PG_READER_JSON")
        if r is None:
            return None
        import psycopg
        with open(r["password_file"], encoding="utf-8") as f:
            pw = f.readline().strip()
        kw = {"host": r["host"], "port": r.get("port", 5432), "dbname": r["dbname"], "user": r["user"], "password": pw,
              "sslmode": r.get("sslmode", "verify-ca"), "connect_timeout": 5}
        if r.get("sslrootcert"):
            kw["sslrootcert"] = r["sslrootcert"]
        with psycopg.connect(**kw) as c:
            return c.execute("SELECT count(*) FROM dispatcher.request_events WHERE request_id = %s", (request_id,)).fetchone()[0]

    async def test_rows_are_inserted_once_and_bad_rows_do_not_block_the_batch(self):
        a = AuditCfg(**{k: v for k, v in self.audit_block().items() if k in AuditCfg.__dataclass_fields__})
        sink = PgSink(a, prepare_audit(a))
        metrics = Metrics()
        lg = AuditLogger(sink, a.spool, metrics, flush_interval_s=0.05)
        await lg.start()
        try:
            good = [row(client="pg-test") for _ in range(3)]
            lg.emit(good[0])
            lg.emit(good[0])                                    # the same event twice (a replay): one row
            lg.emit(good[1])
            bad = dict(row(client="pg-test"), queue="NOT-A-QUEUE")       # violates the CHECK on queue
            lg.emit(bad)
            lg.emit(good[2])
            for ev, st in (("cancel_requested", "running"), ("upstream_aborted", "running"), ("client_disconnected", "queued")):
                lg.emit(row(event=ev, stage=st, client="pg-test", ran_ms=5, tokens_out=3, http_status=499))
            end = time.monotonic() + 15
            while time.monotonic() < end and metrics.value("dispatcher_audit_events_logged_total") + metrics.value("dispatcher_audit_events_rejected_total") < 8:
                await asyncio.sleep(0.05)
            self.assertEqual(metrics.value("dispatcher_audit_events_rejected_total"), 1)
            self.assertEqual(metrics.value("dispatcher_audit_events_logged_total"), 7)       # the duplicate counts as written, stored once
            self.assertEqual((lg.db_up, lg.spool.rows), (1, 0))
        finally:
            await lg.close(3)
        for r in good:
            n = await asyncio.to_thread(self.count, r["request_id"])
            self.assertIn(n, (None, 1))
            if n is not None:
                self.assertEqual(n, 1)
        n = await asyncio.to_thread(self.count, bad["request_id"])
        self.assertIn(n, (None, 0))

    async def test_dispatcher_logs_a_deadline_expiry_to_the_database(self):
        await self.boot({"audit": self.audit_block()})
        z = await self.start_blocker("light", self.light, delay=1.0)
        r = await self.chat("light", text("D"), client="pg-e2e", deadline=0.3)
        self.assertEqual(r.status, 504)
        rid = r.headers["x-request-id"]
        await self.until(lambda: self.app.audit.db_up == 1 and self.metrics_value("dispatcher_audit_events_logged_total") >= 1, timeout=15, what="the row to reach the database")
        n = await asyncio.to_thread(self.count, rid)
        self.assertIn(n, (None, 1))
        await z

    def metrics_value(self, name):
        return self.app.metrics.value(name)


if __name__ == "__main__":
    unittest.main()
