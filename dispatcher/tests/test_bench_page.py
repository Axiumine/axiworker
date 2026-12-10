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


def attach_report(model, quant, engine, mode, clients=(1, 2, 4), vram=None, settings="max-num-seqs 32 | enable-prefix-caching off"):
    """What slot_bench.py --attach writes: no slot count (slots null), the engine's own settings text."""
    run = {"slots": None, "settings": settings, "attached": True, "mode": mode, "prompt_cache": "engine default", "vram_mib_after_warmup": vram, "vram_mib_peak": vram}
    for c in clients:
        run["clients_%d" % c] = {"requests": 4 * c, "wall_s": 10.0, "req_per_s": round(0.5 * c, 2), "p50_s": 1.0, "p95_s": round(1.0 + 0.5 * c, 1), "avg_prompt_tokens": 2400,
                                 "avg_answer_tokens": 160, "answer_tok_per_s_total": 80 * c}
    return {"format": 1, "hardware": {"gpu": "Test GPU", "gpu_memory": "8192 MiB", "driver": "1.0", "engine_version": "9.9.9"}, "model": model, "quantization": quant,
            "engine": engine, "mode": mode, "date": "2026-01-02", "note": "attach fixture", "attached": True, "settings": settings, "prompt_cache": "engine default", "runs": [run]}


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

    def attach_fixture(self, d, vram=None, mixed=False):
        """An attach chapter (vLLM, Q4_K_M) for the same GPU; with mixed also the llama.cpp chapters of fixture()."""
        root = self.fixture(d) if mixed else os.path.join(d, "benchmarks")
        dd = os.path.join(root, "m1", "data", "gpu-a", "Q4_K_M")
        os.makedirs(dd, exist_ok=True)
        for kind, mode in (("yesno", "yesno"), ("summary", "summary")):
            with open(os.path.join(dd, "vllm-%s.json" % kind), "w") as f:
                json.dump(attach_report("Model One", "Q4_K_M", "vLLM", mode, vram=vram), f)
        if not mixed:
            with open(os.path.join(root, "README.md"), "w") as f:
                f.write("# Index\n<!-- bench-table:start -->\n<!-- bench-table:end -->\n")
        return root

    def test_an_attach_result_is_one_engine_default_column_with_its_settings_text(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.attach_fixture(d)
            r = self.run_tool(root)
            self.assertEqual(r.returncode, 0, r.stderr)
            page = open(os.path.join(root, "m1", "gpu-a.md")).read()
            self.assertIn("## Q4_K_M, vLLM", page)
            self.assertIn("| Clients | engine default |\n|---|---|\n| 1 | 0.50 |\n| 2 | 1.00 |\n| 4 | 2.00 |", page)   # one column, no slot counts
            self.assertNotIn("1 slot", page)
            self.assertIn("| Engine settings | max-num-seqs 32 / enable-prefix-caching off |", page)   # in the setup table (a pipe is escaped)
            self.assertIn("Engine settings as run: max-num-seqs 32 / enable-prefix-caching off.", page)   # under the tables
            self.assertIn("| Prompt cache | engine default |", page)
            self.assertIn("- **Yes/no checks:** 2.00 requests/s with 4 clients (0.50 with 1 client).", page)
            self.assertIn("The slowest 5% (p95) go from 1.5 s with 1 client to 3.0 s with 4 clients.", page)
            self.assertIn("no slot comparison", page)
            self.assertNotIn("more slots", page)
            self.assertIn("### GPU memory (VRAM)\n\nNot measured", page)
            self.assertNotIn("| Slots |", page)
            index = open(os.path.join(root, "README.md")).read()
            self.assertIn("| Model | Quantization | Engine | GPU (memory) | Test, most clients, requests/s | engine default | Page |", index)
            self.assertIn("| Model One | Q4_K_M | vLLM | Test GPU (8192 MiB) | yes/no checks, 4 clients | 2.00 | [page](m1/gpu-a.md#q4_k_m-vllm) |", index)
            self.assertIn("| GPU | Memory | Quantization | Engine | Test (requests/s, most clients) | engine default | Page |", open(os.path.join(root, "m1", "README.md")).read())
            self.assertEqual(self.run_tool(root, "--check").returncode, 0)

    def test_a_cpu_result_says_cpu_and_no_layers_on_the_gpu(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "benchmarks")
            data = os.path.join(root, "m1", "data", "cpu-a", "I2_S")
            os.makedirs(data)
            for mode in ("yesno", "summary"):
                rep = report("Model One", "I2_S", "bitnet.cpp", mode)
                rep["hardware"] = {"gpu": "Test CPU (CPU, 8 threads)", "gpu_memory": "16 GiB RAM", "driver": "-", "cpu_only": True, "engine_version": "build 1"}
                with open(os.path.join(data, "bitnet-cpp-%s.json" % mode), "w") as f:
                    json.dump(rep, f)
            with open(os.path.join(root, "README.md"), "w") as f:
                f.write("# Index\n<!-- bench-table:start -->\n<!-- bench-table:end -->\n")
            self.assertEqual(self.run_tool(root).returncode, 0)
            page = open(os.path.join(root, "m1", "cpu-a.md")).read()
            self.assertIn("| CPU | Test CPU (CPU, 8 threads), 16 GiB RAM |", page)
            self.assertIn("no layers on the GPU (`-ngl 0`, CPU only)", page)
            self.assertNotIn("all layers on the GPU", page)
            self.assertNotIn("driver", page)
            self.assertEqual(self.run_tool(root, "--check").returncode, 0)

    def test_an_attach_result_with_vram_shows_it(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.attach_fixture(d, vram=12345)
            self.run_tool(root)
            page = open(os.path.join(root, "m1", "gpu-a.md")).read()
            self.assertIn("| vLLM | 12,345 MiB |", page)
            self.assertNotIn("Not measured", page)

    def test_a_llama_cpp_chapter_and_an_attach_chapter_of_the_same_gpu(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.attach_fixture(d, mixed=True)
            self.assertEqual(self.run_tool(root).returncode, 0)
            page = open(os.path.join(root, "m1", "gpu-a.md")).read()
            for heading in ("## Q1_0, llama.cpp", "## Q2_0, other engine", "## Q4_K_M, vLLM"):
                self.assertIn(heading, page)
            self.assertIn("| Clients | 1 slot | 2 slots |", page)   # the llama.cpp chapters keep their slot columns
            self.assertIn("| Clients | engine default |", page)
            self.assertIn("| 2 | 4,000 MiB | +1,000 MiB |", page)
            self.assertIn("### GPU memory (VRAM)\n\nNot measured", page)
            index = open(os.path.join(root, "README.md")).read()
            self.assertIn("| 1 slot | 2 slots | engine default | Page |", index)   # engine default at the end
            self.assertIn("| Model One | Q1_0 | llama.cpp | Test GPU (8192 MiB) | yes/no checks, 2 clients | 1.00 | 1.10 | - | [page]", index)
            self.assertIn("| Model One | Q4_K_M | vLLM | Test GPU (8192 MiB) | yes/no checks, 4 clients | - | - | 2.00 | [page]", index)
            self.assertIn("| 1 slot | 2 slots | engine default | Page |", open(os.path.join(root, "m1", "README.md")).read())
            self.assertEqual(self.run_tool(root, "--check").returncode, 0)
            first = {f: open(os.path.join(root, f)).read() for f in ("README.md", "m1/README.md", "m1/gpu-a.md")}
            self.run_tool(root)
            self.assertEqual(first, {f: open(os.path.join(root, f)).read() for f in first})

    def test_the_repository_readme_lists_only_the_featured_models(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.attach_fixture(d, mixed=True)
            readme = os.path.join(d, "README.md")
            open(readme, "w").write("# Repo\n<!-- bench-table:start -->\n<!-- bench-table:end -->\n")
            self.assertEqual(self.run_tool(root, "--readme", readme).returncode, 0)
            self.assertIn("Model One", open(readme).read())
            open(os.path.join(root, "featured.txt"), "w").write("# comment\nsome-other-model\n")
            self.assertEqual(self.run_tool(root, "--readme", readme).returncode, 0)
            self.assertNotIn("Model One", open(readme).read())
            self.assertIn("Model One", open(os.path.join(root, "README.md")).read())   # the folder index lists every model
            open(os.path.join(root, "featured.txt"), "w").write("m1\n")
            self.assertEqual(self.run_tool(root, "--readme", readme).returncode, 0)
            self.assertIn("Model One", open(readme).read())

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
