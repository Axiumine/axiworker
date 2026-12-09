"""The pages of docs/benchmarks/ are generated from their data files by dispatcher/tools/bench_page.py: this test fails when one differs.

It also checks the generator on a small fixture with two quantizations and two engines (no GPU, no network), so a contributor's result with a
new quantization, engine or slot count is rendered in the right place.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
TOOL = os.path.join(REPO, "dispatcher", "tools", "bench_page.py")


def report(model, quant, engine, mode, slots=(1, 2), clients=(1, 2), scale=1.0):
    runs = []
    for s in slots:
        r = {"slots": s, "mode": mode, "context_per_slot": 8192, "vram_mib_after_warmup": 2000 + 1000 * s, "vram_mib_peak": 2001 + 1000 * s}
        for c in clients:
            r["clients_%d" % c] = {"requests": 4 * c, "wall_s": 10.0, "req_per_s": round(scale * (1.0 + 0.1 * (s - 1) * (c > 1)), 2), "p50_s": 1.0,
                                   "p95_s": 1.0 + 0.2 * s, "avg_prompt_tokens": 2400, "avg_answer_tokens": 160, "answer_tok_per_s_total": int(150 * scale)}
        runs.append(r)
    return {"format": 1, "hardware": {"gpu": "Test GPU", "gpu_memory": "8192 MiB", "driver": "1.0", "engine_version": "build 1"}, "model": model,
            "quantization": quant, "engine": engine, "mode": mode, "date": "2026-01-01", "note": "fixture", "runs": runs}


class BenchPagesTest(unittest.TestCase):
    def run_tool(self, root, *extra):
        return subprocess.run([sys.executable, "-I", TOOL, root] + list(extra), capture_output=True, text=True, timeout=60)

    def test_the_committed_pages_match_their_data(self):
        r = self.run_tool(os.path.join(REPO, "docs", "benchmarks"), "--readme", os.path.join(REPO, "README.md"), "--check")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)

    def fixture(self, d):
        root = os.path.join(d, "benchmarks")
        for quant, engine, slug in (("Q1_0", "llama.cpp", "llama-cpp"), ("Q2_0", "llama.cpp", "llama-cpp"), ("Q2_0", "other engine", "other")):
            dd = os.path.join(root, "m1", "data", "gpu-a", quant)
            os.makedirs(dd, exist_ok=True)
            for kind, mode in (("yesno", "yesno"), ("summary", "summary"), ("vram", "summary")):
                with open(os.path.join(dd, "%s-%s.json" % (slug, kind)), "w") as f:
                    json.dump(report("Model One", quant, engine, mode), f)
        with open(os.path.join(root, "README.md"), "w") as f:
            f.write("# Index\n<!-- bench-table:start -->\n<!-- bench-table:end -->\n")
        return root

    def test_chapters_per_quantization_and_engine_and_a_matrix_with_the_engine_column(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.fixture(d)
            r = self.run_tool(root)
            self.assertEqual(r.returncode, 0, r.stderr)
            page = open(os.path.join(root, "m1", "gpu-a.md")).read()
            for heading in ("## Q1_0, llama.cpp", "## Q2_0, llama.cpp", "## Q2_0, other engine"):
                self.assertIn(heading, page)
            self.assertIn("### GPU memory (VRAM)", page)
            self.assertIn("| 2 | 4,000 MiB | +1,000 MiB |", page)
            index = open(os.path.join(root, "README.md")).read()
            self.assertIn("| Model | Quantization | Engine | GPU (memory) |", index)
            self.assertIn("| Model One | Q2_0 | other engine | Test GPU (8192 MiB) |", index)
            self.assertIn("(m1/gpu-a.md#q2_0-other-engine)", index)

    def test_check_fails_when_a_page_is_out_of_date_and_a_run_fixes_it(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.fixture(d)
            self.assertEqual(self.run_tool(root, "--check").returncode, 1)   # nothing generated yet
            self.assertEqual(self.run_tool(root).returncode, 0)
            self.assertEqual(self.run_tool(root, "--check").returncode, 0)
            with open(os.path.join(root, "m1", "gpu-a.md"), "a") as f:
                f.write("hand edit\n")
            self.assertEqual(self.run_tool(root, "--check").returncode, 1)

    def test_the_output_is_deterministic(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.fixture(d)
            self.run_tool(root)
            first = open(os.path.join(root, "m1", "gpu-a.md")).read()
            self.run_tool(root)
            self.assertEqual(first, open(os.path.join(root, "m1", "gpu-a.md")).read())


if __name__ == "__main__":
    unittest.main()
