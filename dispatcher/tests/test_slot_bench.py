"""Deterministic test of dispatcher/tools/slot_bench.py: no GPU, no model, no network beyond 127.0.0.1.

A fake llama-server (a small Python program written to a temp folder) stands in for the engine. It answers /health and
/v1/chat/completions, honours -np (at most that many requests at once), takes a fixed time per request and returns fixed token counts, so
the script runs end to end and every number it counts (requests, tokens, slots) is exact. The prompts are drawn from a seeded generator, so two
runs send the very same prompts.
"""
import contextlib
import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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

    def test_the_report_has_the_ram_of_the_engine(self):
        report, _, _ = self.bench("--slots", "1,2")
        for run in report["runs"]:
            self.assertGreater(run["ram_mib_after_warmup"], 0)   # the fake engine is a Python process: a few MiB, never zero
            self.assertLess(run["ram_mib_after_warmup"], 2048)
            self.assertLessEqual(run["ram_anon_mib_after_warmup"], run["ram_mib_after_warmup"])
            self.assertGreaterEqual(run["ram_mib_peak"], run["ram_mib_after_warmup"])
            self.assertGreaterEqual(run["ram_anon_mib_peak"], run["ram_anon_mib_after_warmup"])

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

    def test_cpu_mode_names_the_cpu_and_starts_the_engine_without_gpu_layers(self):
        report, _, _ = self.bench("--cpu", "8", "--slots", "1")
        hw = report["hardware"]
        self.assertIn("(CPU, 8 threads)", hw["gpu"])
        self.assertNotIn("Fake GPU", hw["gpu"])
        self.assertTrue(hw["cpu_only"])
        self.assertEqual(report["runs"][0]["slots"], 1)

    def test_slots_limit_the_requests_in_the_engine_at_once(self):
        _, prompts, _ = self.bench("--slots", "1")
        self.assertEqual(max(p["peak"] for p in prompts), 1)
        _, prompts, _ = self.bench("--slots", "2")
        self.assertLessEqual(max(p["peak"] for p in prompts), 2)

    def test_a_shared_prefix_keeps_one_chunk_per_client(self):
        _, prompts, _ = self.bench("--slots", "1", "--shared-prefix")
        chunks = {p["p"].split("\n\n")[0] for p in prompts if "Warm up" not in p["p"]}
        self.assertEqual(len(chunks), 3 + 1)   # one chunk per client: 3 clients in the first case, 1 in the second, each its own seed


class FakeOpenAIServer:
    """A fake OpenAI-compatible server (what vLLM or SGLang look like from outside) on a free port of 127.0.0.1. It records every request and
    answers with fixed usage numbers; with `key` set it wants that Bearer key and answers 401 otherwise."""

    def __init__(self, key=""):
        self.requests, self.key, lock = [], key, threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with lock:
                    outer.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                if outer.key and self.headers.get("Authorization") != "Bearer " + outer.key:
                    self.send_response(401)
                    self.end_headers()
                    return
                prompt = body["messages"][0]["content"]
                data = json.dumps({"usage": {"prompt_tokens": len(prompt) // 4, "completion_tokens": min(body["max_tokens"], 50)}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class SlotBenchAttachTest(unittest.TestCase):
    """Attach mode: another engine (vLLM, SGLang ...) that the user started; the script only sends load. No GPU, no real engine."""
    KEY = "sk-test-secret-key-12345"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        d = self.dir.name
        self.bin = os.path.join(d, "bin")
        os.makedirs(self.bin)
        with open(os.path.join(self.bin, "nvidia-smi"), "w") as f:   # a fake: no real GPU is asked. compute-apps lists this test process
            f.write("#!/bin/sh\ncase \"$*\" in *compute-apps*) echo \"%d, 777\";; *) echo 'Fake GPU, 8192 MiB, 1.0';; esac\n" % os.getpid())
        os.chmod(os.path.join(self.bin, "nvidia-smi"), 0o755)
        self.root = os.path.join(d, "text")
        os.makedirs(self.root)
        for i in range(6):
            with open(os.path.join(self.root, "f%d.md" % i), "w") as f:
                f.write("".join("line %d of file %d: the quick brown fox jumps over the lazy dog\n" % (n, i) for n in range(220)))
        self.keyfile = os.path.join(d, "api-key.txt")
        with open(self.keyfile, "w") as f:
            f.write(self.KEY + "\n")
        self.server = FakeOpenAIServer()
        self.addCleanup(self.server.close)

    def keyed_server(self):
        """From now on the fake server wants the Bearer key."""
        self.server.key = self.KEY

    def args(self, *extra, url=None):
        out = os.path.join(self.dir.name, "out-%d.json" % len(os.listdir(self.dir.name)))
        return out, ["--attach", url or self.server.url, "--request-model", "served-model", "--engine-name", "FakeEngine", "--quantization", "Q4_K_M",
                     "--root", self.root, "--clients", "3,1", "--per", "4", "--out", out] + list(extra)

    def bench(self, *extra, expect=0):
        out, args = self.args(*extra)
        r = subprocess.run([sys.executable, "-I", SCRIPT] + args, capture_output=True, text=True, timeout=120,
                           env=dict(os.environ, PATH=self.bin + os.pathsep + os.environ.get("PATH", "")))
        if expect == 0:
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            with open(out) as f:
                return json.load(f), r
        self.assertNotEqual(r.returncode, 0)
        return None, r

    def real(self):
        return [q for q in self.server.requests if "Warm up" not in q["body"]["messages"][0]["content"]]

    def test_the_report_of_an_attach_run(self):
        report, r = self.bench("--engine-version", "9.9.9 (fake)", "--settings", "max-num-seqs 32", "--model-name", "ModelX", "--mode", "yesno")
        self.assertEqual((report["engine"], report["quantization"], report["model"], report["mode"]), ("FakeEngine", "Q4_K_M", "ModelX", "yesno"))
        self.assertIs(report["attached"], True)
        self.assertEqual(report["settings"], "max-num-seqs 32")
        self.assertEqual(report["hardware"]["engine_version"], "9.9.9 (fake)")
        self.assertEqual(report["hardware"]["gpu"], "Fake GPU")
        self.assertEqual(report["prompt_cache"], "engine default")
        self.assertEqual(len(report["runs"]), 1)   # no slot sweep: one run, the clients are the sweep
        run = report["runs"][0]
        self.assertIsNone(run["slots"])
        self.assertEqual((run["settings"], run["attached"]), ("max-num-seqs 32", True))
        self.assertEqual(run["clients_3"]["requests"], 12)
        self.assertEqual(run["clients_1"]["requests"], 4)
        self.assertEqual(run["clients_3"]["avg_answer_tokens"], 4)   # yes/no: max_tokens 4
        self.assertGreater(run["clients_3"]["avg_prompt_tokens"], 1000)
        self.assertGreater(run["clients_3"]["req_per_s"], 0)
        self.assertIsNone(run["vram_mib_after_warmup"])   # no --vram-pid: not measured
        self.assertIsNone(run["vram_mib_peak"])

    def test_summary_mode_still_asks_for_long_answers(self):
        report, _ = self.bench("--mode", "summary")
        self.assertTrue(all(q["body"]["max_tokens"] == 300 and "Summarize the text above" in q["body"]["messages"][0]["content"] for q in self.real()))
        self.assertEqual(report["runs"][0]["clients_3"]["avg_answer_tokens"], 50)

    def test_the_vram_of_the_given_process_is_read(self):
        report, _ = self.bench("--vram-pid", str(os.getpid()))
        self.assertEqual(report["runs"][0]["vram_mib_after_warmup"], 777)
        self.assertEqual(report["runs"][0]["vram_mib_peak"], 777)

    def test_the_ram_of_the_given_process_and_its_children_is_read(self):
        report, _ = self.bench("--engine-pid", str(os.getpid()))   # this test process: the fake nvidia-smi lists it too
        run = report["runs"][0]
        self.assertEqual(run["vram_mib_after_warmup"], 777)
        self.assertGreater(run["ram_mib_after_warmup"], 5)   # a running Python is more than 5 MiB resident
        self.assertLessEqual(run["ram_anon_mib_after_warmup"], run["ram_mib_after_warmup"])
        self.assertGreaterEqual(run["ram_mib_peak"], run["ram_mib_after_warmup"])

    def test_without_a_pid_there_is_no_ram_and_no_vram(self):
        report, _ = self.bench()
        run = report["runs"][0]
        for key in ("ram_mib_after_warmup", "ram_anon_mib_after_warmup", "ram_mib_peak", "ram_anon_mib_peak"):
            self.assertIsNone(run[key])

    def test_a_process_that_is_gone_has_no_ram(self):
        spec = importlib.util.spec_from_file_location("slot_bench", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertEqual(mod.ram_of_pid(p.pid), (None, None))
        resident, anon = mod.ram_of_pid(os.getpid())
        self.assertTrue(resident > 0 and 0 <= anon <= resident)

    def test_the_report_and_the_output_hold_no_address_key_or_path(self):
        self.keyed_server()
        report, r = self.bench("--api-key-file", self.keyfile, "--settings", "max-num-seqs 32")
        text = json.dumps(report)
        for secret in (self.server.url, "127.0.0.1", str(self.server.httpd.server_address[1]), self.KEY, self.dir.name, self.keyfile, self.root,
                       os.path.expanduser("~"), socket.gethostname()):
            self.assertNotIn(secret, text)
            printed = "".join(ln for ln in (r.stdout + r.stderr).splitlines(True) if not ln.startswith("wrote "))   # that line names the --out file the user chose
            self.assertNotIn(secret, printed)

    def test_the_key_is_sent_as_a_bearer_header_and_never_printed(self):
        self.keyed_server()
        _, r = self.bench("--api-key-file", self.keyfile)
        self.assertTrue(self.server.requests)
        self.assertTrue(all(q["auth"] == "Bearer " + self.KEY for q in self.server.requests))   # the warm-up too
        self.assertNotIn(self.KEY, r.stdout + r.stderr)
        self.server.requests.clear()
        self.server.key = ""
        self.bench()   # without a key file no Authorization header is sent
        self.assertTrue(all(q["auth"] is None for q in self.server.requests))

    def test_a_refused_key_stops_the_run_without_printing_it(self):
        self.keyed_server()
        with open(self.keyfile, "w") as f:
            f.write("wrong-key-value")
        _, r = self.bench("--api-key-file", self.keyfile, expect=1)
        self.assertNotIn("wrong-key-value", r.stdout + r.stderr)
        self.assertNotIn(self.KEY, r.stdout + r.stderr)

    def test_requests_use_the_openai_fields_only_and_the_given_model_name(self):
        self.bench()
        self.assertTrue(self.server.requests)
        for q in self.server.requests:
            self.assertEqual(q["path"], "/v1/chat/completions")
            self.assertEqual(q["body"]["model"], "served-model")
            self.assertEqual(set(q["body"]), {"model", "messages", "max_tokens", "temperature"})   # no llama.cpp cache_prompt
            self.assertEqual(len(q["body"]["messages"]), 1)

    def test_a_url_ending_in_v1_works_too(self):
        out, args = self.args(url=self.server.url + "/v1/")
        r = subprocess.run([sys.executable, "-I", SCRIPT] + args, capture_output=True, text=True, timeout=120, env=dict(os.environ, PATH=self.bin + os.pathsep + os.environ["PATH"]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual({q["path"] for q in self.server.requests}, {"/v1/chat/completions"})

    def test_the_prompts_are_unique_and_the_same_in_every_run(self):
        self.bench()
        first = sorted(q["body"]["messages"][0]["content"] for q in self.server.requests)
        self.server.requests.clear()
        self.bench()
        second = sorted(q["body"]["messages"][0]["content"] for q in self.server.requests)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 1 + 12 + 4)   # warm-up, then 3x4 and 1x4
        chunks = [q["body"]["messages"][0]["content"].split("\n\n")[0] for q in self.real()]
        self.assertEqual(len(set(chunks)), len(chunks))   # no chunk twice

    def test_the_prompts_come_from_root_only(self):
        self.bench()
        for q in self.server.requests:
            content = q["body"]["messages"][0]["content"]
            self.assertIn("the quick brown fox", content)

    def test_missing_or_conflicting_options_are_refused_before_any_request(self):
        for drop in ("--request-model", "--engine-name", "--quantization"):
            out, args = self.args()
            i = args.index(drop)
            del args[i:i + 2]
            r = subprocess.run([sys.executable, "-I", SCRIPT] + args, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(drop, r.stderr + r.stdout)
        for extra in (["--slots", "1,2"], ["--engine", "/bin/true"], ["--run-as", "someone"]):
            out, args = self.args(*extra)
            r = subprocess.run([sys.executable, "-I", SCRIPT] + args, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(r.returncode, 0, extra)
        self.assertEqual(self.server.requests, [])
        # without --attach the engine and the model are still required, and the attach options need --attach
        r = subprocess.run([sys.executable, "-I", SCRIPT, "--root", self.root], capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--engine", r.stderr)
        r = subprocess.run([sys.executable, "-I", SCRIPT, "--engine", "/bin/true", "--model", "/dev/null", "--root", self.root, "--request-model", "x"],
                           capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--attach", r.stderr)

    def test_a_label_holding_the_address_or_a_path_like_model_is_refused(self):
        _, r = self.bench("--settings", "run against " + self.server.url, expect=1)
        self.assertEqual(self.server.requests, [])
        out, args = self.args()
        args[args.index("--request-model") + 1] = "/models/secret-path/model"
        r = subprocess.run([sys.executable, "-I", SCRIPT] + args, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--model-name", r.stderr + r.stdout)
        self.assertEqual(self.server.requests, [])

    def test_attach_mode_never_starts_a_process(self):
        self.keyed_server()
        spec = importlib.util.spec_from_file_location("slot_bench_under_test", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        called = []

        def popen(*a, **k):
            called.append(("Popen", a))
            raise AssertionError("attach mode started a process")

        def run(cmd, *a, **k):   # the only allowed command: the GPU name query (answered by a fake, no real GPU is asked)
            called.append(("run", cmd[0]))
            return subprocess.CompletedProcess(cmd, 0, stdout="Fake GPU, 8192 MiB, 1.0\n" if cmd[0] == "nvidia-smi" else "", stderr="")
        out, args = self.args("--api-key-file", self.keyfile)
        buf = io.StringIO()
        old = sys.argv
        sys.argv = ["slot_bench.py"] + args
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf), mock.patch.object(subprocess, "Popen", popen), \
                    mock.patch.object(subprocess, "run", run):
                mod.main()
        finally:
            sys.argv = old
        self.assertEqual([c for c in called if c[0] == "Popen"], [])
        self.assertEqual({c[1] for c in called}, {"nvidia-smi"})
        self.assertNotIn(self.KEY, buf.getvalue())
        with open(out) as f:
            self.assertIsNone(json.load(f)["runs"][0]["slots"])


if __name__ == "__main__":
    unittest.main()
