"""End-to-end tests: dispatcher + mock upstreams on 127.0.0.1:18100-18110.

    DISPATCHER_TEST_TMP=<dir for throwaway key files> /usr/bin/python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time
import unittest

from helpers import (CLOSED_PORT, DISP, HERE, SUBPROC_PORT, DispatcherTestCase, build_request, chat_body, http, read_body,
                     read_chunk, read_head, sse_content, text)


def client_of(tag):
    return tag.split("-")[0]


class TestQueueing(DispatcherTestCase):
    async def test_one_in_flight_per_queue_and_queues_run_in_parallel(self):
        await self.boot()
        jobs = [self.chat("light", text(f"L{i}"), client=f"c{i}") for i in range(6)] + [self.chat("heavy", text(f"R{i}"), client=f"c{i}") for i in range(6)]
        results = await asyncio.gather(*jobs)
        self.assertTrue(all(r.status == 200 for r in results), [r.status for r in results])
        self.assertEqual(self.light.max_conc, 1)
        self.assertEqual(self.heavy.max_conc, 1)
        self.assertEqual(len(self.light.starts), 6)
        self.assertEqual(len(self.heavy.starts), 6)
        overlap = any(a["t0"] < b["t1"] and b["t0"] < a["t1"] for a in self.light.records for b in self.heavy.records)
        self.assertTrue(overlap, "the two queues should have been busy at the same time")

    async def test_fair_round_robin_between_clients(self):
        await self.boot({"burst": {"max_requests": 1}}, light_delay=0.08)
        z = await self.start_blocker("light", self.light, delay=0.3)
        tasks = [await self.enqueue("LIGHT", "light", text(f"A-{i}"), client="A") for i in range(20)]
        tasks += [await self.enqueue("LIGHT", "light", text(f"B-{i}"), client="B") for i in range(2)]
        await z
        await asyncio.gather(*tasks)
        order = [client_of(t) for t in self.light.starts[1:]]
        self.assertEqual(order[:6], ["A", "B", "A", "B", "A", "A"], order)      # A queued first, so it goes first; then strict alternation
        self.assertEqual(order.count("A"), 20)

    async def test_newcomer_is_served_within_a_few_turns_even_with_bursts(self):
        await self.boot(light_delay=0.08)
        a1 = asyncio.ensure_future(self.chat("light", text("A-0", delay=0.3), client="A"))
        await self.until(lambda: self.light.cur == 1)
        tasks = [await self.enqueue("LIGHT", "light", text(f"A-{i}"), client="A") for i in range(1, 20)]
        tasks += [await self.enqueue("LIGHT", "light", text(f"B-{i}"), client="B") for i in range(2)]
        await asyncio.gather(a1, *tasks)
        order = [client_of(t) for t in self.light.starts]
        self.assertLessEqual(order.index("B"), 5, order)                       # at most the 4 requests of A's burst, then B
        self.assertLessEqual([i for i, c in enumerate(order) if c == "B"][1], 9, order)

    async def test_priority_classes_strict_order(self):
        await self.boot()
        z = await self.start_blocker("light", self.light, delay=0.4)
        t3 = await self.enqueue("LIGHT", "light", text("C3"), client="x3", prio=3)
        t2 = await self.enqueue("LIGHT", "light", text("C2"), client="x2", prio=2)
        t1 = await self.enqueue("LIGHT", "light", text("C1"), client="x1", prio=1)
        await asyncio.gather(z, t1, t2, t3)
        self.assertEqual(self.light.starts, ["Z", "C1", "C2", "C3"])

    async def test_class_2_gets_one_turn_in_four_while_class_1_waits(self):
        await self.boot()
        z = await self.start_blocker("light", self.light, delay=0.4)
        tasks = [await self.enqueue("LIGHT", "light", text(f"P{i}"), client=f"p{i}", prio=1) for i in range(1, 9)]
        tasks += [await self.enqueue("LIGHT", "light", text(f"Q{i}"), client=f"q{i}", prio=2) for i in range(1, 3)]
        await asyncio.gather(z, *tasks)
        self.assertEqual(self.light.starts, ["Z", "P1", "P2", "P3", "Q1", "P4", "P5", "P6", "Q2", "P7", "P8"])

    async def test_class_3_waits_for_classes_1_and_2(self):
        await self.boot()
        z = await self.start_blocker("light", self.light, delay=0.3)
        tasks = [await self.enqueue("LIGHT", "light", text(f"B{i}"), client=f"b{i}", prio=3) for i in range(1, 3)]
        tasks += [await self.enqueue("LIGHT", "light", text(f"P{i}"), client=f"p{i}", prio=1) for i in range(1, 4)]
        tasks += [await self.enqueue("LIGHT", "light", text("Q1"), client="q1", prio=2)]
        await asyncio.gather(z, *tasks)
        self.assertEqual(self.light.starts[1:], ["P1", "P2", "P3", "Q1", "B1", "B2"])

    async def test_default_priority_from_client_prefix_and_key_clamp(self):
        await self.boot()
        r = await self.chat("light", text("a"), client="job:repo1")
        self.assertEqual(r.headers["x-dispatcher-priority"], "2")
        r = await self.chat("light", text("b"), client="batch:nightly")
        self.assertEqual(r.headers["x-dispatcher-priority"], "3")
        r = await self.chat("light", text("c"), client="sess-1")
        self.assertEqual(r.headers["x-dispatcher-priority"], "1")
        r = await self.chat("light", text("d"), client="sess-1", prio=3)
        self.assertEqual(r.headers["x-dispatcher-priority"], "3")
        r = await self.chat("light", text("e"), client="job:r", key=self.key_job, prio=1)         # the job key may not ask for class 1
        self.assertEqual((r.status, r.headers["x-dispatcher-priority"]), (200, "2"))
        r = await self.chat("light", text("f"), client="sess-1", key=self.key_job)
        self.assertEqual(r.headers["x-dispatcher-priority"], "2")
        self.assertEqual((await self.chat("light", text("g"), prio=9)).status, 400)
        self.assertEqual((await self.chat("light", text("g"), deadline="soon")).status, 400)
        self.assertEqual((await self.chat("light", text("g"), deadline=-3)).status, 400)

    async def test_burst_keeps_the_slot_for_up_to_four_requests(self):
        await self.boot({"burst": {"max_requests": 4, "overdue_factor": 1000}}, light_delay=0.05)
        z = await self.start_blocker("light", self.light, delay=0.3)
        tasks = [await self.enqueue("LIGHT", "light", text(f"A-{i}"), client="A") for i in range(1, 7)]
        tasks.append(await self.enqueue("LIGHT", "light", text("B-1"), client="B"))
        await asyncio.gather(z, *tasks)
        self.assertEqual(self.light.starts[1:], ["A-1", "A-2", "A-3", "A-4", "B-1", "A-5", "A-6"])
        m = await self.metrics()
        self.assertGreaterEqual(m['dispatcher_burst_continued_total{queue="LIGHT"}'], 3)

    async def test_burst_is_cut_when_another_client_waited_longer_than_its_share(self):
        await self.boot({"burst": {"max_requests": 4, "overdue_factor": 0.1}}, light_delay=0.15)
        z = await self.start_blocker("light", self.light, delay=0.15)
        tasks = [await self.enqueue("LIGHT", "light", text(f"A-{i}"), client="A") for i in range(1, 6)]
        tasks.append(await self.enqueue("LIGHT", "light", text("B-1"), client="B"))
        await asyncio.gather(z, *tasks)
        self.assertEqual(self.light.starts[1:4], ["A-1", "B-1", "A-2"], self.light.starts)

    async def test_burst_stops_after_ten_seconds_setting(self):
        await self.boot({"burst": {"max_requests": 4, "max_seconds": 0.45, "overdue_factor": 1000}}, light_delay=0.25)
        z = await self.start_blocker("light", self.light, delay=0.25)
        tasks = [await self.enqueue("LIGHT", "light", text(f"A-{i}"), client="A") for i in range(1, 6)]
        tasks.append(await self.enqueue("LIGHT", "light", text("B-1"), client="B"))
        await asyncio.gather(z, *tasks)
        self.assertEqual(self.light.starts[1:5], ["A-1", "A-2", "B-1", "A-3"], self.light.starts)

    async def _sequential_follower(self, grace):
        await self.boot({"burst": {"max_requests": 4, "overdue_factor": 1000, "grace_s": grace, "follow_window_s": 5}}, light_delay=0.06)
        z = await self.start_blocker("light", self.light, delay=0.25)
        f1 = await self.enqueue("LIGHT", "light", text("F-1"), client="F")
        bs = [await self.enqueue("LIGHT", "light", text(f"B-{i}"), client="B") for i in range(1, 7)]

        async def follower():
            await f1
            for i in range(2, 8):                        # one request at a time, the next right after the answer
                r = await self.chat("light", text(f"F-{i}"), client="F")
                self.assertEqual(r.status, 200)
        fol = asyncio.ensure_future(follower())
        await asyncio.gather(z, fol, *bs)
        return self.light.starts

    async def test_burst_grace_hold_serves_a_sequential_client_back_to_back(self):
        order = await self._sequential_follower(0.4)
        self.assertEqual(order[:2], ["Z", "F-1"])
        # once F is known to follow up quickly, its run F-2..F-5 is not interleaved with B
        first = order.index("F-2")
        self.assertEqual(order[first:first + 4], ["F-2", "F-3", "F-4", "F-5"], order)

    async def test_without_grace_a_sequential_client_is_interleaved(self):
        order = await self._sequential_follower(0)
        first = order.index("F-2")
        self.assertNotEqual(order[first:first + 2], ["F-2", "F-3"], order)


class TestDeadlinesAndCancel(DispatcherTestCase):
    async def test_deadline_expires_in_queue_without_reaching_the_model(self):
        await self.boot()
        z = await self.start_blocker("light", self.light, delay=1.5)
        t0 = time.monotonic()
        r = await self.chat("light", text("D"), client="d", deadline=0.3)
        waited = time.monotonic() - t0
        self.assertEqual(r.status, 504)
        self.assertIn("deadline", r.json()["error"]["message"])
        self.assertLess(waited, 1.2)
        self.assertEqual(self.queued("LIGHT"), 0)
        await z
        self.assertNotIn("D", self.light.starts)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_requests_dropped_total{queue="LIGHT",reason="deadline"}'], 1)

    async def test_default_deadline_per_class_applies(self):
        await self.boot({"priority": {"deadline_s": {"1": 0.3}}})
        z = await self.start_blocker("light", self.light, delay=1.2)
        r = await self.chat("light", text("D"), client="sess")
        self.assertEqual(r.status, 504)
        await z

    async def test_caller_disconnect_while_queued_drops_the_request(self):
        await self.boot()
        z = await self.start_blocker("light", self.light, delay=1.0)
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "gone"}, chat_body("light", text("Q")), self.key))
        await writer.drain()
        await self.until(lambda: self.queued("LIGHT") == 1)
        writer.close()
        await self.until(lambda: self.queued("LIGHT") == 0, timeout=1.0, what="the queue to drop the closed request")
        r = await z
        self.assertEqual(r.status, 200)
        self.assertNotIn("Q", self.light.starts)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_requests_dropped_total{queue="LIGHT",reason="disconnected"}'], 1)

    async def test_caller_disconnect_while_streaming_aborts_the_upstream(self):
        await self.boot(light_delay=3.0)
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "s"}, chat_body("light", text("S"), True), self.key))
        await writer.drain()
        status, headers = await read_head(reader)
        self.assertEqual(status, 200)
        self.assertIn("event-stream", headers["content-type"])
        first = await asyncio.wait_for(read_chunk(reader), 5)
        self.assertTrue(first.startswith(b"data: "))
        t0 = time.monotonic()
        writer.close()
        await self.until(lambda: "S" in self.light.aborted, timeout=2.0, what="the upstream request to be aborted")
        self.assertLess(time.monotonic() - t0, 1.5)
        self.light.delay = 0.05
        r = await self.chat("light", text("next"), client="n")                 # the slot is free again
        self.assertEqual(r.status, 200)
        self.assertLess(r.elapsed, 1.5)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_requests_dropped_total{queue="LIGHT",reason="aborted"}'], 1)

    async def test_caller_disconnect_while_the_model_works_aborts_the_upstream(self):
        await self.boot(light_delay=5.0)
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "w"}, chat_body("light", text("W")), self.key))
        await writer.drain()
        await self.until(lambda: self.light.cur == 1)
        writer.close()
        await self.until(lambda: "W" in self.light.aborted, timeout=2.0, what="the upstream request to be aborted")
        self.assertEqual(self.app.queues["LIGHT"].sched.in_flight, None)

    async def test_full_queue_answers_429_with_retry_after(self):
        await self.boot({"queues": {"LIGHT": {"max_queue": 3}}}, light_delay=0.1)
        z = await self.start_blocker("light", self.light, delay=0.8)
        tasks = [await self.enqueue("LIGHT", "light", text(f"K{i}"), client=f"k{i}") for i in range(3)]
        r = await self.chat("light", text("over"), client="over")
        self.assertEqual(r.status, 429)
        self.assertGreaterEqual(int(r.headers["retry-after"]), 1)
        self.assertIn("full", r.json()["error"]["message"])
        r2 = await self.chat("heavy", text("other-queue"), client="over")      # the other queue is not affected
        self.assertEqual(r2.status, 200)
        rs = await asyncio.gather(z, *tasks)
        self.assertTrue(all(x.status == 200 for x in rs))
        m = await self.metrics()
        self.assertEqual(m['dispatcher_requests_rejected_total{queue="LIGHT",reason="queue_full"}'], 1)
        self.assertEqual(m['dispatcher_client_requests_total{queue="LIGHT",client="over",outcome="rejected"}'], 1)

    async def test_class_limit_keeps_room_for_interactive_requests(self):
        await self.boot({"queues": {"LIGHT": {"max_queue": 10, "class_max_queue": {"3": 1}}}})
        z = await self.start_blocker("light", self.light, delay=0.5)
        t = await self.enqueue("LIGHT", "light", text("b1"), client="b1", prio=3)
        r = await self.chat("light", text("b2"), client="b2", prio=3)
        self.assertEqual(r.status, 429)
        r = await asyncio.gather(z, t, self.chat("light", text("i1"), client="i1", prio=1))
        self.assertTrue(all(x.status == 200 for x in r))

    async def test_upstream_down_gives_502_then_fast_503(self):
        await self.boot({"queues": {"LIGHT": {"upstream": f"http://127.0.0.1:{CLOSED_PORT}"}}}, light=False, wait_ready=False)
        r = await self.chat("light", text("x"), client="x")
        self.assertIn(r.status, (502, 503))
        self.assertIn("retry-after", r.headers)
        await self.until(lambda: self.app.queues["LIGHT"].upstream.dead, timeout=5, what="three failed polls")
        r = await self.chat("light", text("y"), client="x")
        self.assertEqual(r.status, 503)
        self.assertLess(r.elapsed, 0.5)
        h = await http("GET", "/health")
        self.assertEqual(h.status, 200)
        self.assertEqual(h.json()["status"], "degraded")
        self.assertEqual(h.json()["queues"]["LIGHT"]["upstream"], "down")
        r = await self.chat("heavy", text("z"), client="x")
        self.assertEqual(r.status, 200)

    async def test_upstream_timeout_aborts_and_frees_the_slot(self):
        await self.boot({"queues": {"LIGHT": {"upstream_timeout_s": 0.4}}}, light_delay=3)
        r = await self.chat("light", text("slow"), client="x")
        self.assertEqual(r.status, 504)
        await self.until(lambda: "slow" in self.light.aborted)
        self.light.delay = 0.05
        self.assertEqual((await self.chat("light", text("fast"), client="x")).status, 200)

    async def test_upstream_error_statuses_are_relayed(self):
        await self.boot()
        r = await self.chat("light", "too long [status=400]")
        self.assertEqual(r.status, 400)
        self.assertEqual(r.json()["error"]["message"], "mock error")
        r = await self.chat("light", "loading [status=503]")
        self.assertEqual((r.status, r.headers.get("retry-after")), (503, "5"))
        self.assertEqual((await self.chat("light", text("fine"))).status, 200)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_upstream_errors_total{queue="LIGHT",kind="http_5xx"}'], 1)
        self.assertEqual(m['dispatcher_requests_served_total{queue="LIGHT",priority="1"}'], 2)          # the 400 and the 200
        self.assertEqual(m['dispatcher_client_requests_total{queue="LIGHT",client="c",outcome="error"}'], 1)

    async def test_a_prompt_that_does_not_fit_the_context_is_counted_and_relayed(self):
        await self.boot()
        m = await self.metrics()
        self.assertEqual(m['dispatcher_context_exceeded_total{queue="LIGHT"}'], 0)          # there from the start, so increase() sees the first refusal
        r = await self.chat("light", "huge [error=context]")
        self.assertEqual(r.status, 400)
        self.assertEqual(r.json()["error"]["type"], "exceed_context_size_error")            # the caller gets the model's own answer
        self.assertEqual((await self.chat("light", "plain [status=400]")).status, 400)       # any other 400 is not a context refusal
        self.assertEqual((await self.chat("light", text("fine"))).status, 200)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_context_exceeded_total{queue="LIGHT"}'], 1)
        self.assertEqual(m['dispatcher_responses_total{code="400"}'], 2)

    async def test_every_400_is_counted_once_by_its_cause(self):
        await self.boot()
        m = await self.metrics()
        for series in ('dispatcher_context_exceeded_total{queue="LIGHT"}', 'dispatcher_upstream_errors_total{queue="LIGHT",kind="bad_request"}', "dispatcher_bad_requests_total"):
            self.assertEqual(m[series], 0, series)                   # there from the start, so increase() sees the first one
        self.assertEqual((await self.chat("light", "huge [error=context]")).status, 400)                # the model: the context size
        self.assertEqual((await self.chat("light", "other [status=400]")).status, 400)                  # the model: another reason
        self.assertEqual((await self.chat("light", "other [status=400]")).status, 400)
        self.assertEqual((await self.chat("light", "x", headers={"X-Priority": "9"})).status, 400)      # the dispatcher: a malformed request
        self.assertEqual((await self.chat("light", "x", body=b"not json")).status, 400)
        self.assertEqual((await self.chat("light", text("fine"))).status, 200)
        m = await self.metrics()
        context = m['dispatcher_context_exceeded_total{queue="LIGHT"}']
        model_other = m['dispatcher_upstream_errors_total{queue="LIGHT",kind="bad_request"}']
        own = m["dispatcher_bad_requests_total"]
        self.assertEqual((context, model_other, own), (1, 2, 2))
        self.assertEqual(m['dispatcher_responses_total{code="400"}'], context + model_other + own)      # nothing is left out

    async def test_upstream_rejecting_the_dispatcher_key_is_a_502_not_a_401(self):
        await self.boot()
        self.light.key = "some-other-key-0123456789"
        r = await self.chat("light", text("x"))
        self.assertEqual(r.status, 502)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_upstream_errors_total{queue="LIGHT",kind="auth"}'], 1)

    async def test_shutdown_rejects_waiting_requests_and_lets_the_running_one_finish(self):
        await self.boot()
        z = await self.start_blocker("light", self.light, delay=0.6)
        w = await self.enqueue("LIGHT", "light", text("W"), client="w")
        stop = asyncio.ensure_future(self.app.stop())
        rw = await w
        self.assertEqual(rw.status, 503)
        self.assertEqual((await z).status, 200)
        await stop
        self.assertNotIn("W", self.light.starts)


class TestParallelSlots(DispatcherTestCase):
    """queues.<name>.parallel = N: the model sees at most N requests at once, and exactly N when enough wait."""

    PARALLEL = {"queues": {"LIGHT": {"parallel": 3}}, "burst": {"grace_s": 0.25}}

    async def test_engine_sees_at_most_parallel_and_exactly_that_many_when_queued(self):
        await self.boot(self.PARALLEL, light_delay=0.25)
        jobs = [self.chat("light", text(f"L{i}"), client=f"c{i}") for i in range(9)]
        results = await asyncio.gather(*jobs)
        self.assertTrue(all(r.status == 200 for r in results), [r.status for r in results])
        self.assertEqual(self.light.max_conc, 3)
        self.assertEqual(len(self.light.starts), 9)
        self.assertEqual(self.app.queues["LIGHT"].sched.in_flight_count(), 0)
        self.assertEqual(self.heavy.max_conc, 0)

    async def test_fewer_requests_than_slots_run_together_and_the_default_stays_at_one(self):
        await self.boot(self.PARALLEL, light_delay=0.2)
        results = await asyncio.gather(*[self.chat("light", text(f"L{i}"), client=f"c{i}") for i in range(2)])
        self.assertTrue(all(r.status == 200 for r in results))
        self.assertEqual(self.light.max_conc, 2)
        self.assertEqual(self.app.cfg.queues["HEAVY"].parallel, 1)           # HEAVY keeps the default
        await asyncio.gather(*[self.chat("heavy", text(f"H{i}"), client=f"h{i}") for i in range(3)])
        self.assertEqual(self.heavy.max_conc, 1)

    async def test_health_and_metrics_count_every_running_request(self):
        await self.boot(self.PARALLEL, light_delay=0.1)
        running = [asyncio.ensure_future(self.chat("light", text(f"R{i}", delay=0.8), client=f"r{i}")) for i in range(3)]
        await self.until(lambda: self.light.cur == 3, what="three requests at the model")
        queued = await self.enqueue("LIGHT", "light", text("W"), client="w")
        health = (await http("GET", "/health")).json()["queues"]["LIGHT"]
        self.assertEqual((health["in_flight"], health["queued"], health["parallel"]), (3, 1, 3))
        m = await self.metrics()
        self.assertEqual(m['dispatcher_in_flight{queue="LIGHT"}'], 3)
        self.assertEqual(m['dispatcher_queue_parallel{queue="LIGHT"}'], 3)
        self.assertEqual(m['dispatcher_queue_parallel{queue="HEAVY"}'], 1)
        await asyncio.gather(queued, *running)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_in_flight{queue="LIGHT"}'], 0)
        self.assertEqual(m['dispatcher_service_seconds_count{queue="LIGHT"}'], 4)

    async def test_caller_hanging_up_frees_only_its_own_slot(self):
        await self.boot(self.PARALLEL, light_delay=0.1)
        running = [asyncio.ensure_future(self.chat("light", text(f"R{i}", delay=1.5), client=f"r{i}")) for i in range(3)]
        await self.until(lambda: self.light.cur == 3, what="three requests at the model")
        waiting = await self.enqueue("LIGHT", "light", text("W", delay=0.1), client="w")
        running[0].cancel()                                                      # the caller of one request hangs up
        await self.until(lambda: "W" in self.light.starts, what="the waiting request to take the freed slot")
        self.assertEqual(self.app.queues["LIGHT"].sched.in_flight_count() <= 3, True)
        self.assertEqual(self.light.max_conc, 3)
        await asyncio.gather(waiting, running[1], running[2])
        self.assertEqual(len(self.light.aborted), 1)


class TestEndpoints(DispatcherTestCase):
    async def test_health_endpoints_answer_while_a_long_request_runs(self):
        await self.boot()
        z1 = await self.start_blocker("light", self.light, delay=2.0)
        z2 = await self.start_blocker("heavy", self.heavy, tag="Y", delay=2.0, client="y")
        queued = await self.enqueue("LIGHT", "light", text("waiting"), client="w")
        t0 = time.monotonic()
        for path in ("/health", "/v1/health", "/v1/models", "/models", "/props", "/slots", "/props?model=heavy", "/slots?queue=HEAVY"):
            r = await http("GET", path, key=self.key)
            self.assertEqual(r.status, 200, path)
            self.assertLess(r.elapsed, 0.5, path)
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertFalse(z1.done())
        models = (await http("GET", "/v1/models", key=self.key)).json()
        self.assertEqual([m["id"] for m in models["data"]], ["light", "bonsai", "heavy", "heavy-model"])
        props = (await http("GET", "/props?model=heavy-model", key=self.key)).json()
        self.assertEqual(props["dispatcher"]["queue"], "HEAVY")
        self.assertEqual(props["default_generation_settings"]["n_ctx"], 8192)
        props = (await http("GET", "/props", key=self.key)).json()
        self.assertEqual(props["dispatcher"]["queue"], "LIGHT")
        slots = (await http("GET", "/slots", key=self.key)).json()
        self.assertEqual(slots[0]["id"], 0)
        health = (await http("GET", "/health")).json()
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["queues"]["LIGHT"]["queued"], 1)
        self.assertEqual(health["queues"]["LIGHT"]["in_flight"], 1)
        self.assertEqual((await http("GET", "/props?model=nope", key=self.key)).status, 404)
        await asyncio.gather(z1, z2, queued)

    async def test_unknown_model_404_and_missing_model(self):
        await self.boot()
        r = await self.chat("gpt-4", text("x"))
        self.assertEqual(r.status, 404)
        self.assertEqual(r.json()["error"]["type"], "not_found_error")
        self.assertEqual(self.light.starts + self.heavy.starts, [])
        r = await self.chat(None, "x", body=json.dumps({"messages": [{"role": "user", "content": "to the default queue"}]}).encode())
        self.assertEqual(r.status, 200)
        self.assertEqual(self.light.starts, ["to the default queue"])
        r = await self.chat(None, "x", body=json.dumps({"model": 5}).encode())
        self.assertEqual(r.status, 400)

    async def test_missing_model_without_default_queue_is_400(self):
        await self.boot({"default_queue": None})
        r = await self.chat(None, "x", body=json.dumps({"messages": []}).encode())
        self.assertEqual(r.status, 400)

    async def test_model_aliases_and_rewrite(self):
        await self.boot({"queues": {"LIGHT": {"upstream_model": "real-name"}}})
        for alias in ("light", "bonsai"):
            self.assertEqual((await self.chat(alias, text(f"via-{alias}"))).status, 200)
        self.assertEqual([r["model"] for r in self.light.records], ["real-name", "real-name"])
        await self.chat("heavy-model", text("rv"))
        self.assertEqual(self.heavy.records[0]["model"], "heavy-model")                 # not rewritten when upstream_model is null

    async def test_legacy_completions_path(self):
        await self.boot()
        body = json.dumps({"model": "light", "prompt": "hello legacy", "stream": False}).encode()
        r = await self.chat(None, "x", path="/v1/completions", body=body)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.json()["choices"][0]["text"], "answer to hello legacy")

    async def test_auth(self):
        await self.boot()
        body = chat_body("light", text("a"))
        r = await http("POST", "/v1/chat/completions", body=body)
        self.assertEqual(r.status, 401)
        self.assertIn("bearer", r.headers["www-authenticate"].lower())
        self.assertEqual((await http("POST", "/v1/chat/completions", body=body, key="x" * 32)).status, 401)
        self.assertEqual((await http("POST", "/v1/chat/completions", body=body, headers={"Authorization": "Basic " + self.key})).status, 401)
        self.assertEqual((await http("POST", "/v1/chat/completions", body=body, headers={"Authorization": "bearer  " + self.key})).status, 200)
        for path in ("/v1/models", "/props", "/slots", "/metrics", "/nope"):
            self.assertEqual((await http("GET", path)).status, 401, path)
            self.assertEqual((await http("GET", path, key="y" * 32)).status, 401, path)
        self.assertEqual((await http("GET", "/health")).status, 200)               # public, like llama-server
        r = await http("POST", "/v1/chat/completions", headers={"Content-Length": "1000000"}, timeout=3)     # no key: refused before any body is read
        self.assertEqual(r.status, 401)
        self.assertLess(r.elapsed, 1.0)
        self.assertEqual(self.light.starts, ["a"])
        self.assertEqual(self.light.bad_auth, 0, "the dispatcher must send the upstream's own key, not the caller's")
        m = await self.metrics()
        self.assertGreaterEqual(m["dispatcher_auth_failures_total"], 10)

    async def test_key_added_later_is_picked_up_without_restart(self):
        await self.boot()
        new_key = "late-" + "k" * 24
        with open(os.path.join(self.tmp, "job.key"), "a") as f:
            f.write(new_key + "\n")
        self.app.keys.last_check = 0
        self.assertEqual((await http("GET", "/v1/models", key=new_key)).status, 200)

    async def test_methods_and_paths(self):
        await self.boot()
        self.assertEqual((await http("GET", "/v1/chat/completions", key=self.key)).status, 405)
        self.assertEqual((await http("POST", "/v1/models", key=self.key, body=b"{}")).status, 405)
        self.assertEqual((await http("POST", "/health", body=b"{}")).status, 400)       # /health takes no body (a body would hold a slot for nothing)
        self.assertEqual((await http("POST", "/health")).status, 405)
        self.assertEqual((await http("GET", "/nope", key=self.key)).status, 404)
        self.assertEqual((await http("DELETE", "/v1/models", key=self.key)).status, 405)

    async def test_metrics_output(self):
        await self.boot()
        await asyncio.gather(*[self.chat("light", text(f"m{i}"), client="alice") for i in range(2)], self.chat("heavy", text("r"), client="job:repo"))
        r = await http("GET", "/metrics", key=self.key)
        self.assertEqual(r.status, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/plain; version=0.0.4"))
        body = r.body.decode()
        sample = re.compile(r'^[a-zA-Z_:][a-zA-Z0-9_:]*(\{([a-zA-Z_][a-zA-Z0-9_]*="[^"\\\n]*"(,|(?=\})))*\})? -?[0-9][0-9.e+-]*$')
        typed = set()
        for line in body.splitlines():
            if line.startswith("# TYPE "):
                typed.add(line.split()[2])
            elif line.startswith("# HELP "):
                continue
            else:
                self.assertRegex(line, sample)
                name = re.match(r"[a-zA-Z_:][a-zA-Z0-9_:]*", line).group(0)
                self.assertTrue(name in typed or re.sub(r"_(bucket|sum|count)$", "", name) in typed, line)
        for must in ("dispatcher_queue_length", "dispatcher_queue_oldest_wait_seconds", "dispatcher_in_flight", "dispatcher_requests_served_total",
                     "dispatcher_requests_dropped_total", "dispatcher_requests_rejected_total", "dispatcher_client_requests_total",
                     "dispatcher_queue_wait_seconds_bucket", "dispatcher_queue_wait_seconds_sum", "dispatcher_queue_wait_seconds_count",
                     "dispatcher_service_seconds_count", "dispatcher_upstream_up", "dispatcher_responses_total"):
            self.assertIn(must, body)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_queue_length{queue="LIGHT",priority="1"}'], 0)
        self.assertEqual(m['dispatcher_in_flight{queue="HEAVY"}'], 0)
        self.assertEqual(m['dispatcher_requests_served_total{queue="LIGHT",priority="1"}'], 2)
        self.assertEqual(m['dispatcher_requests_served_total{queue="HEAVY",priority="2"}'], 1)
        self.assertEqual(m['dispatcher_client_requests_total{queue="LIGHT",client="alice",outcome="served"}'], 2)
        self.assertEqual(m['dispatcher_client_requests_total{queue="HEAVY",client="job:repo",outcome="served"}'], 1)
        self.assertEqual(m['dispatcher_queue_wait_seconds_count{queue="LIGHT",priority="1"}'], 2)
        self.assertEqual(m['dispatcher_queue_wait_seconds_bucket{queue="LIGHT",priority="1",le="+Inf"}'], 2)
        self.assertEqual(m['dispatcher_upstream_up{queue="LIGHT"}'], 1)
        self.assertEqual(m['dispatcher_responses_total{code="200"}'] >= 3, True)

    async def test_waiting_requests_show_in_metrics(self):
        await self.boot()
        z = await self.start_blocker("light", self.light, delay=0.6)
        t = await self.enqueue("LIGHT", "light", text("q"), client="q", prio=2)
        m = await self.metrics()
        self.assertEqual(m['dispatcher_queue_length{queue="LIGHT",priority="2"}'], 1)
        self.assertEqual(m['dispatcher_in_flight{queue="LIGHT"}'], 1)
        self.assertGreater(m['dispatcher_queue_oldest_wait_seconds{queue="LIGHT",priority="2"}'], 0)
        await asyncio.gather(z, t)


class TestStreamingAndHttp(DispatcherTestCase):
    async def test_streaming_pass_through_arrives_in_pieces(self):
        await self.boot(light_delay=0.9)
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "s"}, chat_body("light", text("S"), True), self.key))
        await writer.drain()
        t0 = time.monotonic()
        status, headers = await read_head(reader)
        self.assertEqual(headers["transfer-encoding"], "chunked")
        self.assertEqual(headers["x-dispatcher-queue"], "LIGHT")
        stamps, body = [], b""
        while True:
            c = await read_chunk(reader)
            if c is None:
                break
            stamps.append(time.monotonic() - t0)
            body += c
        writer.close()
        self.assertEqual(sse_content(body), "answer to S")
        self.assertTrue(body.endswith(b"data: [DONE]\n\n"))
        self.assertGreater(stamps[-1] - stamps[0], 0.3, "chunks must be forwarded as they arrive, not buffered")

    async def test_keep_alive_serves_two_requests_on_one_connection(self):
        await self.boot()
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        for i in range(2):
            writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "k"}, chat_body("light", text(f"ka{i}")), self.key, close=False))
            await writer.drain()
            status, headers = await read_head(reader)
            self.assertEqual(status, 200)
            await read_body(reader, headers)
        writer.write(build_request("GET", "/health", close=False))
        status, headers = await read_head(reader)
        self.assertEqual(status, 200)
        writer.close()
        self.assertEqual(self.light.starts, ["ka0", "ka1"])

    async def test_chunked_request_body_and_expect_continue(self):
        await self.boot()
        payload = chat_body("light", text("chunked"))
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        head = f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {self.key}\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
        half = len(payload) // 2
        writer.write(head.encode() + b"%x\r\n" % half + payload[:half] + b"\r\n")
        await writer.drain()
        await asyncio.sleep(0.05)
        writer.write(b"%x\r\n" % (len(payload) - half) + payload[half:] + b"\r\n0\r\n\r\n")
        status, headers = await read_head(reader)
        self.assertEqual(status, 200)
        writer.close()
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        payload = chat_body("light", text("expect"))
        writer.write((f"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {self.key}\r\nContent-Type: application/json\r\nExpect: 100-continue\r\n"
                      f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n").encode())
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), 2)
        self.assertTrue(line.startswith(b"HTTP/1.1 100"))
        await reader.readline()
        writer.write(payload)
        status, headers = await read_head(reader)
        self.assertEqual(status, 200)
        writer.close()
        self.assertEqual(self.light.starts, ["chunked", "expect"])

    async def test_bad_requests(self):
        await self.boot({"limits": {"max_body_bytes": 2048}})
        self.assertEqual((await self.chat(None, "x", body=b"{not json")).status, 400)
        self.assertEqual((await self.chat(None, "x", body=b"[1,2]")).status, 400)
        r = await http("POST", "/v1/chat/completions", key=self.key, headers={"Content-Length": "999999"})
        self.assertEqual(r.status, 413)

        async def raw(data):
            reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
            writer.write(data)
            await writer.drain()
            try:
                status, _ = await asyncio.wait_for(read_head(reader), 3)
            except (asyncio.IncompleteReadError, ConnectionError):
                status = None
            writer.close()
            return status
        self.assertEqual(await raw(b"GET /health HTTP/1.1\r\nHost: x\r\nX-Big: " + b"a" * 20000 + b"\r\n\r\n"), 431)
        self.assertEqual(await raw(b"GET /health HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\nContent-Length: 6\r\n\r\n"), 400)
        self.assertEqual(await raw(b"POST /health HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n"), 400)
        self.assertEqual(await raw(b"POST /health HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: gzip\r\n\r\n"), 501)
        self.assertEqual(await raw(b"GARBAGE\r\n\r\n"), 400)
        self.assertEqual(await raw(b"GET /health HTTP/2.0\r\n\r\n"), 505)
        self.assertEqual(await raw(b"GET health HTTP/1.1\r\n\r\n"), 400)
        self.assertEqual(await raw(b"GET /health HTTP/1.1\r\nBad Header: x\r\n\r\n"), 400)
        self.assertEqual(await raw(b"POST /health HTTP/1.1\r\nContent-Length: 12x\r\n\r\n"), 400)

    async def test_slow_client_is_cut_off(self):
        await self.boot({"limits": {"header_timeout_s": 0.4, "body_timeout_s": 0.4}})
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(b"GET /he")
        await writer.drain()
        t0 = time.monotonic()
        data = await asyncio.wait_for(reader.read(), 3)                       # server answers 408 and closes
        self.assertTrue(data == b"" or data.startswith(b"HTTP/1.1 408"), data[:40])
        self.assertLess(time.monotonic() - t0, 2)
        writer.close()
        payload = chat_body("light", text("slowbody"))
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.write(f"POST /v1/chat/completions HTTP/1.1\r\nAuthorization: Bearer {self.key}\r\nContent-Length: {len(payload)}\r\n\r\n".encode() + payload[:10])
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), 3)
        self.assertTrue(data == b"" or data.startswith(b"HTTP/1.1 408"), data[:40])
        writer.close()
        self.assertEqual(self.light.starts, [])
        self.assertEqual((await http("GET", "/health")).status, 200)

    async def test_slow_reader_does_not_hold_the_slot_forever(self):
        import socket
        await self.boot({"limits": {"write_timeout_s": 0.5}}, light_delay=0.1)
        reader, writer = await asyncio.open_connection("127.0.0.1", DISP)
        writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
        writer.write(build_request("POST", "/v1/chat/completions", {"X-Client-Id": "slow"},
                                   chat_body("light", text("big [size=16000000]"), True), self.key))
        await writer.drain()                                   # ...and the caller never reads the answer
        await self.until(lambda: self.light.starts == ["big"], what="the request to be served")
        await self.until(lambda: self.app.queues["LIGHT"].sched.in_flight is None, timeout=5, what="the write timeout to free the slot")
        r = await self.chat("light", text("after"), client="other")
        self.assertEqual(r.status, 200)
        writer.close()
        m = await self.metrics()
        self.assertEqual(m['dispatcher_requests_dropped_total{queue="LIGHT",reason="aborted"}'], 1)


class TestScale(DispatcherTestCase):
    async def test_thirty_concurrent_clients_smoke(self):
        await self.boot({"burst": {"grace_s": 0.1}}, light_delay=0.01, heavy_delay=0.02)

        async def session(i):
            out = []
            for j in range(3):
                model = "heavy" if i % 6 == 0 else "light"
                out.append(await self.chat(model, text(f"s{i}-{j}"), client=f"sess-{i}"))
            return out

        t0 = time.monotonic()
        results = await asyncio.gather(*[session(i) for i in range(30)])
        flat = [r for rs in results for r in rs]
        self.assertEqual(len(flat), 90)
        self.assertTrue(all(r.status == 200 for r in flat), sorted({r.status for r in flat}))
        self.assertEqual(self.light.max_conc, 1)
        self.assertEqual(self.heavy.max_conc, 1)
        self.assertEqual(len(self.light.starts) + len(self.heavy.starts), 90)
        self.assertLess(time.monotonic() - t0, 30)
        m = await self.metrics()
        served = sum(v for k, v in m.items() if k.startswith("dispatcher_requests_served_total"))
        self.assertEqual(served, 90)
        self.assertEqual(m['dispatcher_queue_length{queue="LIGHT",priority="1"}'], 0)
        for i in (0, 7, 29):                                          # each session's own requests keep their order
            tags = [t for t in self.light.starts + self.heavy.starts if t.startswith(f"s{i}-")]
            self.assertEqual(sorted(tags), [f"s{i}-0", f"s{i}-1", f"s{i}-2"])

    async def test_client_label_cardinality_is_capped(self):
        await self.boot({"queues": {"LIGHT": {"max_queue": 1000}}}, light_delay=0.0)
        from metrics import MAX_CLIENT_LABELS
        for i in range(MAX_CLIENT_LABELS + 5):
            self.app.metrics.client_label(f"c{i}")
        self.assertEqual(self.app.metrics.client_label("brand-new"), "other")
        self.assertEqual(self.app.metrics.client_label("c0"), "c0")


class TestProcess(unittest.TestCase):
    """The real entry point: config check, start, SIGHUP, SIGTERM, and no secrets in the output."""

    def setUp(self):
        import secrets
        import shutil
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="dproc-", dir=os.environ.get("DISPATCHER_TEST_TMP") or None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.keyvals = {n: secrets.token_hex(16) for n in ("client", "up")}
        for n, v in (("client.key", self.keyvals["client"]), ("up.key", self.keyvals["up"])):
            fd = os.open(os.path.join(self.tmp, n), os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                os.write(fd, (v + "\n").encode())   # synthetic per-run value for a throwaway test directory
            finally:
                os.close(fd)
        self.cfg = os.path.join(self.tmp, "config.json")
        with open(self.cfg, "w") as f:
            json.dump({"listen": {"port": SUBPROC_PORT}, "auth": {"key_files": [os.path.join(self.tmp, "client.key")]},
                       "queues": {"LIGHT": {"upstream": f"http://127.0.0.1:{CLOSED_PORT}", "upstream_key_file": os.path.join(self.tmp, "up.key"),
                                            "models": ["light"]}}, "poll_interval_s": 0.2}, f)
        self.script = os.path.join(os.path.dirname(HERE), "dispatcher.py")

    def test_check_config_and_errors(self):
        r = subprocess.run([sys.executable, self.script, self.cfg, "--check-config"], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("config ok", r.stdout)
        bad = os.path.join(self.tmp, "bad.json")
        with open(bad, "w") as f:
            json.dump({"listen": {"host": "0.0.0.0"}}, f)
        r = subprocess.run([sys.executable, self.script, bad, "--check-config"], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 2)
        self.assertIn("127.0.0.1", r.stderr)
        with open(bad, "w") as f:
            json.dump({"auth": {"key_files": ["/nonexistent/key"]}, "queues": {"A": {"upstream": "http://127.0.0.1:1", "models": ["a"]}}}, f)
        r = subprocess.run([sys.executable, self.script, bad, "--check-config"], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 2)
        self.assertIn("config error: the key files hold no usable key", r.stderr)

    def test_runs_reloads_and_stops_cleanly_without_leaking_keys(self):
        p = subprocess.Popen([sys.executable, self.script, self.cfg], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    out = asyncio.run(http("GET", "/health", port=SUBPROC_PORT, timeout=2))
                    if out.status in (200, 503):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("the dispatcher did not come up")
            r = asyncio.run(http("GET", "/v1/models", key=self.keyvals["client"], port=SUBPROC_PORT))
            self.assertEqual(r.status, 200)
            r = asyncio.run(http("GET", "/v1/models", key="nope" * 8, port=SUBPROC_PORT))
            self.assertEqual(r.status, 401)
            p.send_signal(signal.SIGHUP)
            time.sleep(0.3)
            self.assertIsNone(p.poll())
            p.send_signal(signal.SIGTERM)
            code = p.wait(timeout=10)
            self.assertEqual(code, 0)
        finally:
            if p.poll() is None:
                p.kill()
            out, err = p.communicate()
        for s in self.keyvals.values():
            self.assertNotIn(s, out + err)
        self.assertNotIn("Traceback", err)


if __name__ == "__main__":
    unittest.main()
