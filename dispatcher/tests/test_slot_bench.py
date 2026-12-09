"""Deterministic test of dispatcher/tools/slot_bench.py: no GPU, no model, no network beyond 127.0.0.1.

A fake llama-server (a small Python program written to a temp folder) stands in for the engine. It answers /health and
/v1/chat/completions, honours -np (at most that many requests at once), takes a fixed time per request and returns fixed token counts, so
the script runs end to end and every number it counts (requests, tokens, slots) is exact. The prompts are drawn from a seeded generator, so two
runs send the very same prompts.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "tools", "slot_bench.py")

FAKE_ENGINE = r'''#!/usr/bin/env python3
import json, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
args = sys.argv[1:]
if "--version" in args:
    print("version: 0 (fake)")
    sys.exit(0)
port = int(args[args.index("--port") + 1])
open(args[args.index("-m") + 1] + ".pid", "w").write(str(__import__("os").getpid()))
slots = int(args[args.index("-np") + 1])
log = open(args[args.index("-m") + 1] + ".prompts", "a")
sem = threading.Semaphore(slots)
peak = [0, 0]
lock = threading.Lock()

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prompt = body["messages"][0]["content"]
        with sem:
            with lock:
                peak[0] += 1; peak[1] = max(peak[1], peak[0])
            time.sleep(0.02)
            with lock:
                peak[0] -= 1
                log.write(json.dumps({"p": prompt, "max": body["max_tokens"], "peak": peak[1], "cache": body.get("cache_prompt")}) + "\n"); log.flush()
        out = min(body["max_tokens"], 50)
        data = json.dumps({"usage": {"prompt_tokens": len(prompt) // 4, "completion_tokens": out}}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(data)

ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SlotBenchTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        d = self.dir.name
        self.engine = os.path.join(d, "llama-server")
        with open(self.engine, "w") as f:
            f.write(FAKE_ENGINE)
        os.chmod(self.engine, 0o755)
        self.bin = os.path.join(d, "bin")
        os.makedirs(self.bin)
        self.model = os.path.join(d, "model.gguf")
        with open(os.path.join(self.bin, "nvidia-smi"), "w") as f:   # a fake: reports the fake engine's pid with 1000 MiB per slot given in the file
            f.write("#!/bin/sh\ncase \"$*\" in *compute-apps*) echo \"$(cat %s.pid), 1234\";; *) echo 'Fake GPU, 8192 MiB, 1.0';; esac\n" % self.model)
        os.chmod(os.path.join(self.bin, "nvidia-smi"), 0o755)
        open(self.model, "w").close()
        self.root = os.path.join(d, "text")
        os.makedirs(self.root)
        for i in range(6):   # about 60 KB of text, always the same
            with open(os.path.join(self.root, "f%d.md" % i), "w") as f:
                f.write("".join("line %d of file %d: the quick brown fox jumps over the lazy dog\n" % (n, i) for n in range(220)))

    def bench(self, *extra):
        out = os.path.join(self.dir.name, "out-%d.json" % len(os.listdir(self.dir.name)))
        for f in (self.model + ".prompts",):
            if os.path.exists(f):
                os.remove(f)
        cmd = [sys.executable, "-I", SCRIPT, "--engine", self.engine, "--model", self.model, "--root", self.root, "--port", str(free_port()),
               "--clients", "3,1", "--per", "4", "--out", out] + list(extra)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=dict(os.environ, PATH=self.bin + os.pathsep + os.environ.get("PATH", "")))
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        with open(out) as f:
            report = json.load(f)
        with open(self.model + ".prompts") as f:
            prompts = [json.loads(line) for line in f]
        return report, prompts, r.stdout

    def test_report_has_the_documented_shape_and_exact_counts(self):
        report, prompts, stdout = self.bench("--slots", "1,2", "--mode", "yesno")
        self.assertEqual(report["format"], 1)
        self.assertEqual(report["mode"], "yesno")
        self.assertEqual(set(report["hardware"]), {"gpu", "gpu_memory", "driver", "engine_version"} & set(report["hardware"]) | {"gpu", "engine_version"})
        self.assertIn("fake", report["hardware"]["engine_version"])
        self.assertEqual([r["slots"] for r in report["runs"]], [1, 2])
        for run in report["runs"]:
            self.assertEqual(run["clients_3"]["requests"], 12)   # 3 clients x 4
            self.assertEqual(run["clients_1"]["requests"], 4)
            self.assertEqual(run["clients_3"]["avg_answer_tokens"], 4)   # yes/no: max_tokens 4
            self.assertGreater(run["clients_3"]["req_per_s"], 0)
        self.assertEqual(len(stdout.strip().splitlines()), 3)   # one JSON line per slot count and the "wrote" line

    def test_the_report_has_the_vram_of_the_engine(self):
        report, _, _ = self.bench("--slots", "1,2")
        for run in report["runs"]:
            self.assertEqual(run["vram_mib_after_warmup"], 1234)
            self.assertEqual(run["vram_mib_peak"], 1234)
            self.assertEqual(run["context_per_slot"], 8192)
        self.assertEqual(report["hardware"]["gpu"], "Fake GPU")
        self.assertIn("fake", report["hardware"]["engine_version"])

    def test_the_report_holds_nothing_about_the_machine(self):
        report, _, _ = self.bench("--slots", "1")
        text = json.dumps(report)
        for secret in (self.dir.name, self.engine, self.model, os.path.expanduser("~"), socket.gethostname()):
            self.assertNotIn(secret, text)

    def test_summary_mode_asks_for_long_answers(self):
        report, prompts, _ = self.bench("--slots", "1", "--mode", "summary")
        self.assertTrue(all(p["max"] == 300 for p in prompts if "Warm up" not in p["p"]))
        self.assertTrue(all("Summarize the text above" in p["p"] for p in prompts if "Warm up" not in p["p"]))
        self.assertEqual(report["runs"][0]["clients_3"]["avg_answer_tokens"], 50)   # the fake engine stops at 50

    def test_the_prompts_are_the_same_in_every_run(self):
        _, first, _ = self.bench("--slots", "1")
        _, second, _ = self.bench("--slots", "1")
        key = lambda ps: sorted(p["p"] for p in ps)
        self.assertEqual(key(first), key(second))
        self.assertEqual(len(first), 1 + 12 + 4)   # warm-up, then 3x4 and 1x4

    def test_distinct_mode_never_repeats_a_prompt_and_turns_the_engine_cache_off(self):
        _, prompts, _ = self.bench("--slots", "1,2", "--mode", "summary")
        real = [p for p in prompts if "Warm up" not in p["p"]]
        self.assertEqual(len(real), 2 * (12 + 4))
        # the same chunk may not be sent twice in one slot count: the prompt cache of a later run could not be told apart from a faster engine
        for start in (0, 16):
            chunks = [p["p"].split("\n\n")[0] for p in real[start:start + 16]]
            self.assertEqual(len(set(chunks)), len(chunks))
        self.assertTrue(all(p["cache"] is False for p in real))

    def test_shared_prefix_mode_keeps_the_engine_cache_on(self):
        _, prompts, _ = self.bench("--slots", "1", "--shared-prefix")
        self.assertTrue(all(p["cache"] is True for p in prompts if "Warm up" not in p["p"]))

    def test_slots_limit_the_requests_in_the_engine_at_once(self):
        _, prompts, _ = self.bench("--slots", "1")
        self.assertEqual(max(p["peak"] for p in prompts), 1)
        _, prompts, _ = self.bench("--slots", "2")
        self.assertLessEqual(max(p["peak"] for p in prompts), 2)

    def test_a_shared_prefix_keeps_one_chunk_per_client(self):
        _, prompts, _ = self.bench("--slots", "1", "--shared-prefix")
        chunks = {p["p"].split("\n\n")[0] for p in prompts if "Warm up" not in p["p"]}
        self.assertEqual(len(chunks), 3 + 1)   # one chunk per client: 3 clients in the first case, 1 in the second, each its own seed


if __name__ == "__main__":
    unittest.main()
