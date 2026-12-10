"""Scheduling policy of one dispatcher queue (one queue = one model = `parallel` requests in flight, default 1).

Pure and single-threaded: no asyncio, no I/O. The clock and the timers are injected, so the asyncio server passes
`loop.time` and `loop.call_later`, and the unit tests pass a fake clock.

Policy
- Three priority classes. Class 1 is served first; class 2 gets at least one turn in `class2_every` (default 4) while
  classes 1 and 2 both wait; class 3 only runs when classes 1 and 2 are empty.
- Inside a class the turn goes to the client that was served least recently (ties by the arrival of their oldest request).
  That is round-robin by client. A client that was never served takes its place in the round at its arrival, as if it
  had just been served: it goes behind every client that was served earlier and is already waiting (a fresh
  X-Client-Id on every request therefore buys nothing).
- Parallel slots: with `parallel` = N (must equal llama-server -np) up to N tickets run at once. Each time a slot frees,
  the next ticket is chosen with the same rules (classes, round-robin by client, deadlines) until all slots are busy.
  A ticket that ends (done, aborted) frees only its own slot. N = 1 is the classic behaviour described below.
- Bursts (prompt-cache friendly, only with parallel = 1: a burst reuses the prompt cache of the one slot): the client
  that just got the slot keeps it for up to `burst_max_requests`
  consecutive requests or `burst_max_seconds`, unless a higher class is due, or another client of the same class has
  waited longer than its share (`burst_overdue_factor` x waiting clients x average service time). A client that sends
  its next request right after the previous answer (the usual case: one request at a time per session) is covered by
  a short grace hold of the slot (`burst_grace_s`), only while somebody else waits and only for clients that were
  seen sending a request within `burst_follow_window_s` of their previous answer (so one-shot clients never make the
  slot idle).
- Every ticket has a deadline. A queued ticket whose deadline passes is dropped (event "expired").
- Admission: `max_queue` queued tickets per queue (QueueFull otherwise), optionally lower for a class, and optional caps of
  queued tickets per client id (`client_max_queue`) and per owner, normally the key file (`key_max_queue`).
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field

QUEUED, RUNNING, DONE, DROPPED = "queued", "running", "done", "dropped"
CLASSES = (1, 2, 3)
EWMA_ALPHA = 0.2
LAST_TURN_KEEP = 4096


class QueueFull(Exception):
    def __init__(self, reason: str, retry_after: int):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


@dataclass
class Policy:
    max_queue: int = 200
    class_max_queue: dict = field(default_factory=dict)   # {3: 100}: a class may not hold more than this many queued tickets
    class2_every: int = 4
    burst_max_requests: int = 4
    burst_max_seconds: float = 10.0
    burst_overdue_factor: float = 2.0
    burst_grace_s: float = 0.25
    burst_follow_window_s: float = 2.0
    initial_service_s: float = 5.0
    parallel: int = 1                       # requests in flight at once (= llama-server -np); 1 = one at a time, with bursts
    client_max_queue: int | None = None     # queued tickets of one client (None = no cap)
    key_max_queue: int | None = None        # queued tickets of one owner (None = no cap)


class Ticket:
    __slots__ = ("seq", "client", "owner", "cls", "enq_at", "deadline_at", "on_event", "state", "timer", "started_at", "wait_s", "service_s")

    def __init__(self, seq, client, cls, enq_at, deadline_at, on_event, owner=None):
        self.seq = seq
        self.client = client
        self.owner = owner
        self.cls = cls
        self.enq_at = enq_at
        self.deadline_at = deadline_at
        self.on_event = on_event      # called once with "run", "expired" or "shutdown"
        self.state = QUEUED
        self.timer = None
        self.started_at = None
        self.wait_s = None
        self.service_s = None


class _Burst:
    __slots__ = ("client", "cls", "count", "start", "holding_until", "hold_timer")

    def __init__(self, client, cls, start):
        self.client = client
        self.cls = cls
        self.count = 1
        self.start = start
        self.holding_until = None
        self.hold_timer = None


class QueueScheduler:
    def __init__(self, name, policy, now, call_later, hook=None):
        self.name = name
        self.policy = policy
        self.now = now
        self.call_later = call_later          # call_later(delay, callback) -> handle with .cancel()
        self.hook = hook or (lambda event, **kw: None)
        self.classes = {c: {} for c in CLASSES}       # class -> {client: deque-like list of tickets, oldest first}
        self.last_turn = {c: {} for c in CLASSES}     # class -> {client: turn number of its last dispatch}
        self.entry = {c: {} for c in CLASSES}         # class -> {client: place in the round} of waiting clients that were never served
        self.by_client = {}                           # client -> queued tickets
        self.by_owner = {}                            # owner (key file) -> queued tickets
        self.turn = 0
        self.streak = 0                               # class-1 dispatches since the last class-2 dispatch while class 2 waited
        self.running = []                             # tickets in flight, oldest first (at most policy.parallel)
        self.burst = None
        self.avg_service = None
        self.last_done = {}                           # client -> time its last request finished
        self.follows = {}                             # client -> True when its last request came soon after the previous answer
        self.closed = False
        self._seq = itertools.count(1)

    # ------------------------------------------------------------------ read-only views
    @property
    def in_flight(self):
        """The oldest running ticket, or None when nothing runs (with parallel = 1: the one running ticket)."""
        return self.running[0] if self.running else None

    def in_flight_count(self):
        return len(self.running)

    def queued(self, cls=None):
        classes = CLASSES if cls is None else (cls,)
        return sum(len(q) for c in classes for q in self.classes[c].values())

    def waiting_clients(self, cls):
        return len(self.classes[cls])

    def oldest_wait(self, cls):
        now = self.now()
        oldest = [q[0].enq_at for q in self.classes[cls].values()]
        return max(0.0, now - min(oldest)) if oldest else 0.0

    def service_estimate(self):
        return self.avg_service if self.avg_service is not None else self.policy.initial_service_s

    def retry_after(self):
        """Seconds a refused caller should wait: about two service times, shared by the parallel slots."""
        return max(1, min(30, math.ceil(2 * self.service_estimate() / self.policy.parallel)))

    # ------------------------------------------------------------------ API
    def submit(self, client, cls, deadline_s, on_event, owner=None):
        """Queue a request. Raises QueueFull. `on_event("run"|"expired"|"shutdown")` may be called before submit returns."""
        if self.closed:
            raise QueueFull("shutdown", 5)
        if self.queued() >= self.policy.max_queue:
            raise QueueFull("queue_full", self.retry_after())
        cap = self.policy.class_max_queue.get(cls)
        if cap is not None and self.queued(cls) >= cap:
            raise QueueFull("class_limit", self.retry_after())
        pol = self.policy
        if pol.client_max_queue is not None and self.by_client.get(client, 0) >= pol.client_max_queue:
            raise QueueFull("client_limit", self.retry_after())
        if owner is not None and pol.key_max_queue is not None and self.by_owner.get(owner, 0) >= pol.key_max_queue:
            raise QueueFull("key_limit", self.retry_after())
        now = self.now()
        done = self.last_done.get(client)
        if done is not None:
            self.follows[client] = now - done <= self.policy.burst_follow_window_s
        t = Ticket(next(self._seq), client, cls, now, now + deadline_s, on_event, owner)
        if client not in self.classes[cls] and client not in self.last_turn[cls]:
            self.entry[cls][client] = self.turn + 0.5          # never served: behind everyone served before this moment
        self.classes[cls].setdefault(client, []).append(t)
        self._count(t, 1)
        t.timer = self.call_later(max(0.0, deadline_s), lambda: self._expire(t))
        self._dispatch()
        return t

    def finish(self, t, ok=False):
        """The handler is done with the ticket (always call it, in a finally). Returns the service time of a running ticket."""
        if t.state == QUEUED:
            self._drop(t)
        elif t.state == RUNNING:
            return self._release(t, ok)
        return None

    def close(self):
        """Shutdown: reject everything that still waits."""
        self.closed = True
        self._end_burst("shutdown")
        for cls in CLASSES:
            for q in list(self.classes[cls].values()):
                for t in list(q):
                    self._drop(t)
                    t.on_event("shutdown")

    # ------------------------------------------------------------------ internals
    def _count(self, t, d):
        """Queued tickets per client and per owner."""
        for table, k in ((self.by_client, t.client), (self.by_owner, t.owner)):
            if k is None:
                continue
            n = table.get(k, 0) + d
            if n > 0:
                table[k] = n
            else:
                table.pop(k, None)

    def _drop(self, t):
        if t.state != QUEUED:
            return
        t.state = DROPPED
        self._count(t, -1)
        if t.timer is not None:
            t.timer.cancel()
            t.timer = None
        q = self.classes[t.cls].get(t.client)
        if q is not None:
            try:
                q.remove(t)
            except ValueError:
                pass
            if not q:
                del self.classes[t.cls][t.client]
                self.entry[t.cls].pop(t.client, None)

    def _expire(self, t):
        if t.state == QUEUED:
            t.timer = None
            self._drop(t)
            t.on_event("expired")

    def _choose_class(self, assume=None):
        """Class that gets the next turn (None = nothing waits). `assume` counts that class as non-empty."""
        w1 = bool(self.classes[1]) or assume == 1
        w2 = bool(self.classes[2]) or assume == 2
        w3 = bool(self.classes[3]) or assume == 3
        if w1 and w2:
            return 2 if self.streak >= self.policy.class2_every - 1 else 1
        if w1:
            return 1
        if w2:
            return 2
        return 3 if w3 else None

    def _others_overdue(self, cls, client, now):
        queues = self.classes[cls]
        waiting = len(queues) + (0 if client in queues else 1)
        share = self.policy.burst_overdue_factor * waiting * self.service_estimate()
        for c, q in queues.items():
            if c != client and now - q[0].enq_at > share:
                return True
        return False

    def _others_waiting(self, client):
        return any(c != client for cls in CLASSES for c in self.classes[cls])

    def _burst_blocked(self, b, now):
        """Reason why the burst may not go on, or None."""
        p = self.policy
        if b.count >= p.burst_max_requests:
            return "max_requests"
        if now - b.start >= p.burst_max_seconds:
            return "max_seconds"
        if self._choose_class(assume=b.cls) != b.cls:
            return "priority"
        if self._others_overdue(b.cls, b.client, now):
            return "overdue"
        return None

    def _end_burst(self, reason):
        b = self.burst
        if b is None:
            return
        self.burst = None
        if b.hold_timer is not None:
            b.hold_timer.cancel()
        self.hook("burst_end", reason=reason, count=b.count, client=b.client)

    def _pick(self, now):
        b = self.burst
        if b is not None:
            reason = self._burst_blocked(b, now)
            if reason is None:
                q = self.classes[b.cls].get(b.client)
                if q:
                    return q[0]
                if b.holding_until is not None and now < b.holding_until:
                    return None                       # keep the slot for the burst client's next request
                reason = "no_followup"
            self._end_burst(reason)
        chosen = self._choose_class()
        if chosen is None:
            return None
        best = None
        best_key = None
        last = self.last_turn[chosen]
        entry = self.entry[chosen]
        for client, q in self.classes[chosen].items():
            rank = last.get(client)
            if rank is None:
                rank = entry.get(client, self.turn + 0.5)
            key = (rank, q[0].seq)
            if best_key is None or key < best_key:
                best, best_key = q[0], key
        return best

    def _dispatch(self):
        """Start tickets until every slot is busy or nothing (that may run now) waits."""
        while not self.closed and len(self.running) < self.policy.parallel:
            t = self._pick(self.now())
            if t is None:
                return
            self._grant(t)

    def _grant(self, t):
        now = self.now()
        q = self.classes[t.cls][t.client]
        q.remove(t)
        self._count(t, -1)
        if not q:
            del self.classes[t.cls][t.client]
        self.entry[t.cls].pop(t.client, None)                  # served now: its place in the round is the turn it gets
        if t.timer is not None:
            t.timer.cancel()
            t.timer = None
        self.turn += 1
        last = self.last_turn[t.cls]
        last[t.client] = self.turn
        if len(last) > LAST_TURN_KEEP:                 # forget the oldest half (they re-enter the round at the back)
            for client, _ in sorted(last.items(), key=lambda kv: kv[1])[: len(last) // 2]:
                del last[client]
        if t.cls == 1 and self.classes[2]:
            self.streak += 1
        else:
            self.streak = 0
        if self.policy.parallel == 1:
            b = self.burst
            if b is not None and b.client == t.client and b.cls == t.cls:
                b.count += 1
                b.holding_until = None
                self.hook("burst_continue", client=t.client, count=b.count)
            else:
                self._end_burst("switched")
                self.burst = _Burst(t.client, t.cls, now)
        t.state = RUNNING
        t.started_at = now
        t.wait_s = now - t.enq_at
        self.running.append(t)
        self.hook("granted", cls=t.cls, client=t.client, wait_s=t.wait_s)
        t.on_event("run")

    def _release(self, t, ok):
        now = self.now()
        t.state = DONE
        t.service_s = now - t.started_at
        self.running.remove(t)
        if ok:
            s = t.service_s
            self.avg_service = s if self.avg_service is None else (1 - EWMA_ALPHA) * self.avg_service + EWMA_ALPHA * s
        self.last_done[t.client] = now
        if len(self.last_done) > LAST_TURN_KEEP:
            for client, _ in sorted(self.last_done.items(), key=lambda kv: kv[1])[: len(self.last_done) // 2]:
                del self.last_done[client]
                self.follows.pop(client, None)
        b = self.burst
        if b is not None and self.policy.parallel == 1 and b.client == t.client and b.cls == t.cls:
            grace = self.policy.burst_grace_s
            if (grace > 0 and self.follows.get(t.client) and not self.classes[b.cls].get(b.client) and self._others_waiting(b.client)
                    and self._burst_blocked(b, now) is None):
                b.holding_until = now + grace
                b.hold_timer = self.call_later(grace, self._hold_expired)
        self._dispatch()
        return t.service_s

    def _hold_expired(self):
        b = self.burst
        if b is not None:
            b.holding_until = None
            b.hold_timer = None
        self._dispatch()
