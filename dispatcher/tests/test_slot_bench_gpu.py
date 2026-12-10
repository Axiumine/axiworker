"""Test of dispatcher/tools/slot_bench.py on a REAL GPU, with a real engine and model. Skipped unless you point it at them:

    SLOT_BENCH_ENGINE=/path/to/llama-server SLOT_BENCH_MODEL=/path/to/model.gguf [SLOT_BENCH_RUN_AS=user] \\
        python3 -I -m unittest dispatcher/tests/test_slot_bench_gpu.py

It starts its own server on a spare port (the dispatcher's and the model's own are not touched), sends a few requests and checks what only a real
engine can show: the answers come back, the tokens are counted, the engine really sits on the GPU (its memory is found and grows with the slots)
and the report is complete. It takes about two minutes. The numbers themselves are not asserted (they depend on the GPU); the test of the
logic, with a fake engine and exact numbers, is test_slot_bench.py and runs everywhere.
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
ENGINE = os.environ.get("SLOT_BENCH_ENGINE", "")
MODEL = os.environ.get("SLOT_BENCH_MODEL", "")
RUN_AS = os.environ.get("SLOT_BENCH_RUN_AS", "")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(ENGINE and MODEL, "set SLOT_BENCH_ENGINE and SLOT_BENCH_MODEL to run the test on a real GPU")
class SlotBenchOnGpu(unittest.TestCase):
    def run_bench(self, mode, slots):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "report.json")
            cmd = [sys.executable, "-I", SCRIPT, "--engine", ENGINE, "--model", MODEL, "--root", os.path.join(HERE, "..", ".."), "--mode", mode,
                   "--slots", slots, "--clients", "1,2", "--per", "2", "--port", str(free_port()), "--out", out]
            if RUN_AS:
                cmd += ["--run-as", RUN_AS]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            with open(out) as f:
                return json.load(f)

    def test_summary_mode_on_one_and_two_slots(self):
        report = self.run_bench("summary", "1,2")
        self.assertNotIn("unknown", report["hardware"]["gpu"])
        self.assertTrue(report["hardware"]["gpu_memory"].endswith("MiB"))
        self.assertEqual([r["slots"] for r in report["runs"]], [1, 2])
        for run in report["runs"]:
            self.assertEqual(run["clients_1"]["requests"], 2)
            self.assertEqual(run["clients_2"]["requests"], 4)
            for c in ("clients_1", "clients_2"):
                self.assertGreater(run[c]["avg_prompt_tokens"], 1000)    # the chunk really reached the model
                self.assertGreater(run[c]["avg_answer_tokens"], 20)      # a summary, not an empty answer
                self.assertGreater(run[c]["req_per_s"], 0.05)
                self.assertLess(run[c]["p95_s"], 120)
            self.assertGreater(run["vram_mib_after_warmup"], 500)        # the engine is on the GPU (a CPU run reports no GPU memory)
        one, two = report["runs"]
        self.assertGreater(two["vram_mib_after_warmup"], one["vram_mib_after_warmup"])   # the second slot costs memory

    def test_yes_no_mode_answers_with_a_few_tokens(self):
        report = self.run_bench("yesno", "1")
        run = report["runs"][0]
        self.assertLessEqual(run["clients_2"]["avg_answer_tokens"], 4)
        self.assertGreater(run["clients_2"]["avg_prompt_tokens"], 1000)
        self.assertGreater(run["vram_mib_after_warmup"], 500)


if __name__ == "__main__":
    unittest.main()
