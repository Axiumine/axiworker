#!/usr/bin/env python3
"""Useful, gentle load for the queue: a read-only audit of a git repository by the local model.

Several simulated agent sessions (each its own X-Client-Id, "batch:" prefix = lowest priority, so real sessions always go first) ask
the model one narrow yes/no question per chunk of every tracked text file ("does this text contain a hard-coded secret?").
Each session has at most one request in flight and waits between requests, so the model is never flooded: with the defaults
(5 sessions, 3 s pause, about 1.7 requests a second at 0.2 s each) the model is busy roughly a third of the time. The result is a report of the YES answers to review by hand.
The answers are unverified hints of a small model, never findings.

    python3 -I dispatcher/tools/repo_audit_load.py --key-file /etc/localworker/key --duration 300

Nothing is sent that is not a chunk of a tracked file of the repository you point it at; the report holds file names, line ranges and
YES/NO, never file contents or model text. Standard library only. The key is read from a file and never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

QUESTIONS = (
    ("secret", "Does this text contain a hard-coded password, API key, access token or private key (not a placeholder, not an example)?"),
    ("injection", "Does this code build a shell command or an SQL statement by joining strings that may come from a user or a request?"),
    ("private-name", "Does this text contain a private network IP address (10.x, 172.16-31.x, 192.168.x) or a real machine host name?"),
    ("swallow", "Does this code catch an exception or an error and silently ignore it?"),
    ("todo", "Does this text contain a TODO, FIXME or a note that something is not finished?"),
)
TEXT_SUFFIXES = (".py", ".cjs", ".js", ".sh", ".md", ".yml", ".yaml", ".json", ".sql", ".service", ".in", ".conf", ".example", ".txt")
MAX_FILE_BYTES = 200_000
SKIP_PARTS = ("grafana/dashboards/", "grafana/library/screenshots/", "LICENSE")
STOP = threading.Event()


def tracked_files(root):
    out = subprocess.run(["git", "-C", root, "ls-files", "-z"], capture_output=True, check=True).stdout.decode("utf-8", "replace")
    files = []
    for rel in filter(None, out.split("\0")):
        if rel.endswith(TEXT_SUFFIXES) and not any(p in rel for p in SKIP_PARTS):
            path = os.path.join(root, rel)
            try:
                if 0 < os.path.getsize(path) <= MAX_FILE_BYTES:
                    files.append(rel)
            except OSError:
                pass
    return files


def chunks(text, max_chars=6000):
    """Yield (first_line, last_line, chunk) with whole lines, at most max_chars each."""
    lines, start, buf, size = text.splitlines(), 1, [], 0
    for no, line in enumerate(lines, 1):
        if buf and size + len(line) + 1 > max_chars:
            yield start, no - 1, "\n".join(buf)
            start, buf, size = no, [], 0
        buf.append(line)
        size += len(line) + 1
    if buf:
        yield start, start + len(buf) - 1, "\n".join(buf)


def parse_answer(text):
    """YES, NO, or None when the model said something else."""
    word = (text or "").strip().upper().lstrip("*\"' `").split()
    first = word[0].strip(".,:;!*\"'`") if word else ""
    return first if first in ("YES", "NO") else None


def build_work(root, files, seed):
    work = []
    for rel in files:
        try:
            with open(os.path.join(root, rel), encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError):
            continue
        for a, b, chunk in chunks(text):
            work.append((rel, a, b, chunk))
    random.Random(seed).shuffle(work)
    return work


class Api:
    def __init__(self, url, key):
        self.url, self.key = url.rstrip("/"), key

    def call(self, method, path, body=None, headers=None, timeout=120):
        h = {"Authorization": "Bearer " + self.key, "Accept": "application/json", **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, {}
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            return 0, {}


def session(name, qkey, qtext, api, model, work, lock, state, args, report):
    client = f"{args.prefix}audit-{name}"
    while not STOP.is_set() and time.monotonic() < state["end"]:
        if not work:
            return
        rel, a, b, chunk = work.pop()          # every session has its own list: its question over all chunks
        prompt = f"{qtext}\n\nAnswer with one word, YES or NO.\n\n--- {os.path.basename(rel)} ---\n{chunk}"
        t0 = time.monotonic()
        status, body = api.call("POST", "/v1/chat/completions",
                                {"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": 4, "temperature": 0, "stream": False},
                                {"X-Client-Id": client, "X-Deadline-S": str(args.deadline)})
        ms = round((time.monotonic() - t0) * 1000)
        answer = None
        if status == 200:
            try:
                answer = parse_answer(body["choices"][0]["message"]["content"])
            except (KeyError, IndexError, TypeError):
                pass
        with lock:
            state["sent"] += 1
            state["ok"] += status == 200
            state["yes"] += answer == "YES"
            report.write(json.dumps({"file": rel, "lines": [a, b], "question": qkey, "answer": answer, "status": status, "ms": ms, "client": client}) + "\n")
            report.flush()
        pause = args.pause * (3 if status in (0, 429, 503) else 1) * random.uniform(0.7, 1.3)   # back off when the queue is full or down
        STOP.wait(pause)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", default="http://127.0.0.1:8090", help="dispatcher URL (default %(default)s)")
    ap.add_argument("--key-file", required=True, help="file with the client key (read at run time, never printed)")
    ap.add_argument("--root", default=".", help="git repository to audit (default: current directory)")
    ap.add_argument("--duration", type=int, default=300, help="seconds to run (default %(default)s)")
    ap.add_argument("--sessions", type=int, default=5, help="simulated sessions, one request in flight each (1-%d, default %%(default)s)" % len(QUESTIONS))
    ap.add_argument("--pause", type=float, default=3.0, help="seconds between the requests of one session (min 1, default %(default)s)")
    ap.add_argument("--prefix", default="batch:", help="client id prefix; batch: is the lowest priority class (default %(default)s)")
    ap.add_argument("--deadline", type=int, default=600, help="X-Deadline-S of every request (default %(default)s)")
    ap.add_argument("--report", default="repo-audit-report.jsonl", help="where to write one line per answer (default %(default)s)")
    ap.add_argument("--model", help="model name (default: the first one /v1/models lists)")
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args(argv)
    if not 1 <= args.sessions <= len(QUESTIONS) or args.pause < 1 or args.duration < 1:
        ap.error("sessions must be 1-%d, pause at least 1 s, duration at least 1 s" % len(QUESTIONS))
    try:
        with open(args.key_file, encoding="utf-8") as f:
            key = f.readline().strip()
    except OSError as e:
        print(f"cannot read the key file: {e.strerror}", file=sys.stderr)
        return 2
    api = Api(args.url, key)
    status, body = api.call("GET", "/v1/models")
    models = [m.get("id") for m in body.get("data", [])] if status == 200 else []
    model = args.model or (models[0] if models else None)
    if not model:
        print(f"the dispatcher at {args.url} did not list a model (HTTP {status})", file=sys.stderr)
        return 2
    files = tracked_files(args.root)
    work = build_work(args.root, files, args.seed)
    if not work:
        print("no text files to audit in " + args.root, file=sys.stderr)
        return 2
    signal.signal(signal.SIGINT, lambda *_: STOP.set())
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    state = {"end": time.monotonic() + args.duration, "sent": 0, "ok": 0, "yes": 0}
    lock = threading.Lock()
    print(f"auditing {len(files)} files in {len(work)} chunks, {args.sessions} sessions (each asks its own question about every chunk), one request each every ~{args.pause:.0f} s, for {args.duration} s")
    t0 = time.monotonic()
    with open(args.report, "w", encoding="utf-8") as report:
        threads = []
        for i in range(args.sessions):
            key_, text_ = QUESTIONS[i]
            mine = list(work)
            random.Random(args.seed + i).shuffle(mine)
            th = threading.Thread(target=session, args=(key_, key_, text_, api, model, mine, lock, state, args, report), daemon=True)
            th.start()
            threads.append(th)
            STOP.wait(args.pause / args.sessions)      # stagger the sessions
        for th in threads:
            th.join()
    secs = time.monotonic() - t0
    print(f"done in {secs:.0f} s: {state['sent']} requests, {state['ok']} answered, {state['yes']} YES (hints to review by hand), {len(work) * args.sessions - state['sent']} chunk-questions not reached")
    print(f"report: {args.report} (file, line range, question, answer; no contents)")
    return 0 if state["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
