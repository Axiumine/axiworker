"""Per-request log and per-request speed metrics.

  * timings.extract(): the numbers llama-server reports at the end of an answer (non-streamed JSON, streamed chunks), the `usage`
    fallback, hostile values, bounded work
  * the Prometheus metrics (they work with the audit database off) and that the caller's answer is untouched
  * the request-log rows the dispatcher writes through the audit pipeline (fake sink): every outcome, ids and numbers only
  * the pipeline itself for these rows: spool and replay, idempotency, their own rate budget, room left for the audit events
  * schema.sql part 4 against the documented column contract
  * a real PostgreSQL (only with DISPATCHER_PG_TEST=1, see the README)
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import socket
import tempfile
import time
import unittest
import uuid
from datetime import datetime
from unittest import mock

import test_audit as ta
from helpers import DISP, LIGHT_PORT, DispatcherTestCase, FakeSink, build_request, chat_body, deep_merge, http, read_head
from mock_upstream import HOSTILE_TIMINGS, TIMINGS, USAGE

import timings
from audit import (INSERT_SQL, REQUEST_COLUMNS, REQUEST_SQL, AuditLogger, PgSink, Spool, is_request_row, make_event, make_request_row,
                   prepare_audit)
from config import AuditCfg, ConfigError, load_config, parse_config
from metrics import Metrics

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HOST = socket.gethostname()


def t(tag, tmode=None, delay=None, **opts):
    """A prompt for the mock: `[timings=<tmode>]` says what the answer reports about its own speed; other options (mode=spoof, status=500)
    are passed as they are."""
    s = tag
    if tmode:
        s += f" [timings={tmode}]"
    if delay is not None:
        s += f" [delay={delay}]"
    for k, v in opts.items():
        s += f" [{k}={v}]"
    return s


# ---------------------------------------------------------------------------------------------------------------------------
# timings.extract
# ---------------------------------------------------------------------------------------------------------------------------
# The shape of a real llama-server answer (b12303), as seen on 127.0.0.1:8091.
NON_STREAMED = (b'{"choices":[{"finish_reason":"length","index":0,"message":{"role":"assistant","content":"Hello, world"}}],'
                b'"created":1796751759,"model":"bonsai-8b-q1","system_fingerprint":"b12303-ba8becbe8","object":"chat.completion",'
                b'"usage":{"completion_tokens":8,"prompt_tokens":14,"total_tokens":22,"prompt_tokens_details":{"cached_tokens":3}},'
                b'"id":"chatcmpl-yBZmLSWM1rzxGXFvWBtduBgUIPYYiCtG","timings":{"cache_n":3,"prompt_n":11,"prompt_ms":10.127,'
                b'"prompt_per_token_ms":0.9206363636363637,"prompt_per_second":1086.205194035746,"predicted_n":8,"predicted_ms":23.496,'
                b'"predicted_per_token_ms":3.3565714285714283,"predicted_per_second":297.9230507320395}}')
STREAMED = (b'data: {"choices":[{"finish_reason":null,"index":0,"delta":{"content":","}}],"created":1796751759,"id":"chatcmpl-b",'
            b'"model":"bonsai-8b-q1","object":"chat.completion.chunk"}\n\n'
            b'data: {"choices":[{"finish_reason":"length","index":0,"delta":{}}],"created":1796751759,"id":"chatcmpl-b","model":"bonsai-8b-q1",'
            b'"object":"chat.completion.chunk","timings":{"cache_n":13,"prompt_n":1,"prompt_ms":2.809,"prompt_per_token_ms":2.809,'
            b'"prompt_per_second":355.99857600569595,"predicted_n":8,"predicted_ms":20.68,"predicted_per_token_ms":2.954285714285714,'
            b'"predicted_per_second":338.49129593810443}}\n\ndata: [DONE]\n\n')
STREAMED_USAGE = (b'data: {"choices":[{"finish_reason":"length","index":0,"delta":{}}],"id":"c","object":"chat.completion.chunk"}\n\n'
                  b'data: {"choices":[],"id":"c","object":"chat.completion.chunk","usage":{"completion_tokens":4,"prompt_tokens":14,'
                  b'"total_tokens":18,"prompt_tokens_details":{"cached_tokens":13}},"timings":{"cache_n":13,"prompt_n":1,"prompt_ms":3.099,'
                  b'"prompt_per_second":322.6847370119393,"predicted_n":4,"predicted_ms":8.623,"predicted_per_second":347.9067609880552}}\n\n'
                  b'data: [DONE]\n\n')


def answer(**top):
    return json.dumps({"choices": [{"message": {"content": "x"}}], **top}).encode()


class TimingsExtract(unittest.TestCase):
    def none_known(self, n):
        self.assertIsNone(n["source"])
        self.assertEqual([n[k] for k in timings.FIELDS], [None] * len(timings.FIELDS))

    def test_a_non_streamed_answer(self):
        n = timings.extract(NON_STREAMED)
        self.assertEqual(n["source"], "timings")
        self.assertEqual((n["prompt_tokens"], n["prompt_cached_tokens"], n["completion_tokens"]), (11, 3, 8))
        self.assertEqual((n["prefill_tps"], n["decode_tps"], n["prompt_ms"], n["predicted_ms"]), (1086.205, 297.923, 10.127, 23.496))

    def test_the_last_chunk_of_a_stream(self):
        n = timings.extract(STREAMED)
        self.assertEqual((n["source"], n["prompt_tokens"], n["prompt_cached_tokens"], n["completion_tokens"]), ("timings", 1, 13, 8))
        self.assertEqual((n["prefill_tps"], n["decode_tps"]), (355.999, 338.491))

    def test_the_usage_chunk_at_the_end_of_a_stream(self):
        n = timings.extract(STREAMED_USAGE)
        self.assertEqual((n["source"], n["prompt_tokens"], n["prompt_cached_tokens"], n["completion_tokens"]), ("timings", 1, 13, 4))
        self.assertEqual((n["prefill_tps"], n["decode_tps"]), (322.685, 347.907))

    def test_the_tail_is_enough_for_a_long_answer(self):
        long = NON_STREAMED.replace(b"Hello, world", b"x" * 3_000_000)
        n = timings.extract(long[-timings.TAIL_BYTES:])
        self.assertEqual((n["source"], n["prompt_tokens"], n["completion_tokens"]), ("timings", 11, 8))
        cut = long[-200:]                                        # the timings object itself is cut: nothing is believed
        self.assertIsNone(timings.extract(cut)["source"])

    def test_usage_is_the_fallback_and_has_no_speeds(self):
        no_timings = NON_STREAMED[:NON_STREAMED.index(b',"timings"')] + b"}"
        n = timings.extract(no_timings)
        self.assertEqual(n["source"], "usage")
        self.assertEqual((n["prompt_tokens"], n["prompt_cached_tokens"], n["completion_tokens"]), (11, 3, 8))     # 14 in the prompt, 3 cached
        self.assertEqual([n[k] for k in ("prefill_tps", "decode_tps", "prompt_ms", "predicted_ms")], [None] * 4)
        n = timings.extract(answer(usage={"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6}))
        self.assertEqual((n["source"], n["prompt_tokens"], n["prompt_cached_tokens"], n["completion_tokens"]), ("usage", 3, None, 3))

    def test_nothing_to_read(self):
        for tail in (b"", b"data: [DONE]\n\n", b'{"choices":[]}', answer(usage={}), answer(timings={}), answer(timings=[1, 2]), answer(timings="fast")):
            self.none_known(timings.extract(tail))

    def test_timings_without_numbers_fall_back_to_usage(self):
        n = timings.extract(answer(usage={"prompt_tokens": 5, "completion_tokens": 2}, timings={"prompt_n": "11", "predicted_n": [8], "prompt_ms": {}}))
        self.assertEqual((n["source"], n["prompt_tokens"], n["completion_tokens"]), ("usage", 5, 2))

    def test_not_a_number_and_infinity_are_ignored(self):
        n = timings.extract(json.dumps({"timings": HOSTILE_TIMINGS["nan"]}).encode())          # NaN, Infinity, -Infinity literals
        self.assertEqual((n["source"], n["prompt_tokens"], n["prompt_cached_tokens"], n["completion_tokens"]), ("timings", 11, None, 8))
        self.assertEqual([n[k] for k in ("prefill_tps", "decode_tps", "prompt_ms", "predicted_ms")], [None] * 4)

    def test_absurd_values_are_clamped(self):
        n = timings.extract(json.dumps({"timings": HOSTILE_TIMINGS["huge"]}).encode())
        self.assertEqual((n["prompt_tokens"], n["prompt_cached_tokens"], n["completion_tokens"]), (timings.MAX_TOKENS, timings.MAX_TOKENS, 5))
        self.assertEqual((n["prefill_tps"], n["decode_tps"]), (timings.MAX_TPS, timings.MAX_TPS))      # 10**400 does not even fit a float
        self.assertEqual((n["prompt_ms"], n["predicted_ms"]), (timings.MAX_MS, 12.5))
        n = timings.extract(answer(usage={"prompt_tokens": 10 ** 12, "completion_tokens": -7}))
        self.assertEqual((n["prompt_tokens"], n["completion_tokens"]), (timings.MAX_TOKENS, 0))

    def test_negative_values_become_zero_and_a_speed_needs_tokens(self):
        n = timings.extract(json.dumps({"timings": HOSTILE_TIMINGS["negative"]}).encode())
        self.assertEqual((n["prompt_tokens"], n["prompt_cached_tokens"], n["completion_tokens"]), (0, 0, 6))
        self.assertEqual((n["prefill_tps"], n["decode_tps"], n["prompt_ms"], n["predicted_ms"]), (None, 300.0, 0.0, 20.0))
        # a fully cached prompt: no prompt tokens, so no prefill speed even when the server says 0 or something else
        n = timings.extract(answer(timings={"prompt_n": 0, "cache_n": 40, "prompt_per_second": 5000.0, "predicted_n": 5, "predicted_per_second": 0.0}))
        self.assertEqual((n["prompt_tokens"], n["prefill_tps"], n["decode_tps"]), (0, None, None))

    def test_wrong_types_are_not_numbers(self):
        n = timings.extract(answer(timings={"prompt_n": True, "cache_n": "3", "predicted_n": 8.9, "predicted_per_second": False, "prompt_ms": None}))
        self.assertEqual((n["source"], n["prompt_tokens"], n["prompt_cached_tokens"], n["completion_tokens"], n["decode_tps"]), ("timings", None, None, 8, None))

    def test_oversized_and_deeply_nested_input_is_survived(self):
        self.none_known(timings.extract(b'{"timings":{"prompt_n":' + b"9" * 5000 + b"}}"))            # more digits than int() accepts
        self.none_known(timings.extract(b'{"timings":' + b'{"a":' * 3000 + b"1" + b"}" * 3000 + b"}"))   # deeper than the parser recurses
        self.none_known(timings.extract(b'{"timings":{"prompt_n":1,"x":"' + b"y" * 5000 + b'"}}'))       # larger than OBJECT_BYTES
        self.none_known(timings.extract(b"\xff\xfe\x00" * 6000))
        self.none_known(timings.extract(b'"timings"' + b" " * 20 + b":{" + b"}"))                      # too much white space before the colon

    def test_the_answer_text_cannot_fake_timings(self):
        """A quote inside a JSON string is escaped, so text of the model that looks like a timings object is never found."""
        spoof = 'he said: "timings": {"prompt_n": 999999, "predicted_n": 888888} and "usage": {"prompt_tokens": 555555}'
        only_text = json.dumps({"choices": [{"message": {"content": spoof}}]}).encode()
        self.none_known(timings.extract(only_text))
        real = json.dumps({"choices": [{"message": {"content": spoof}}], "timings": TIMINGS}).encode()
        n = timings.extract(real)
        self.assertEqual((n["prompt_tokens"], n["completion_tokens"]), (11, 8))
        # a stream: every event is JSON too
        event = b"data: " + json.dumps({"choices": [{"delta": {"content": spoof}}]}).encode() + b"\n\n"
        self.none_known(timings.extract(event * 3 + b"data: [DONE]\n\n"))

    def test_earlier_occurrences_are_tried_but_only_a_few(self):
        good = b'"timings":' + json.dumps(TIMINGS).encode()
        n = timings.extract(good + b',"timings":5,"timings":[1],"timings":"x"')
        self.assertEqual(n["prompt_tokens"], 11)
        self.none_known(timings.extract(good + b',"timings":5' * timings.MAX_CANDIDATES))

    def test_the_work_is_bounded(self):
        worst = [b'"timings":{' * 1500, b'"usage":{"timings":' * 900, (b'"timings"' + b" " * 8 + b":" + b" " * 8 + b"{") * 700, b"{" * 16000, b'"timings":{"a":[' * 1000]
        t0 = time.perf_counter()
        for blob in worst:
            for _ in range(20):
                timings.extract(blob[-timings.TAIL_BYTES:])
        self.assertLess(time.perf_counter() - t0, 1.0)                    # 100 extractions of the worst input: milliseconds each

    def test_the_numbers_are_plain_python_types(self):
        n = timings.extract(NON_STREAMED)
        for k in ("prompt_tokens", "prompt_cached_tokens", "completion_tokens"):
            self.assertIs(type(n[k]), int)
        for k in ("prefill_tps", "decode_tps", "prompt_ms", "predicted_ms"):
            self.assertIs(type(n[k]), float)
            self.assertTrue(math.isfinite(n[k]))


# ---------------------------------------------------------------------------------------------------------------------------
# metrics (no audit database at all)
# ---------------------------------------------------------------------------------------------------------------------------
class SpeedMetrics(DispatcherTestCase):
    async def total(self, name, queue="LIGHT"):
        return (await self.metrics()).get(f'{name}{{queue="{queue}"}}', 0)

    async def test_a_non_streamed_answer_is_counted_and_reaches_the_caller_unchanged(self):
        await self.boot()
        prompt = t("a", "full")
        r = await self.chat("light", prompt, client="m1")
        self.assertEqual(r.status, 200)
        direct = await http("POST", "/v1/chat/completions", key=self.up_light, port=LIGHT_PORT, body=chat_body("light", prompt))
        self.assertEqual(r.body, direct.body)                                    # byte for byte what the model said
        self.assertEqual(r.json()["timings"], TIMINGS)
        m = await self.metrics()
        self.assertEqual([m[f'dispatcher_{k}_total{{queue="LIGHT"}}'] for k in ("prompt_tokens", "prompt_cached_tokens", "completion_tokens")], [11, 3, 8])
        self.assertEqual(m['dispatcher_timings_missing_total{queue="LIGHT"}'], 0)
        self.assertEqual((m['dispatcher_prefill_tokens_per_second_count{queue="LIGHT"}'], m['dispatcher_prefill_tokens_per_second_sum{queue="LIGHT"}']), (1, 1047.6))
        self.assertEqual((m['dispatcher_decode_tokens_per_second_count{queue="LIGHT"}'], m['dispatcher_decode_tokens_per_second_sum{queue="LIGHT"}']), (1, 320))
        self.assertEqual(m['dispatcher_prefill_tokens_per_second_bucket{queue="LIGHT",le="1000"}'], 0)
        self.assertEqual(m['dispatcher_prefill_tokens_per_second_bucket{queue="LIGHT",le="2000"}'], 1)
        self.assertEqual(m['dispatcher_decode_tokens_per_second_bucket{queue="LIGHT",le="250"}'], 0)
        self.assertEqual(m['dispatcher_decode_tokens_per_second_bucket{queue="LIGHT",le="350"}'], 1)
        for k in ("prompt_tokens", "prompt_cached_tokens", "completion_tokens", "timings_missing"):
            self.assertEqual(m[f'dispatcher_{k}_total{{queue="HEAVY"}}'], 0)         # listed from the start, per queue

    async def test_a_streamed_answer_is_counted_and_reaches_the_caller_unchanged(self):
        await self.boot()
        for mode, expect in (("full", (11, 3, 8)), ("usage_chunk", (11, 3, 8))):
            before = await self.metrics()
            prompt = t("s", mode)
            r = await self.chat("light", prompt, client="m2", stream=True)
            self.assertEqual(r.status, 200)
            direct = await http("POST", "/v1/chat/completions", key=self.up_light, port=LIGHT_PORT, body=chat_body("light", prompt, True))
            self.assertEqual(r.body, direct.body)
            self.assertIn(b'"timings"', r.body)
            m = await self.metrics()
            got = [m[f'dispatcher_{k}_total{{queue="LIGHT"}}'] - before.get(f'dispatcher_{k}_total{{queue="LIGHT"}}', 0)
                   for k in ("prompt_tokens", "prompt_cached_tokens", "completion_tokens")]
            self.assertEqual(tuple(got), expect, mode)
            self.assertEqual(m['dispatcher_timings_missing_total{queue="LIGHT"}'], 0)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_decode_tokens_per_second_count{queue="LIGHT"}'], 2)

    async def test_answers_without_timings_use_usage_and_are_counted_as_missing(self):
        await self.boot()
        await self.chat("light", t("a"), client="m3")                       # the plain mock: usage 3 + 3, no timings
        m = await self.metrics()
        self.assertEqual([m[f'dispatcher_{k}_total{{queue="LIGHT"}}'] for k in ("prompt_tokens", "prompt_cached_tokens", "completion_tokens")], [3, 0, 3])
        self.assertEqual(m['dispatcher_timings_missing_total{queue="LIGHT"}'], 1)
        self.assertNotIn('dispatcher_prefill_tokens_per_second_count{queue="LIGHT"}', m)       # no speed was invented
        self.assertNotIn('dispatcher_decode_tokens_per_second_count{queue="LIGHT"}', m)
        await self.chat("light", t("b", "details"), client="m3", stream=True)           # usage with cached_tokens: 14 in the prompt, 3 cached
        m = await self.metrics()
        self.assertEqual([m[f'dispatcher_{k}_total{{queue="LIGHT"}}'] for k in ("prompt_tokens", "prompt_cached_tokens", "completion_tokens")], [3 + 11, 3, 3 + 8])
        await self.chat("light", t("c", "nousage"), client="m3")
        m = await self.metrics()
        self.assertEqual(m['dispatcher_timings_missing_total{queue="LIGHT"}'], 3)
        self.assertEqual(m['dispatcher_prompt_tokens_total{queue="LIGHT"}'], 14)       # nothing to add: nothing was added

    async def test_hostile_values_cannot_poison_the_metrics(self):
        await self.boot()
        for mode in ("nan", "huge", "types", "negative"):
            r = await self.chat("light", t(mode, mode), client="m4")
            self.assertEqual(r.status, 200)                                            # the caller still gets its answer
        m = await self.metrics()
        for name, value in m.items():
            self.assertTrue(math.isfinite(value), name)
            self.assertGreaterEqual(value, 0, name)
        self.assertEqual(m['dispatcher_prompt_tokens_total{queue="LIGHT"}'], 11 + timings.MAX_TOKENS + 11 + 0)   # nan, huge, types (usage: 14 - 3 cached), negative
        self.assertEqual(m['dispatcher_timings_missing_total{queue="LIGHT"}'], 1)                              # only "types" had no usable timings
        self.assertEqual(m['dispatcher_prefill_tokens_per_second_sum{queue="LIGHT"}'], timings.MAX_TPS)

    async def test_text_in_the_answer_cannot_fake_timings(self):
        await self.boot()
        await self.chat("light", t("a", mode="spoof"), client="m5")                          # no timings at all, but the text quotes some
        m = await self.metrics()
        self.assertEqual(m['dispatcher_prompt_tokens_total{queue="LIGHT"}'], 3)              # the plain usage, not 999999 or 555555
        self.assertEqual(m['dispatcher_timings_missing_total{queue="LIGHT"}'], 1)
        await self.chat("light", t("b", "full", mode="spoof"), client="m5", stream=True)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_prompt_tokens_total{queue="LIGHT"}'], 3 + 11)

    async def test_errors_and_unfinished_requests_are_not_counted(self):
        await self.boot(light_delay=3.0)
        r = await self.chat("light", t("a", status=500), client="m6")
        self.assertEqual(r.status, 500)
        r = await self.chat("light", t("b", "full"), client="m6", deadline=0.3)               # aborted at the deadline: no answer, no timings
        self.assertEqual(r.status, 504)
        m = await self.metrics()
        for k in ("prompt_tokens", "prompt_cached_tokens", "completion_tokens", "timings_missing"):
            self.assertEqual(m[f'dispatcher_{k}_total{{queue="LIGHT"}}'], 0, k)
        self.assertNotIn('dispatcher_prefill_tokens_per_second_count{queue="LIGHT"}', m)

    async def test_total_seconds_is_the_wait_plus_the_service_time(self):
        await self.boot(light_delay=0.3)
        z = await self.start_blocker("light", self.light, delay=0.5)
        r = await self.chat("light", t("a", "full"), client="m7")
        await z
        self.assertEqual(r.status, 200)
        m = await self.metrics()
        total, count = m['dispatcher_request_total_seconds_sum{queue="LIGHT"}'], m['dispatcher_request_total_seconds_count{queue="LIGHT"}']
        wait = sum(v for k, v in m.items() if k.startswith('dispatcher_queue_wait_seconds_sum{queue="LIGHT"'))
        service = m['dispatcher_service_seconds_sum{queue="LIGHT"}']
        self.assertEqual(count, 2)
        self.assertAlmostEqual(total, wait + service, delta=0.002)
        self.assertGreater(total, 0.5 + 0.3)                                                   # the second request waited for the blocker
        self.assertEqual(m['dispatcher_request_total_seconds_bucket{queue="LIGHT",le="0.1"}'], 0)
        self.assertEqual(m['dispatcher_request_total_seconds_bucket{queue="LIGHT",le="2"}'], 2)

    async def test_bucket_edges(self):
        await self.boot()
        await self.chat("light", t("a", "full"), client="m8")
        r = await http("GET", "/metrics", key=self.key)
        text_ = r.body.decode()

        def edges(name):
            return [float(e) for e in re.findall(rf'^{name}_bucket{{queue="LIGHT",le="([0-9.]+)"}}', text_, re.M)]
        self.assertEqual(edges("dispatcher_prefill_tokens_per_second"), [50, 100, 250, 500, 1000, 2000, 3000, 4000, 5000, 6000, 8000, 12000, 20000])
        self.assertEqual(edges("dispatcher_decode_tokens_per_second"), [5, 10, 20, 40, 80, 120, 160, 200, 250, 300, 350, 400, 500, 750, 1000])
        self.assertEqual(edges("dispatcher_request_total_seconds"), [0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, 1800])
        for name, typ in (("dispatcher_prompt_tokens_total", "counter"), ("dispatcher_prompt_cached_tokens_total", "counter"),
                          ("dispatcher_completion_tokens_total", "counter"), ("dispatcher_timings_missing_total", "counter"),
                          ("dispatcher_prefill_tokens_per_second", "histogram"), ("dispatcher_decode_tokens_per_second", "histogram"),
                          ("dispatcher_request_total_seconds", "histogram")):
            self.assertIn(f"# TYPE {name} {typ}", text_)

    async def test_the_metrics_work_with_the_audit_log_off_and_with_request_log_on_but_audit_off(self):
        await self.boot({"audit": {"request_log": True}})                                      # request_log is only effective with audit.enabled
        self.assertFalse(self.app.audit.enabled)
        self.assertFalse(self.app.audit.request_log)
        r = await self.chat("light", t("a", "full"), client="m9")
        self.assertEqual(r.status, 200)
        self.assertEqual(await self.total("dispatcher_completion_tokens_total"), 8)

    async def test_the_access_log_line_has_numbers_only(self):
        await self.boot()
        with self.assertLogs("dispatcher", level="INFO") as cm:
            await self.chat("light", t("PROMPT-SECRET-TEXT", "full"), client="m10")
        line = next(x for x in cm.output if "outcome=served" in x)
        self.assertIn("prompt_tokens=11 cached=3 completion_tokens=8 prefill_tps=1047.6 decode_tps=320.0", line)
        self.assertNotIn("PROMPT-SECRET-TEXT", line)


# ---------------------------------------------------------------------------------------------------------------------------
# the rows the dispatcher writes
# ---------------------------------------------------------------------------------------------------------------------------
ROW_KEYS = {"kind", "ts", "request_id", "client_id", "queue", "model", "priority", "stream", "outcome", "http_status", "enqueued_at", "waited_ms",
            "ran_ms", "total_ms", "prompt_tokens", "prompt_cached_tokens", "completion_tokens", "prefill_tps", "decode_tps", "prompt_ms",
            "predicted_ms", "host"}


class RequestLog(DispatcherTestCase):
    async def boot_log(self, overrides=None, sink=None, **kw):
        self.sink = sink or FakeSink()
        return await self.boot(deep_merge({"audit": {"request_log": True}}, overrides or {}), sink=self.sink, **kw)

    async def row(self, request_id, timeout=4.0):
        await self.until(lambda: self.sink.find_request(request_id), timeout=timeout, what="the request-log row")
        (r,) = self.sink.find_request(request_id)
        return r

    async def test_a_served_request_has_one_row_with_ids_and_numbers_only(self):
        await self.boot_log(light_delay=0.3)
        r = await self.chat("light", t("PROMPT-SECRET-TEXT", "full"), client="rl-1")
        self.assertEqual(r.status, 200)
        rid = r.headers["x-request-id"]
        row = await self.row(rid)
        self.assertEqual(set(row), ROW_KEYS)
        self.assertEqual((row["client_id"], row["queue"], row["model"], row["priority"], row["stream"], row["outcome"], row["http_status"]),
                         ("rl-1", "LIGHT", "light", 1, False, "served", 200))
        self.assertLess(row["waited_ms"], 250)
        self.assertGreaterEqual(row["ran_ms"], 250)
        self.assertLess(row["ran_ms"], 1500)
        self.assertEqual(row["total_ms"], row["waited_ms"] + row["ran_ms"])
        self.assertEqual((row["prompt_tokens"], row["prompt_cached_tokens"], row["completion_tokens"]), (11, 3, 8))
        self.assertEqual((row["prefill_tps"], row["decode_tps"], row["prompt_ms"], row["predicted_ms"]), (1047.6, 320.0, 10.5, 25.0))
        self.assertEqual(row["host"], HOST)
        enq, ts = datetime.fromisoformat(row["enqueued_at"]), datetime.fromisoformat(row["ts"])
        self.assertIsNotNone(enq.tzinfo)
        self.assertLessEqual(enq, ts)
        self.assertLess((ts - enq).total_seconds(), 3)
        self.assertEqual(self.sink.rows, [])                                    # a normal request is not an audit event
        blob = json.dumps(self.sink.requests)
        for secret in ("PROMPT-SECRET-TEXT", "answer to", self.key, self.key_job, self.up_light, self.up_heavy):
            self.assertNotIn(secret, blob)

    async def test_the_waiting_time_is_in_the_row(self):
        await self.boot_log(light_delay=0.2)
        z = await self.start_blocker("light", self.light, delay=0.6)
        r = await self.chat("light", t("a", "full"), client="rl-2")
        await z
        row = await self.row(r.headers["x-request-id"])
        self.assertGreaterEqual(row["waited_ms"], 400)
        self.assertGreaterEqual(row["ran_ms"], 150)
        self.assertEqual(row["total_ms"], row["waited_ms"] + row["ran_ms"])
        self.assertAlmostEqual(row["total_ms"] / 1000, r.elapsed, delta=0.15)       # what the caller saw
        await self.until(lambda: len(self.sink.requests) == 2, what="the row of the blocker")       # it has its own row

    async def test_streamed_requests(self):
        await self.boot_log(light_delay=0.3)
        for mode, expect in (("full", (11, 3, 8, 1047.6, 320.0)), ("usage_chunk", (11, 3, 8, 1047.6, 320.0))):
            r = await self.chat("light", t("s", mode), client="rl-3", stream=True)
            row = await self.row(r.headers["x-request-id"])
            self.assertEqual((row["stream"], row["outcome"], row["http_status"]), (True, "served", 200), mode)
            self.assertEqual((row["prompt_tokens"], row["prompt_cached_tokens"], row["completion_tokens"], row["prefill_tps"], row["decode_tps"]), expect)
            self.assertGreaterEqual(row["ran_ms"], 250)

    async def test_without_timings_the_tokens_come_from_usage_and_the_speeds_are_empty(self):
        await self.boot_log()
        r = await self.chat("light", t("a"), client="rl-4")
        row = await self.row(r.headers["x-request-id"])
        self.assertEqual((row["prompt_tokens"], row["prompt_cached_tokens"], row["completion_tokens"]), (3, None, 3))
        self.assertEqual([row[k] for k in ("prefill_tps", "decode_tps", "prompt_ms", "predicted_ms")], [None] * 4)
        self.assertEqual((await self.metrics())['dispatcher_timings_missing_total{queue="LIGHT"}'], 1)
        r = await self.chat("light", t("b", "nousage"), client="rl-4", stream=True)
        row = await self.row(r.headers["x-request-id"])
        self.assertEqual([row[k] for k in ("prompt_tokens", "prompt_cached_tokens", "completion_tokens", "prefill_tps")], [None] * 4)
        self.assertEqual(row["outcome"], "served")

    async def test_hostile_numbers_never_reach_a_row_as_anything_but_plain_numbers(self):
        await self.boot_log()
        for mode in ("nan", "huge", "types", "negative"):
            r = await self.chat("light", t(mode, mode), client="rl-5")
            row = await self.row(r.headers["x-request-id"])
            for k in ("prompt_tokens", "prompt_cached_tokens", "completion_tokens"):
                self.assertTrue(row[k] is None or (type(row[k]) is int and 0 <= row[k] <= timings.MAX_TOKENS), (mode, k, row[k]))
            for k in ("prefill_tps", "decode_tps", "prompt_ms", "predicted_ms"):
                self.assertTrue(row[k] is None or (type(row[k]) is float and math.isfinite(row[k]) and row[k] >= 0), (mode, k, row[k]))
            PgSink.statement(row)                                                         # and each one can be inserted

    async def test_a_request_dropped_in_the_queue(self):
        await self.boot_log()
        z = await self.start_blocker("light", self.light, delay=0.8)
        r = await self.chat("light", t("PROMPT-SECRET-TEXT"), client="rl-6", deadline=0.3)
        self.assertEqual(r.status, 504)
        row = await self.row(r.headers["x-request-id"])
        self.assertEqual((row["outcome"], row["http_status"], row["ran_ms"], row["prompt_tokens"], row["completion_tokens"]), ("dropped", 504, None, None, None))
        self.assertGreaterEqual(row["waited_ms"], 250)
        self.assertEqual(row["total_ms"], row["waited_ms"])
        await self.until(lambda: self.sink.find("deadline_expired", "queued"), what="the audit event")          # the event is still written
        await z

    async def test_a_request_dropped_while_the_model_works(self):
        await self.boot_log(light_delay=5.0)
        r = await self.chat("light", t("D", "full"), client="rl-7", deadline=0.5)
        self.assertEqual(r.status, 504)
        row = await self.row(r.headers["x-request-id"])
        self.assertEqual((row["outcome"], row["http_status"], row["prompt_tokens"], row["decode_tps"]), ("dropped", 504, None, None))
        self.assertGreaterEqual(row["ran_ms"], 300)
        self.assertLess(row["ran_ms"], 2500)
        self.assertEqual(row["total_ms"], row["waited_ms"] + row["ran_ms"])
        await self.until(lambda: self.sink.find("deadline_expired", "running"), what="the audit event")

    async def test_cancel_disconnect_and_a_stream_cut_by_the_deadline(self):
        await self.boot_log(light_delay=3.0)
        rid = str(uuid.uuid4())
        task = asyncio.ensure_future(self.chat("light", t("c"), client="rl-8", headers={"X-Request-Id": rid}))
        await self.until(lambda: self.light.cur == 1)
        await http("DELETE", f"/v1/requests/{rid}", key=self.key)
        self.assertEqual((await task).status, 499)
        row = await self.row(rid)
        self.assertEqual((row["outcome"], row["http_status"]), ("dropped", 499))
        self.assertIsNotNone(row["ran_ms"])
        await self.until(lambda: self.light.cur == 0)
        # the caller hangs up while the model works
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        rid2 = str(uuid.uuid4())
        writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "rl-8", "X-Request-Id": rid2}, chat_body("light", t("g")), self.key))
        await writer.drain()
        await self.until(lambda: self.light.cur == 1)
        writer.close()
        row = await self.row(rid2)
        self.assertEqual((row["outcome"], row["http_status"]), ("dropped", None))                 # nothing reached the caller
        # a stream that the deadline cuts: its 200 had been sent
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "rl-8", "X-Deadline-S": "0.8"}, chat_body("light", t("h"), True), self.key))
        await writer.drain()
        status, headers = await read_head(reader)
        await asyncio.wait_for(reader.read(-1), 5)
        writer.close()
        row = await self.row(headers["x-request-id"])
        self.assertEqual((row["outcome"], row["http_status"], row["stream"]), ("dropped", 200, True))

    async def test_upstream_errors_are_errors(self):
        await self.boot_log({"queues": {"LIGHT": {"upstream_timeout_s": 0.4}}}, light_delay=2.0)
        for status in (500, 400):
            r = await self.chat("light", t("e", status=status), client="rl-9")
            self.assertEqual(r.status, status)
            row = await self.row(r.headers["x-request-id"])
            self.assertEqual((row["outcome"], row["http_status"], row["prompt_tokens"]), ("error", status, None), status)
        r = await self.chat("light", t("slow", "full"), client="rl-9")                          # the model takes longer than upstream_timeout_s
        self.assertEqual(r.status, 504)
        row = await self.row(r.headers["x-request-id"])
        self.assertEqual((row["outcome"], row["http_status"]), ("error", 504))
        self.assertGreaterEqual(row["ran_ms"], 300)
        self.assertEqual((await self.metrics())['dispatcher_timings_missing_total{queue="LIGHT"}'], 0)

    async def test_the_second_queue_and_the_class(self):
        await self.boot_log()
        r = await self.chat("heavy", t("a", "full"), client="job:repo", key=self.key_job)
        row = await self.row(r.headers["x-request-id"])
        self.assertEqual((row["queue"], row["model"], row["priority"], row["client_id"]), ("HEAVY", "heavy", 2, "job:repo"))

    async def test_a_failure_in_the_bookkeeping_never_reaches_the_caller(self):
        await self.boot_log()
        import dispatcher
        with mock.patch.object(timings, "extract", side_effect=RuntimeError("boom")):             # the numbers cannot be read
            r = await self.chat("light", t("a", "full"), client="rl-13")
        self.assertEqual((r.status, r.json()["timings"]), (200, TIMINGS))
        row = await self.row(r.headers["x-request-id"])                                           # the row is still written, without numbers
        self.assertEqual((row["outcome"], row["prompt_tokens"], row["decode_tps"]), ("served", None, None))
        with mock.patch.object(dispatcher, "make_request_row", side_effect=RuntimeError("boom")):  # the row cannot be built
            r = await self.chat("light", t("b", "full"), client="rl-13")
        self.assertEqual(r.status, 200)
        self.assertEqual(await self.metrics_value('dispatcher_completion_tokens_total{queue="LIGHT"}'), 8)
        self.assertEqual((await self.chat("light", t("c", "full"), client="rl-13")).status, 200)    # and the dispatcher goes on

    async def test_off_unless_asked_for(self):
        sink = FakeSink()
        await self.boot(sink=sink)                                                               # audit on, request_log not set
        r = await self.chat("light", t("a", "full"), client="rl-10")
        self.assertEqual(r.status, 200)
        await asyncio.sleep(0.4)
        self.assertEqual((sink.requests, sink.rows), ([], []))
        self.assertEqual(await self.metrics_value('dispatcher_completion_tokens_total{queue="LIGHT"}'), 8)     # the metrics do not depend on it

    async def metrics_value(self, key):
        return (await self.metrics())[key]

    async def test_requests_are_not_slowed_while_the_database_hangs(self):
        sink = FakeSink()
        sink.hang = True
        await self.boot_log({"audit": {"write_timeout_s": 0.5}}, sink=sink, light_delay=0.05)
        t0 = time.monotonic()
        for i in range(12):
            r = await self.chat("light", t(f"r{i}", "full"), client=f"rl-{i}")
            self.assertEqual(r.status, 200)
            self.assertLess(r.elapsed, 0.5)
        self.assertLess(time.monotonic() - t0, 4.0)
        sink.hang = False                                                                        # the database comes back: nothing was lost
        await self.until(lambda: len(sink.requests) == 12, timeout=10, what="the rows after the hang")

    async def test_database_down_then_back(self):
        sink = FakeSink()
        sink.fail = True
        await self.boot_log(sink=sink)
        ids = []
        for i in range(3):
            r = await self.chat("light", t(f"d{i}", "full"), client="rl-11")
            ids.append(r.headers["x-request-id"])
        await self.until(lambda: self.app.audit.spool.rows == 3, what="the rows to reach the spool")
        self.assertEqual(sink.requests, [])
        sink.fail = False
        await self.until(lambda: len(sink.requests) == 3 and self.app.audit.spool.rows == 0, timeout=5, what="the replay")
        self.assertEqual(sorted(r["request_id"] for r in sink.requests), sorted(ids))
        self.assertEqual(os.listdir(os.path.join(self.tmp, "spool")), [])
        m = await self.metrics()
        self.assertEqual(m["dispatcher_audit_events_logged_total"], 3)

    async def test_requests_are_flushed_on_shutdown(self):
        sink = FakeSink()
        await self.boot_log({"audit": {"flush_interval_s": 30}}, sink=sink)
        r = await self.chat("light", t("a", "full"), client="rl-12")
        await asyncio.sleep(0.1)
        self.assertEqual(sink.requests, [])                                                      # still buffered
        app, self.app = self.app, None
        await app.stop()
        self.assertEqual([x["request_id"] for x in sink.requests], [r.headers["x-request-id"]])

    async def test_the_rate_budget_belongs_to_the_key_file_and_is_not_the_audit_budget(self):
        await self.boot_log({"audit": {"request_log_rate_per_min": 3, "key_rate_per_min": 300}}, light_delay=0.05)
        for i in range(5):
            await self.chat("light", t(f"ci{i}"), client=f"job:r{i}", key=self.key_job)             # the job key file: 3 rows, 2 refused
        for i in range(2):
            await self.chat("light", t(f"cl{i}"), client=f"cl{i}")                                # the claude key file: its own budget
        await self.until(lambda: len(self.sink.requests) == 5, what="the rows within the budget")
        await asyncio.sleep(0.3)
        self.assertEqual(sorted(r["client_id"] for r in self.sink.requests), ["cl0", "cl1", "job:r0", "job:r1", "job:r2"])
        m = await self.metrics()
        self.assertEqual(m["dispatcher_request_log_rate_limited_total"], 2)
        self.assertEqual(m["dispatcher_audit_events_rate_limited_total"], 0)
        # a flood of request rows does not take the budget of the audit events: a deadline expiry is still written
        z = await self.start_blocker("light", self.light, delay=0.6)
        r = await self.chat("light", t("late"), client="victim", deadline=0.2)
        self.assertEqual(r.status, 504)
        await z
        await self.until(lambda: self.sink.find("deadline_expired", "queued"), what="the audit event")


# ---------------------------------------------------------------------------------------------------------------------------
# the pipeline for these rows
# ---------------------------------------------------------------------------------------------------------------------------
def request_row(client="c", **kw):
    numbers = {"prompt_tokens": 11, "prompt_cached_tokens": 3, "completion_tokens": 8, "prefill_tps": 1047.6, "decode_tps": 320.0,
               "prompt_ms": 10.5, "predicted_ms": 25.0}
    args = dict(model="light", priority=1, stream=False, outcome="served", http_status=200, enqueued_at=time.time() - 2, waited_ms=1500, ran_ms=500,
                numbers=numbers, host=HOST)
    args.update(kw)
    return make_request_row(uuid.uuid4(), client, "LIGHT", **args)


def event_row(client="c", **kw):
    return make_event("deadline_expired", "queued", uuid.uuid4(), client, "LIGHT", model="light", priority=1, enqueued_at=time.time() - 1,
                      deadline_at=time.time(), waited_ms=1000, **kw)


class RowBuilding(unittest.TestCase):
    def test_the_row_is_numbers_and_ids(self):
        r = request_row()
        self.assertEqual(set(r), ROW_KEYS)
        self.assertTrue(is_request_row(r))
        self.assertFalse(is_request_row(event_row()))
        self.assertEqual((r["waited_ms"], r["ran_ms"], r["total_ms"]), (1500, 500, 2000))
        json.dumps(r, allow_nan=False)                                                  # plain JSON: no NaN, no Infinity

    def test_a_request_that_never_ran(self):
        r = request_row(outcome="dropped", http_status=504, ran_ms=None, numbers=None)
        self.assertEqual((r["ran_ms"], r["total_ms"], r["prompt_tokens"], r["prefill_tps"]), (None, 1500, None, None))

    def test_clamping_and_clipping(self):
        r = request_row(client="c" * 500, model="m" * 500, waited_ms=-5, ran_ms=10 ** 15, stream=1)
        self.assertEqual((len(r["client_id"]), len(r["model"]), r["waited_ms"], r["ran_ms"], r["total_ms"], r["stream"]),
                         (200, 200, 0, 2_000_000_000, 2_000_000_000, True))
        self.assertEqual(request_row(client="")["client_id"], "unknown")

    def test_insert_parameters_follow_the_column_order(self):
        r = request_row()
        sql, p = PgSink.statement(r)
        self.assertEqual(sql, REQUEST_SQL)
        got = dict(zip(REQUEST_COLUMNS, p, strict=True))
        self.assertEqual((got["request_id"], got["client_id"], got["queue"], got["model"], got["priority"], got["stream"], got["outcome"], got["http_status"]),
                         (uuid.UUID(r["request_id"]), "c", "LIGHT", "light", 1, False, "served", 200))
        self.assertEqual((got["waited_ms"], got["ran_ms"], got["total_ms"], got["prompt_tokens"], got["prompt_cached_tokens"], got["completion_tokens"]),
                         (1500, 500, 2000, 11, 3, 8))
        self.assertEqual((got["prefill_tps"], got["decode_tps"], got["prompt_ms"], got["predicted_ms"], got["host"]), (1047.6, 320.0, 10.5, 25.0, HOST))
        self.assertIsNotNone(got["ts"].tzinfo)
        self.assertIsNotNone(got["enqueued_at"].tzinfo)
        self.assertEqual(len(p), len(REQUEST_COLUMNS))
        self.assertIn("ON CONFLICT DO NOTHING", REQUEST_SQL)
        self.assertNotIn("ON CONFLICT (", REQUEST_SQL)                                  # a conflict target would need SELECT
        self.assertEqual(PgSink.statement(event_row())[0], INSERT_SQL)                   # old rows (an old spool) are events

    def test_a_row_that_can_never_be_inserted_is_refused_before_the_database(self):
        for bad in ({"outcome": "weird"}, {"stream": "yes"}, {"request_id": "nope"}, {"prompt_tokens": "11"}, {"waited_ms": True},
                    {"decode_tps": "fast"}, {"ts": "yesterday"}, {"enqueued_at": None}):
            with self.assertRaises((ValueError, KeyError, TypeError), msg=str(bad)):
                PgSink.statement({**request_row(), **bad})
        with self.assertRaises(KeyError):
            PgSink.statement({k: v for k, v in request_row().items() if k != "host"})


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="reqlog-", dir=os.environ.get("DISPATCHER_TEST_TMP") or None)
        self.spool = os.path.join(self.tmp, "spool")
        self.sink = FakeSink()
        self.metrics = Metrics()
        self.loggers = []

    async def asyncTearDown(self):
        for lg in self.loggers:
            await lg.close(0.5)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def logger(self, sink=None, **kw):
        opts = {"flush_interval_s": 0.02, "probe_interval_s": 0.1, "max_backoff_s": 0.1, "write_timeout_s": 0.3, "request_log": True}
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

    async def test_rows_of_both_kinds_go_to_the_sink(self):
        lg = self.logger()
        await lg.start()
        for i in range(3):
            lg.emit(request_row(client=f"r{i}"))
            lg.emit(event_row(client=f"e{i}"))
        await self.until(lambda: len(self.sink.requests) == 3 and len(self.sink.rows) == 3, what="both kinds")
        await asyncio.sleep(0.1)
        self.assertEqual([r["client_id"] for r in self.sink.requests], ["r0", "r1", "r2"])
        self.assertEqual(self.count("dispatcher_audit_events_logged_total"), 6)

    async def test_the_database_down_spools_and_replays_both_kinds_without_duplicates(self):
        self.sink.fail = True
        lg = self.logger()
        await lg.start()
        rows = [request_row(client=f"r{i}") for i in range(5)] + [event_row(client=f"e{i}") for i in range(2)]
        for r in rows:
            lg.emit(r)
        await self.until(lambda: lg.spool.rows == 7, what="seven spooled rows")
        lg.emit(rows[0])                                                         # the same request row again (a retry)
        self.sink.fail = False
        await self.until(lambda: len(self.sink.requests) == 5 and len(self.sink.rows) == 2 and lg.spool.rows == 0, what="the replay")
        await asyncio.sleep(0.2)
        self.assertEqual(len(self.sink.requests), 5)                             # idempotent: the repeated row was swallowed
        self.assertEqual(os.listdir(self.spool), [])
        self.assertEqual(lg.db_up, 1)

    async def test_a_commit_whose_answer_was_lost_is_not_duplicated(self):
        self.sink.lose_answer = True
        lg = self.logger()
        await lg.start()
        for i in range(4):
            lg.emit(request_row(client=f"r{i}"))
        await self.until(lambda: lg.spool.rows == 4 and self.sink.calls >= 2, what="spooled rows and a failed replay")
        self.sink.lose_answer = False
        await self.until(lambda: lg.spool.rows == 0, what="the replay to succeed")
        self.assertEqual(len(self.sink.requests), 4)
        self.assertEqual(len({r["request_id"] for r in self.sink.requests}), 4)

    async def test_a_spool_survives_a_restart(self):
        self.sink.fail = True
        lg = self.logger()
        await lg.start()
        for i in range(4):
            lg.emit(request_row(client=f"r{i}"))
        await self.until(lambda: lg.spool.rows == 4)
        await lg.close(0.5)
        sink2 = FakeSink()
        lg2 = self.logger(sink2)
        await lg2.start()
        await self.until(lambda: len(sink2.requests) == 4 and lg2.spool.rows == 0, what="the replay after the restart")

    async def test_rows_the_database_refuses_for_good_are_dropped_and_counted(self):
        self.sink.refuse = lambda r: r["client_id"] == "poison"
        lg = self.logger()
        await lg.start()
        lg.emit(request_row(client="ok1"))
        lg.emit(request_row(client="poison"))
        lg.emit(event_row(client="ok2"))
        await self.until(lambda: len(self.sink.requests) == 1 and len(self.sink.rows) == 1, what="the good rows")
        self.assertEqual(self.count("dispatcher_audit_events_rejected_total"), 1)
        self.assertEqual((lg.spool.rows, lg.db_up), (0, 1))

    async def test_request_rows_leave_room_for_audit_events_in_the_buffer(self):
        lg = self.logger(buffer_max=100)
        for i in range(200):                                                      # no await: the writer cannot drain
            lg.emit(request_row(client=f"r{i}"))
        self.assertEqual(len(lg.buffer), 75)
        self.assertEqual(self.count("dispatcher_audit_events_dropped_total", reason="buffer_full"), 125)
        for i in range(30):
            lg.emit(event_row(client=f"e{i}"))
        self.assertEqual(len(lg.buffer), 100)                                    # the 25 events that fit; the buffer itself is still bounded
        self.assertEqual(self.count("dispatcher_audit_events_dropped_total", reason="buffer_full"), 125 + 5)
        self.assertEqual(sum(1 for r in lg.buffer if not is_request_row(r)), 25)

    async def test_request_rows_leave_room_for_audit_events_in_the_spool(self):
        sp = Spool(self.spool, 12000)
        written, dropped = sp.append([request_row(client=f"r{i}") for i in range(100)])
        self.assertGreater(dropped, 0)
        self.assertLessEqual(sp.bytes, 9000)                                     # 75 % of 12000
        room = sp.append([event_row(client=f"e{i}") for i in range(5)])
        self.assertEqual(room, (5, 0))                                           # the events still fit
        self.assertLessEqual(sp.bytes, 12000)
        self.assertEqual(sp.append([request_row()]), (0, 1))                     # but not another request row
        got, tok = sp.peek(1000)
        self.assertEqual(len(got), sp.rows)
        self.assertEqual(sum(1 for r in got if not is_request_row(r)), 5)

    async def test_the_two_rate_budgets_are_separate(self):
        lg = self.logger(key_rate_per_min=2, request_rate_per_min=3)
        await lg.start()
        for i in range(5):
            lg.emit(request_row(client=f"r{i}"), "/keys/job.key")
            lg.emit(event_row(client=f"e{i}"), "/keys/job.key")
        lg.emit(request_row(client="other"), "/keys/claude.key")                 # another key file: its own budget
        await self.until(lambda: len(self.sink.requests) == 4 and len(self.sink.rows) == 2, what="the rows within the budgets")
        self.assertEqual(self.count("dispatcher_request_log_rate_limited_total"), 2)
        self.assertEqual(self.count("dispatcher_audit_events_rate_limited_total"), 3)
        lg._request_windows["/keys/job.key"][0] -= 61                             # the minute is over
        lg.emit(request_row(client="again"), "/keys/job.key")
        await self.until(lambda: len(self.sink.requests) == 5, what="a row in the next minute")

    async def test_a_zero_rate_means_no_limit(self):
        lg = self.logger(request_rate_per_min=0)
        for i in range(500):
            lg.emit(request_row(client=f"r{i}"), "/keys/job.key")
        self.assertEqual(len(lg.buffer), 500)
        self.assertEqual(self.count("dispatcher_request_log_rate_limited_total"), 0)

    async def test_emit_never_blocks_even_when_the_database_hangs(self):
        self.sink.hang = True
        lg = self.logger(buffer_max=1000, write_timeout_s=5)
        await lg.start()
        t0 = time.perf_counter()
        for _ in range(20000):
            lg.emit(request_row(), "/k")
        self.assertLess(time.perf_counter() - t0, 3.0)


# ---------------------------------------------------------------------------------------------------------------------------
# configuration and schema
# ---------------------------------------------------------------------------------------------------------------------------
class RequestLogConfig(unittest.TestCase):
    BASE = {"auth": {"key_files": ["/k"]}, "queues": {"LIGHT": {"upstream": "http://127.0.0.1:1", "models": ["a"]}}}

    def audit(self, **kw):
        return parse_config({**self.BASE, "audit": kw}).audit

    def test_defaults_and_validation(self):
        a = self.audit()
        self.assertEqual((a.request_log, a.request_log_rate_per_min), (False, 600))
        self.assertTrue(self.audit(request_log=True, request_log_rate_per_min=0).request_log)             # without audit.enabled: allowed, not effective
        for bad in ({"request_log": "yes"}, {"request_log": 1}, {"request_log_rate_per_min": -1}, {"request_log_rate_per_min": 1.5},
                    {"request_log_rate_per_min": "many"}):
            with self.assertRaises(ConfigError, msg=str(bad)):
                self.audit(**bad)

    def test_the_example_config_documents_the_keys(self):
        with open(os.path.join(ROOT, "config.example.json"), encoding="utf-8") as f:
            raw = json.load(f)
        self.assertIs(raw["audit"]["request_log"], False)
        self.assertEqual(raw["audit"]["request_log_rate_per_min"], 600)


class SchemaPart4(unittest.TestCase):
    """schema.sql part 4 against the column contract the Grafana panels are built on."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "schema.sql"), encoding="utf-8") as f:
            cls.sql = f.read()

    def table(self):
        m = re.search(r"CREATE TABLE IF NOT EXISTS dispatcher\.request_log \((.*?)\n\);", self.sql, re.S)
        self.assertIsNotNone(m)
        cols = {}
        for line in m.group(1).splitlines():
            line = line.split("--")[0].strip().rstrip(",")
            if line:
                name, _, rest = line.partition(" ")
                cols[name] = " ".join(rest.split())
        return cols

    def test_columns_and_types(self):
        cols = self.table()
        self.assertEqual(list(cols), ["id", "ts", "logged_at", "request_id", "client_id", "queue", "model", "priority", "stream", "outcome", "http_status",
                                      "enqueued_at", "waited_ms", "ran_ms", "total_ms", "prompt_tokens", "prompt_cached_tokens", "completion_tokens",
                                      "prefill_tps", "decode_tps", "prompt_ms", "predicted_ms", "host"])
        self.assertEqual(cols["id"], "bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY")
        self.assertEqual(cols["ts"], "timestamptz NOT NULL")
        self.assertEqual(cols["logged_at"], "timestamptz NOT NULL DEFAULT now()")
        self.assertEqual(cols["request_id"], "uuid NOT NULL")
        self.assertEqual(cols["client_id"], "text NOT NULL CHECK (length(client_id) <= 200)")
        self.assertEqual(cols["queue"], "text NOT NULL CHECK (queue ~ '^[A-Za-z0-9_]{1,32}$')")
        self.assertEqual(cols["model"], "text CHECK (length(model) <= 200)")
        self.assertEqual(cols["priority"], "smallint CHECK (priority BETWEEN 1 AND 3)")
        self.assertEqual(cols["stream"], "boolean NOT NULL")
        self.assertEqual(cols["outcome"], "text NOT NULL CHECK (outcome IN ('served', 'error', 'dropped'))")
        self.assertEqual(cols["http_status"], "smallint")
        self.assertEqual(cols["enqueued_at"], "timestamptz NOT NULL")
        for k in ("waited_ms", "ran_ms", "total_ms", "prompt_tokens", "prompt_cached_tokens", "completion_tokens"):
            self.assertEqual(cols[k], "integer", k)
        for k in ("prefill_tps", "decode_tps", "prompt_ms", "predicted_ms"):
            self.assertEqual(cols[k], "real", k)
        self.assertEqual(cols["host"], "text NOT NULL CHECK (length(host) <= 100)")

    def test_every_inserted_column_exists_in_the_table(self):
        cols = self.table()
        for c in REQUEST_COLUMNS:
            self.assertIn(c, cols)
        self.assertEqual(set(cols) - set(REQUEST_COLUMNS), {"id", "logged_at"})          # the database fills those two

    def test_indexes_owner_and_grants(self):
        sql = " ".join(self.sql.split())
        self.assertIn("CREATE INDEX IF NOT EXISTS request_log_ts ON dispatcher.request_log (ts);", sql)
        self.assertIn("CREATE INDEX IF NOT EXISTS request_log_client_ts ON dispatcher.request_log (client_id, ts);", sql)
        self.assertIn("CREATE UNIQUE INDEX IF NOT EXISTS request_log_once ON dispatcher.request_log (request_id);", sql)
        self.assertIn("ALTER TABLE dispatcher.request_log OWNER TO llm_dispatcher_owner;", sql)
        self.assertIn("GRANT INSERT ON dispatcher.request_log TO llm_dispatcher;", sql)
        self.assertIn("GRANT SELECT ON dispatcher.request_log TO llm_dispatcher_read;", sql)
        self.assertNotRegex(sql, r"GRANT [A-Z, ]*SELECT[A-Z, ]* ON dispatcher\.request_log TO llm_dispatcher;")      # the writer cannot read
        self.assertIn("DELETE FROM dispatcher.request_log WHERE ts < now() - interval '90 days'", sql)               # the retention is documented

    def test_part_4_is_idempotent_by_construction(self):
        part4 = self.sql[self.sql.index("Part 4:"):]
        for stmt in re.findall(r"^(CREATE [A-Z ]*(?:TABLE|INDEX)[^\n]*)", part4, re.M):
            self.assertIn("IF NOT EXISTS", stmt)


# ---------------------------------------------------------------------------------------------------------------------------
# Real database. Off unless DISPATCHER_PG_TEST=1 (see README). Needs part 4 of schema.sql applied.
#   DISPATCHER_PG_AUDIT_JSON   the "audit" block with the writer login (default: tests/pg_audit.example.json, placeholders only: copy it and point it at a throwaway database)
#   DISPATCHER_PG_READER_JSON  a login in llm_dispatcher_read (required here: the writer cannot SELECT)
#   DISPATCHER_PG_ADMIN_JSON   optional, a login that may ALTER TABLE (same keys as the reader file): enables the missing-table test
# ---------------------------------------------------------------------------------------------------------------------------
def pg_query(env, sql, params=()):
    r = ta._load_json(env)
    if r is None:
        raise unittest.SkipTest(f"{env} is not set")
    import psycopg
    with open(r["password_file"], encoding="utf-8") as f:
        pw = f.readline().strip()
    kw = {"host": r["host"], "port": r.get("port", 5432), "dbname": r["dbname"], "user": r["user"], "password": pw, "sslmode": r.get("sslmode", "verify-ca"),
          "connect_timeout": 5, "autocommit": True}
    if r.get("sslrootcert"):
        kw["sslrootcert"] = r["sslrootcert"]
    with psycopg.connect(**kw) as c:
        cur = c.execute(sql, params)
        return cur.fetchall() if cur.description else None


@unittest.skipUnless(ta.PG, "set DISPATCHER_PG_TEST=1 to run the tests against a real PostgreSQL (see README)")
class RealRequestLog(DispatcherTestCase):
    def audit_block(self):
        block = ta._load_json("DISPATCHER_PG_AUDIT_JSON")
        if block is None:
            with open(os.path.join(HERE, "pg_audit.example.json"), encoding="utf-8") as f:
                block = json.load(f)
        block = {k: v for k, v in block.items() if not k.startswith("_")}
        block.update({"enabled": True, "request_log": True, "spool": os.path.join(self.tmp, "pg-spool"), "flush_interval_s": 0.1})
        return block

    def sink(self):
        a = AuditCfg(**{k: v for k, v in self.audit_block().items() if k in AuditCfg.__dataclass_fields__})
        return a, PgSink(a, prepare_audit(a))

    def fetch(self, request_id):
        return pg_query("DISPATCHER_PG_READER_JSON", "SELECT * FROM dispatcher.request_log WHERE request_id = %s", (request_id,))

    def columns(self):
        return [r[0] for r in pg_query("DISPATCHER_PG_READER_JSON", "SELECT column_name FROM information_schema.columns WHERE table_schema = 'dispatcher' "
                                       "AND table_name = 'request_log' ORDER BY ordinal_position")]

    async def test_rows_are_inserted_once_and_bad_rows_do_not_block_the_batch(self):
        a, sink = self.sink()
        metrics = Metrics()
        lg = AuditLogger(sink, a.spool, metrics, flush_interval_s=0.05, request_log=True)
        await lg.start()
        good = [request_row(client="pg-test") for _ in range(3)]
        too_long = dict(request_row(client="pg-test"), model="m" * 300)              # violates the CHECK on model
        wrong_queue = dict(request_row(client="pg-test"), queue="NOT-A-QUEUE")
        try:
            for r in (good[0], good[0], good[1], wrong_queue, good[2], too_long, event_row(client="pg-test"), event_row(client="pg-test")):
                lg.emit(r)
            end = time.monotonic() + 15
            while time.monotonic() < end and metrics.value("dispatcher_audit_events_logged_total") + metrics.value("dispatcher_audit_events_rejected_total") < 8:
                await asyncio.sleep(0.05)
            self.assertEqual(metrics.value("dispatcher_audit_events_rejected_total"), 2)
            self.assertEqual(metrics.value("dispatcher_audit_events_logged_total"), 6)         # the duplicate counts as written, stored once
            self.assertEqual((lg.db_up, lg.spool.rows), (1, 0))
        finally:
            await lg.close(3)
        for r in good:
            rows = await asyncio.to_thread(self.fetch, r["request_id"])
            self.assertEqual(len(rows), 1)
        for r in (wrong_queue, too_long):
            self.assertEqual(await asyncio.to_thread(self.fetch, r["request_id"]), [])

    async def test_a_stored_row_has_the_numbers_that_were_sent(self):
        a, sink = self.sink()
        r = request_row(client="pg-test", http_status=200, waited_ms=1234, ran_ms=4321)
        self.assertEqual(await sink.write_batch([r]), [])
        await sink.close()
        cols = await asyncio.to_thread(self.columns)
        (row,) = await asyncio.to_thread(self.fetch, r["request_id"])
        got = dict(zip(cols, row, strict=True))
        self.assertEqual((got["client_id"], got["queue"], got["model"], got["priority"], got["stream"], got["outcome"], got["http_status"]),
                         ("pg-test", "LIGHT", "light", 1, False, "served", 200))
        self.assertEqual((got["waited_ms"], got["ran_ms"], got["total_ms"], got["prompt_tokens"], got["prompt_cached_tokens"], got["completion_tokens"]),
                         (1234, 4321, 5555, 11, 3, 8))
        self.assertAlmostEqual(got["prefill_tps"], 1047.6, places=1)
        self.assertAlmostEqual(got["decode_tps"], 320.0, places=1)
        self.assertAlmostEqual(got["prompt_ms"], 10.5, places=2)
        self.assertEqual((got["host"], str(got["request_id"])), (HOST, r["request_id"]))
        self.assertIsNotNone(got["logged_at"])
        self.assertLessEqual(abs((got["ts"] - datetime.fromisoformat(r["ts"])).total_seconds()), 0.001)
        empty = request_row(client="pg-test", outcome="dropped", http_status=None, ran_ms=None, numbers=None)
        self.assertEqual(await a_write(a, [empty]), [])
        (row2,) = await asyncio.to_thread(self.fetch, empty["request_id"])
        got2 = dict(zip(cols, row2, strict=True))
        self.assertEqual((got2["outcome"], got2["http_status"], got2["ran_ms"], got2["prompt_tokens"], got2["prefill_tps"]), ("dropped", None, None, None, None))

    async def test_the_privileges_are_insert_only_for_the_writer(self):
        import psycopg
        a, sink = self.sink()
        r = request_row(client="pg-test")
        self.assertEqual(await sink.write_batch([r, r]), [])                              # twice: ON CONFLICT DO NOTHING needs no SELECT
        conn = await sink._connection()
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            await conn.execute("SELECT count(*) FROM dispatcher.request_log")
        await sink.close()
        reader_rows = await asyncio.to_thread(pg_query, "DISPATCHER_PG_READER_JSON", "SELECT count(*) FROM dispatcher.request_log WHERE request_id = %s", (r["request_id"],))
        self.assertEqual(reader_rows, [(1,)])
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            await asyncio.to_thread(pg_query, "DISPATCHER_PG_READER_JSON", "DELETE FROM dispatcher.request_log WHERE request_id = %s", (r["request_id"],))

    async def test_a_missing_table_costs_the_request_rows_but_not_the_audit_events(self):
        pg_query("DISPATCHER_PG_ADMIN_JSON", "SELECT 1")                                  # skips when there is no admin login
        a, sink = self.sink()
        metrics = Metrics()
        lg = AuditLogger(sink, a.spool, metrics, flush_interval_s=0.05, request_log=True)
        await asyncio.to_thread(pg_query, "DISPATCHER_PG_ADMIN_JSON", "ALTER TABLE dispatcher.request_log RENAME TO request_log_away")
        try:
            await lg.start()
            req, ev = request_row(client="pg-test"), event_row(client="pg-test")
            lg.emit(req)
            lg.emit(ev)
            end = time.monotonic() + 15
            while time.monotonic() < end and metrics.value("dispatcher_audit_events_logged_total") + metrics.value("dispatcher_audit_events_rejected_total") < 2:
                await asyncio.sleep(0.05)
            self.assertEqual((metrics.value("dispatcher_audit_events_logged_total"), metrics.value("dispatcher_audit_events_rejected_total")), (1, 1))
            self.assertEqual((lg.db_up, lg.spool.rows), (1, 0))                           # the database is not "down", nothing piles up in the spool
            n = await asyncio.to_thread(pg_query, "DISPATCHER_PG_READER_JSON", "SELECT count(*) FROM dispatcher.request_events WHERE request_id = %s", (ev["request_id"],))
            self.assertEqual(n, [(1,)])
        finally:
            await asyncio.to_thread(pg_query, "DISPATCHER_PG_ADMIN_JSON", "ALTER TABLE dispatcher.request_log_away RENAME TO request_log")
            await lg.close(3)
        await sink.close()
        a2, sink2 = self.sink()
        later = request_row(client="pg-test")
        self.assertEqual(await sink2.write_batch([later]), [])                            # the table is back: rows are written again
        await sink2.close()
        self.assertEqual(len(await asyncio.to_thread(self.fetch, later["request_id"])), 1)

    async def test_the_dispatcher_logs_a_request_end_to_end(self):
        await self.boot({"audit": self.audit_block()}, light_delay=0.2)
        z = await self.start_blocker("light", self.light, delay=0.4)
        r = await self.chat("light", t("PROMPT-SECRET-TEXT", "full"), client="pg-e2e")
        await z
        self.assertEqual(r.status, 200)
        rid = r.headers["x-request-id"]
        cols = await asyncio.to_thread(self.columns)
        rows = []
        end = time.monotonic() + 15
        while time.monotonic() < end and not rows:
            rows = await asyncio.to_thread(self.fetch, rid)
            await asyncio.sleep(0.1)
        self.assertEqual(len(rows), 1)
        got = dict(zip(cols, rows[0], strict=True))
        self.assertEqual((got["client_id"], got["queue"], got["outcome"], got["http_status"], got["stream"]), ("pg-e2e", "LIGHT", "served", 200, False))
        self.assertGreaterEqual(got["waited_ms"], 150)
        self.assertGreaterEqual(got["ran_ms"], 150)
        self.assertEqual(got["total_ms"], got["waited_ms"] + got["ran_ms"])
        self.assertEqual((got["prompt_tokens"], got["prompt_cached_tokens"], got["completion_tokens"]), (11, 3, 8))
        self.assertAlmostEqual(got["decode_tps"], 320.0, places=1)
        self.assertNotIn("PROMPT-SECRET-TEXT", json.dumps([str(v) for v in rows[0]]))


async def a_write(a, rows):
    sink = PgSink(a, prepare_audit(a))
    try:
        return await sink.write_batch(rows)
    finally:
        await sink.close()


if __name__ == "__main__":
    unittest.main()
