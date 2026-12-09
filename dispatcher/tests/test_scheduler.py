"""Deterministic tests of the queue policy (fake clock, no sockets) and of the config."""

from __future__ import annotations

import contextlib
import os
import random
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from config import ConfigError, parse_config      # noqa: E402
from scheduler import DONE, DROPPED, QUEUED, RUNNING, Policy, QueueFull, QueueScheduler   # noqa: E402


class Handle:
    def __init__(self, when, seq, cb):
        self.when, self.seq, self.cb, self.cancelled = when, seq, cb, False

    def cancel(self):
        self.cancelled = True


class FakeTime:
    def __init__(self):
        self.t = 0.0
        self.timers = []
        self.n = 0

    def now(self):
        return self.t

    def call_later(self, delay, cb):
        h = Handle(self.t + delay, self.n, cb)
        self.n += 1
        self.timers.append(h)
        return h

    def advance(self, dt):
        end = self.t + dt
        while True:
            due = [h for h in self.timers if not h.cancelled and h.when <= end]
            if not due:
                break
            h = min(due, key=lambda x: (x.when, x.seq))
            self.timers.remove(h)
            self.t = max(self.t, h.when)
            h.cb()
        self.t = end


class Sim:
    def __init__(self, **policy):
        self.ft = FakeTime()
        self.events = []
        self.hooks = []
        self.order = []
        self.tickets = {}
        self.names = {}
        self.sched = QueueScheduler("Q", Policy(**policy), self.ft.now, self.ft.call_later, hook=lambda e, **kw: self.hooks.append((e, kw)))
        self.n = 0

    def submit(self, client, cls=1, deadline=10_000, name=None, owner=None):
        self.n += 1
        name = name or f"{client}{self.n}"

        def ev(r, name=name):
            self.events.append((name, r))
            if r == "run":
                self.order.append(name)
        t = self.sched.submit(client, cls, deadline, ev, owner)
        self.tickets[name] = t
        self.names[id(t)] = name
        return name

    def complete(self, dur=1.0, ok=True):
        t = self.sched.in_flight
        self.ft.advance(dur)
        self.sched.finish(t, ok)

    def drain(self, dur=1.0, limit=1000):
        for _ in range(limit):
            if self.sched.in_flight is not None:
                self.complete(dur)
            elif self.sched.queued():
                self.ft.advance(0.05)
            else:
                return
        raise AssertionError("did not drain")

    def burst_reasons(self):
        return [kw["reason"] for e, kw in self.hooks if e == "burst_end"]


class TestPolicy(unittest.TestCase):
    def test_idle_queue_grants_at_once_and_only_one_runs(self):
        s = Sim(burst_grace_s=0)
        a = s.submit("A")
        b = s.submit("B")
        self.assertEqual(s.order, [a])
        self.assertEqual(s.sched.queued(), 1)
        s.complete()
        self.assertEqual(s.order, [a, b])
        self.assertEqual(s.tickets[a].state, DONE)

    def test_priority_order_and_class_3_last(self):
        s = Sim(burst_grace_s=0)
        z = s.submit("Z")
        c3 = s.submit("c3", 3)
        c2 = s.submit("c2", 2)
        c1 = s.submit("c1", 1)
        s.drain()
        self.assertEqual(s.order, [z, c1, c2, c3])

    def test_class_2_gets_one_turn_in_four(self):
        s = Sim(burst_grace_s=0)
        z = s.submit("Z")
        [s.submit(f"p{i}", 1, name=f"P{i}") for i in range(1, 9)]
        [s.submit(f"q{i}", 2, name=f"Q{i}") for i in range(1, 3)]
        s.drain()
        self.assertEqual(s.order, [z, "P1", "P2", "P3", "Q1", "P4", "P5", "P6", "Q2", "P7", "P8"])

    def test_class_2_alone_is_served_and_class_1_arrival_preempts_next_turn(self):
        s = Sim(burst_grace_s=0)
        z = s.submit("Z")
        s.submit("q1", 2, name="Q1")
        s.submit("q2", 2, name="Q2")
        s.complete()                              # Q1 runs
        s.submit("p", 1, name="P")
        s.complete()
        self.assertEqual(s.order, [z, "Q1", "P"])

    def test_round_robin_by_client_least_recently_served_first(self):
        s = Sim(burst_max_requests=1, burst_grace_s=0)
        s.submit("Z")
        for i in range(20):
            s.submit("A", name=f"A{i}")
        s.submit("B", name="B0")
        s.submit("B", name="B1")
        s.drain()
        self.assertEqual(s.order[1:7], ["A0", "B0", "A1", "B1", "A2", "A3"])

    def test_round_robin_three_clients(self):
        s = Sim(burst_max_requests=1, burst_grace_s=0)
        s.submit("Z")
        for c in "ABC":
            for i in range(3):
                s.submit(c, name=f"{c}{i}")
        s.drain()
        self.assertEqual(s.order[1:], ["A0", "B0", "C0", "A1", "B1", "C1", "A2", "B2", "C2"])

    def test_newcomer_takes_its_place_in_the_round_at_its_arrival(self):
        s = Sim(burst_max_requests=1, burst_grace_s=0)
        s.submit("Z")
        for i in range(5):
            s.submit("A", name=f"A{i}")
        s.complete()                              # A0 runs
        s.submit("N", name="N0")                  # arrives after A was served: behind A's next turn, ahead of A's later ones
        s.drain()
        self.assertEqual(s.order[1:5], ["A0", "A1", "N0", "A2"])

    def test_a_fresh_client_id_does_not_jump_ahead_of_clients_already_waiting(self):
        """Review finding: a new X-Client-Id on every request used to beat every client that had been served before."""
        s = Sim(burst_max_requests=1, burst_grace_s=0)
        s.submit("legit", name="L0")
        s.complete()                              # legit was served once
        s.submit("Z", name="Z0")                  # the slot is busy
        s.submit("legit", name="L1")              # legit waits (served before, so its place is old)
        for i in range(4):                        # the attacker arrives later, with a new id each time
            s.submit(f"evil-{i}", name=f"E{i}")
        s.drain()
        self.assertEqual(s.order[2:], ["L1", "E0", "E1", "E2", "E3"])     # in arrival order, legit first

    def test_newcomers_keep_their_arrival_order(self):
        s = Sim(burst_max_requests=1, burst_grace_s=0)
        s.submit("Z")
        for c in "XYW":
            s.submit(c, name=f"{c}0")
        s.drain()
        self.assertEqual(s.order[1:], ["X0", "Y0", "W0"])

    def test_cap_on_queued_requests_per_client(self):
        s = Sim(client_max_queue=3, burst_grace_s=0)
        s.submit("Z")
        for i in range(3):
            s.submit("one", name=f"O{i}")
        with self.assertRaises(QueueFull) as cm:
            s.submit("one", name="O3")
        self.assertEqual(cm.exception.reason, "client_limit")
        s.submit("other", name="P0")              # somebody else still gets in
        s.drain()
        self.assertEqual(s.sched.by_client, {})
        s.submit("one", name="O4")                # the count went back to zero
        self.assertEqual(s.sched.by_client, {"one": 1} if s.sched.in_flight is None else {})

    def test_cap_on_queued_requests_per_owner_and_it_is_freed_by_drops(self):
        s = Sim(key_max_queue=4, burst_grace_s=0)
        s.submit("Z", owner="k0")
        names = [s.submit(f"c{i}", name=f"K{i}", owner="k1") for i in range(4)]
        with self.assertRaises(QueueFull) as cm:
            s.submit("c9", owner="k1")
        self.assertEqual(cm.exception.reason, "key_limit")
        s.submit("c9", name="Other", owner="k2")  # another key file is not affected
        s.sched.finish(s.tickets[names[0]])       # a queued request is withdrawn (caller hung up): its place is free again
        s.submit("c10", name="K9", owner="k1")
        s.drain()
        self.assertEqual(s.sched.by_owner, {})

    def test_burst_up_to_max_requests(self):
        s = Sim(burst_max_requests=4, burst_overdue_factor=1000, burst_grace_s=0)
        s.submit("Z")
        for i in range(1, 7):
            s.submit("A", name=f"A{i}")
        s.submit("B", name="B1")
        s.drain()
        self.assertEqual(s.order[1:], ["A1", "A2", "A3", "A4", "B1", "A5", "A6"])
        self.assertIn("max_requests", s.burst_reasons())
        self.assertEqual(len([h for h in s.hooks if h[0] == "burst_continue"]), 4)    # A2 A3 A4 and A6

    def test_burst_up_to_max_seconds(self):
        s = Sim(burst_max_requests=10, burst_max_seconds=2.5, burst_overdue_factor=1000, burst_grace_s=0)
        s.submit("Z")
        for i in range(1, 7):
            s.submit("A", name=f"A{i}")
        s.submit("B", name="B1")
        s.drain(dur=1.0)
        self.assertEqual(s.order[1:6], ["A1", "A2", "A3", "B1", "A4"])
        self.assertIn("max_seconds", s.burst_reasons())

    def test_burst_cut_when_another_client_waited_longer_than_its_share(self):
        # service time 1 s, 2 waiting clients, factor 1.5: B is overdue after waiting more than 3 s
        s = Sim(burst_max_requests=10, burst_overdue_factor=1.5, burst_grace_s=0)
        s.submit("Z")
        for i in range(1, 9):
            s.submit("A", name=f"A{i}")
        s.complete(1.0)                           # Z done, A1 runs; B arrives only now and has waited 0
        s.submit("B", name="B1")
        s.drain(dur=1.0)
        order = s.order
        self.assertEqual(order[1:5], ["A1", "A2", "A3", "A4"])
        self.assertEqual(order[5], "B1")
        self.assertIn("overdue", s.burst_reasons())

    def test_burst_not_cut_for_a_class_it_outranks_but_cut_for_a_higher_class(self):
        s = Sim(burst_max_requests=10, burst_overdue_factor=1000, burst_grace_s=0)
        s.submit("Z")
        for i in range(1, 5):
            s.submit("A", 2, name=f"A{i}")
        s.complete()                              # A1 runs (class 2)
        s.submit("P", 1, name="P1")               # a class-1 request cuts A's burst
        s.complete()
        self.assertEqual(s.order[1:3], ["A1", "P1"])
        self.assertIn("priority", s.burst_reasons())

    def test_burst_gives_way_to_the_class_2_turn(self):
        s = Sim(burst_max_requests=10, burst_overdue_factor=1000, burst_grace_s=0)
        s.submit("Z")
        for i in range(1, 9):
            s.submit("A", 1, name=f"A{i}")
        s.submit("Q", 2, name="Q1")
        s.drain()
        self.assertEqual(s.order[1:6], ["A1", "A2", "A3", "Q1", "A4"])

    def test_grace_hold_keeps_the_slot_for_a_follower(self):
        s = Sim(burst_max_requests=4, burst_overdue_factor=1000, burst_grace_s=0.25, burst_follow_window_s=2.0)
        s.submit("Z")
        s.submit("A", name="A1")
        for i in range(1, 5):
            s.submit("B", name=f"B{i}")
        s.complete()                              # A1 runs; A has no history: no hold afterwards
        s.complete()                              # B1 runs (A1 done, A not a known follower)
        s.submit("A", name="A2")             # A sends its next request at once: now it is a follower
        s.complete()                              # B2 (burst of B goes on: B3 B4 are queued)
        s.complete()
        s.complete()
        s.complete()                              # B4 done -> A2 runs
        self.assertEqual(s.order[1:7], ["A1", "B1", "B2", "B3", "B4", "A2"])
        s.submit("B", name="B5")
        s.complete(1.0)                           # A2 done; B5 waits; A follows -> hold the slot
        self.assertIsNone(s.sched.in_flight)
        s.ft.advance(0.1)
        s.submit("A", name="A3")                  # the follow-up arrives inside the grace
        self.assertEqual(s.order[-1], "A3")
        self.assertEqual(s.sched.in_flight, s.tickets["A3"])

    def test_grace_hold_expires_and_passes_the_turn(self):
        s = Sim(burst_max_requests=4, burst_overdue_factor=1000, burst_grace_s=0.25, burst_follow_window_s=2.0)
        s.submit("A", name="A1")
        s.submit("B", name="B1")
        s.complete()
        s.submit("A", name="A2")                  # A is a follower from now on
        s.complete()                              # B1 done... A2 runs next (A2 queued before B anything else)
        s.submit("B", name="B2")
        s.complete()                              # A2 done; B2 waits, A is a follower: hold
        self.assertIsNone(s.sched.in_flight)
        s.ft.advance(0.3)                         # no follow-up: the grace is over
        self.assertEqual(s.order[-1], "B2")

    def test_no_hold_for_clients_that_never_follow_up(self):
        s = Sim(burst_max_requests=4, burst_grace_s=0.25)
        s.submit("A", name="A1")
        s.submit("B", name="B1")
        s.complete()
        self.assertEqual(s.sched.in_flight, s.tickets["B1"])     # no idle slot

    def test_no_hold_when_nobody_else_waits(self):
        s = Sim(burst_grace_s=0.25)
        s.submit("A", name="A1")
        s.complete()
        s.submit("A", name="A2")
        s.complete()
        s.submit("A", name="A3")
        self.assertEqual(s.order[-1], "A3")

    def test_deadline_drops_a_waiting_ticket_without_running_it(self):
        s = Sim(burst_grace_s=0)
        z = s.submit("Z")
        s.submit("D", deadline=5, name="D")
        s.submit("K", deadline=50, name="K")
        s.ft.advance(6)
        self.assertIn(("D", "expired"), s.events)
        self.assertEqual(s.tickets["D"].state, DROPPED)
        self.assertEqual(s.sched.queued(), 1)
        s.drain()
        self.assertEqual(s.order, [z, "K"])

    def test_finish_on_a_queued_ticket_removes_it(self):
        s = Sim(burst_grace_s=0)
        s.submit("Z")
        a = s.submit("A")
        self.assertEqual(s.sched.queued(), 1)
        s.sched.finish(s.tickets[a])
        self.assertEqual(s.sched.queued(), 0)
        self.assertEqual(s.tickets[a].state, DROPPED)
        s.ft.advance(100_000)
        self.assertNotIn((a, "expired"), s.events)

    def test_queue_full_and_class_limit(self):
        s = Sim(max_queue=3, class_max_queue={3: 1}, burst_grace_s=0)
        s.submit("Z")
        s.submit("a")
        s.submit("b", 3)
        with self.assertRaises(QueueFull) as cm:
            s.submit("c", 3)
        self.assertEqual(cm.exception.reason, "class_limit")
        s.submit("d")
        with self.assertRaises(QueueFull) as cm:
            s.submit("e")
        self.assertEqual(cm.exception.reason, "queue_full")
        self.assertGreaterEqual(cm.exception.retry_after, 1)
        self.assertLessEqual(cm.exception.retry_after, 30)

    def test_close_rejects_waiting_tickets(self):
        s = Sim(burst_grace_s=0)
        z = s.submit("Z")
        w = s.submit("W")
        s.sched.close()
        self.assertIn((w, "shutdown"), s.events)
        s.sched.finish(s.tickets[z], ok=True)
        self.assertEqual(s.order, [z])
        with self.assertRaises(QueueFull):
            s.submit("late")

    def test_service_estimate_follows_successful_requests_only(self):
        s = Sim(initial_service_s=7, burst_grace_s=0)
        self.assertEqual(s.sched.service_estimate(), 7)
        s.submit("A")
        s.complete(2.0, ok=True)
        self.assertEqual(s.sched.service_estimate(), 2.0)
        s.submit("A")
        s.complete(100.0, ok=False)
        self.assertEqual(s.sched.service_estimate(), 2.0)


class TestFuzz(unittest.TestCase):
    def run_seed(self, seed):
        rnd = random.Random(seed)
        s = Sim(max_queue=30, client_max_queue=rnd.choice([3, 10]), key_max_queue=rnd.choice([8, 20]),
                burst_max_requests=rnd.choice([1, 2, 4]), burst_max_seconds=rnd.choice([1, 10]),
                burst_overdue_factor=rnd.choice([0.5, 2, 1000]), burst_grace_s=rnd.choice([0, 0.25]), burst_follow_window_s=2.0)
        clients = [f"c{i}" for i in range(6)]
        outstanding = []
        for step in range(400):
            op = rnd.random()
            if op < 0.5:
                cls = rnd.choice([1, 1, 1, 2, 2, 3])
                try:
                    name = s.submit(rnd.choice(clients), cls, deadline=rnd.choice([0.5, 5, 50, 5000]), owner=rnd.choice(["k1", "k2"]))
                    outstanding.append(name)
                except QueueFull:
                    pass
            elif op < 0.8 and s.sched.in_flight is not None:
                s.complete(rnd.choice([0.05, 0.5, 1.0, 3.0]), ok=rnd.random() < 0.9)
            elif op < 0.9 and outstanding:
                t = s.tickets[rnd.choice(outstanding)]
                s.sched.finish(t, ok=False)
            else:
                s.ft.advance(rnd.choice([0.01, 0.2, 1, 6]))
            self.check_invariants(s)
        # let everything finish
        for _ in range(2000):
            if s.sched.in_flight is not None:
                s.complete(0.3)
            elif s.sched.queued():
                s.ft.advance(0.3)
            else:
                break
            self.check_invariants(s)
        self.assertEqual(s.sched.queued(), 0)
        self.assertIsNone(s.sched.in_flight)
        for name, t in s.tickets.items():
            self.assertIn(t.state, (DONE, DROPPED), name)
        # every ticket got exactly one scheduler event at most
        seen = {}
        for name, ev in s.events:
            seen[name] = seen.get(name, 0) + 1
        self.assertTrue(all(n == 1 for n in seen.values()))
        # class 3 never ran while class 1 or 2 waited (checked below through the grant log), class 2 never starved
        return s

    def check_invariants(self, s):
        sc = s.sched
        running = [t for t in s.tickets.values() if t.state == RUNNING]
        self.assertLessEqual(len(running), 1)
        self.assertEqual(sc.in_flight, running[0] if running else None)
        queued = [t for t in s.tickets.values() if t.state == QUEUED]
        self.assertEqual(len(queued), sc.queued())
        for table, attr in ((sc.by_client, "client"), (sc.by_owner, "owner")):          # the per-client / per-owner counts match the queue
            expect = {}
            for t in queued:
                expect[getattr(t, attr)] = expect.get(getattr(t, attr), 0) + 1
            self.assertEqual(table, expect)
        for cls in (1, 2, 3):                                                           # places in the round exist only for waiting clients
            self.assertTrue(set(sc.entry[cls]) <= set(sc.classes[cls]))
        if sc.in_flight is None and sc.queued() > 0:                       # an idle slot with waiting requests is only a grace hold
            b = sc.burst
            self.assertTrue(b is not None and b.holding_until is not None and b.holding_until >= s.ft.now() - 1e-9,
                            "slot idle while requests wait")

    def test_random_traffic_keeps_the_invariants(self):
        for seed in range(60):
            with self.subTest(seed=seed):
                self.run_seed(seed)

    def test_class_rules_hold_under_random_traffic(self):
        for seed in range(30):
            rnd = random.Random(1000 + seed)
            s = Sim(max_queue=50, burst_max_requests=rnd.choice([1, 4]), burst_grace_s=0, burst_overdue_factor=2.0)
            run = 0
            for step in range(300):
                if rnd.random() < 0.6:
                    try:
                        s.submit(rnd.choice("ABCDEF"), rnd.choice([1, 1, 2, 3]))
                    except QueueFull:
                        pass
                if s.sched.in_flight is not None and rnd.random() < 0.7:
                    s.complete(1.0)
                    nxt = s.sched.in_flight
                    if nxt is not None:
                        if nxt.cls == 3:
                            self.assertEqual(s.sched.queued(1) + s.sched.queued(2), 0, f"seed {seed}: class 3 ran while others waited")
                        if nxt.cls == 1 and s.sched.queued(2) > 0:
                            run += 1
                            self.assertLessEqual(run, 3, f"seed {seed}: class 2 starved")
                        else:
                            run = 0


class TestConfig(unittest.TestCase):
    def base(self):
        return {"auth": {"key_files": ["/k"]}, "queues": {"A": {"upstream": "http://127.0.0.1:8080", "models": ["a"]}}}

    def test_valid_minimal_config(self):
        cfg = parse_config(self.base())
        self.assertEqual((cfg.host, cfg.port), ("127.0.0.1", 8090))
        self.assertEqual(cfg.alias_map, {"a": "A"})
        self.assertEqual(cfg.deadline_s[1], 300)

    def test_rejects_non_loopback_listen_and_upstream(self):
        c = self.base()
        c["listen"] = {"host": "0.0.0.0"}
        with self.assertRaises(ConfigError):
            parse_config(c)
        c = self.base()
        c["queues"]["A"]["upstream"] = "http://192.0.2.5:8080"
        with self.assertRaises(ConfigError):
            parse_config(c)
        c["queues"]["A"]["upstream"] = "https://127.0.0.1:8080"
        with self.assertRaises(ConfigError):
            parse_config(c)

    def test_rejects_typos_duplicates_and_bad_values(self):
        for mutate in (
            lambda c: c.update(burts={}),
            lambda c: c["queues"]["A"].update(max_queu=3),
            lambda c: c["queues"].update(B={"upstream": "http://127.0.0.1:8081", "models": ["a"]}),
            lambda c: c["queues"]["A"].update(models=[]),
            lambda c: c.update(auth={"key_files": []}),
            lambda c: c.update(default_queue="Z"),
            lambda c: c.update(priority={"client_prefix": {"job:": 7}}),
            lambda c: c.update(burst={"max_requests": 0}),
            lambda c: c["queues"]["A"].update(max_queue=True),
        ):
            c = self.base()
            mutate(c)
            with self.assertRaises(ConfigError, msg=str(c)):
                parse_config(c)

    def test_comment_keys_are_allowed(self):
        c = self.base()
        c["_comment"] = "x"
        c["queues"]["A"]["_note"] = "y"
        parse_config(c)

    def test_the_deprecated_yaml_repair_key_is_accepted_and_ignored(self):
        """Older configs carry `yaml_repair`: they must still load; the key does nothing (a warning when it is true)."""
        for value in (False, True):
            c = self.base()
            c["queues"]["A"]["yaml_repair"] = value
            with self.assertLogs("dispatcher", "WARNING") if value else contextlib.nullcontext():
                cfg = parse_config(c)
            self.assertFalse(hasattr(cfg.queues["A"], "yaml_repair"))
        c = self.base()
        c["queues"]["A"]["yaml_repair"] = "yes"
        with self.assertRaises(ConfigError):
            parse_config(c)


if __name__ == "__main__":
    unittest.main()
