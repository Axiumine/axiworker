"""Test of dispatcher/tools/slot_bench.py --attach against a REAL engine (vLLM, SGLang, TensorRT-LLM, any OpenAI-compatible server) that YOU started.
Skipped unless you point it at the server:

    SLOT_BENCH_ATTACH_URL=http://127.0.0.1:8000 SLOT_BENCH_ATTACH_MODEL=<model name the server expects> [SLOT_BENCH_ATTACH_KEY_FILE=key.txt] \\
        python3 -I dispatcher/tests/test_slot_bench_attach_live.py

It sends a few real requests and checks what only a real engine can show: answers come back, the tokens are counted, the report is complete and
holds no address, key or path. The numbers themselves are not asserted (they depend on the GPU and the engine); the test of the logic, with a
fake server and exact numbers, is test_slot_bench.py and runs everywhere. The engine is not started or stopped by this test.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "tools", "slot_bench.py")
URL = os.environ.get("SLOT_BENCH_ATTACH_URL", "")
MODEL = os.environ.get("SLOT_BENCH_ATTACH_MODEL", "")
KEY_FILE = os.environ.get("SLOT_BENCH_ATTACH_KEY_FILE", "")


@unittest.skipUnless(URL and MODEL, "set SLOT_BENCH_ATTACH_URL and SLOT_BENCH_ATTACH_MODEL to run the test against a real engine")
class SlotBenchAttachLive(unittest.TestCase):
    def run_bench(self, mode):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "report.json")
            cmd = [sys.executable, "-I", SCRIPT, "--attach", URL, "--request-model", MODEL, "--engine-name", "live-engine", "--engine-version", "live",
                   "--settings", "as started by the tester", "--model-name", "live-model", "--quantization", "unknown", "--root", os.path.join(HERE, "..", ".."),
                   "--mode", mode, "--clients", "1,2", "--per", "2", "--out", out]
            if KEY_FILE:
                cmd += ["--api-key-file", KEY_FILE]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            with open(out) as f:
                return json.load(f), r

    def check_complete(self, report, r):
        self.assertTrue(report["attached"])
        self.assertEqual((report["engine"], report["model"], report["quantization"]), ("live-engine", "live-model", "unknown"))
        self.assertEqual(len(report["runs"]), 1)
        run = report["runs"][0]
        self.assertIsNone(run["slots"])
        self.assertEqual(run["settings"], "as started by the tester")
        self.assertEqual(run["clients_1"]["requests"], 2)
        self.assertEqual(run["clients_2"]["requests"], 4)
        for c in ("clients_1", "clients_2"):
            self.assertGreater(run[c]["avg_prompt_tokens"], 1000)   # the chunk really reached the model
            self.assertGreater(run[c]["req_per_s"], 0)
        text = json.dumps(report)
        for secret in (URL, os.path.expanduser("~"), os.getcwd()):
            self.assertNotIn(secret, text)
        if KEY_FILE:
            with open(KEY_FILE) as f:
                key = f.read().strip()
            self.assertNotIn(key, text + r.stdout + r.stderr)
        return run

    def test_summary_mode_returns_answers_and_counts_tokens(self):
        report, r = self.run_bench("summary")
        run = self.check_complete(report, r)
        self.assertGreater(run["clients_2"]["avg_answer_tokens"], 20)   # a summary, not an empty answer

    def test_yes_no_mode_answers_with_a_few_tokens(self):
        report, r = self.run_bench("yesno")
        run = self.check_complete(report, r)
        self.assertGreaterEqual(run["clients_2"]["avg_answer_tokens"], 1)
        self.assertLessEqual(run["clients_2"]["avg_answer_tokens"], 4)


if __name__ == "__main__":
    unittest.main()
