"""The pages of docs/benchmarks/ are generated from their data files by dispatcher/tools/bench_page.py: this test fails when one differs.

It also checks the generator on a small fixture with two quantizations and two engines (no GPU, no network), so a contributor's result with a
new quantization, engine or slot count is rendered in the right place. A quality report of dispatcher/tools/quality_bench.py (made here with
that script's own scoring functions, so the page and the script agree on the fields) becomes a quality section beside the speed tables.
"""
import importlib.util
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


def quality_report(model, quant, engine, date="2026-01-03"):
    """What quality_bench.py writes, from hand-made answers scored by its own functions."""
    spec = importlib.util.spec_from_file_location("quality_bench", os.path.join(REPO, "dispatcher", "tools", "quality_bench.py"))
    qb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qb)
    items = [{"id": "A", "kind": "code", "text": "x" * 100, "questions": [{"q": "One?", "answer": "yes"}, {"q": "Two?", "answer": "no"}]},
             {"id": "B", "kind": "log", "text": "y" * 7000, "questions": [{"q": "Three?", "answer": "yes"}, {"q": "Four?", "answer": "yes"}, {"q": "Five?", "answer": "no"}]}]
    c = qb.score_checklist(items, {"A.1": "yes", "A.2": "yes", "B.1": "unsure", "B.2": "no", "B.3": "no"}, {"A.1": "yes", "A.2": "no", "B.1": "unsure", "B.2": "no", "B.3": "no"}, {"B.2"})
    sets = [{"id": "kinds", "labels": ["a", "b"], "items": [{"id": "k1", "label": "a"}, {"id": "k2", "label": "a"}, {"id": "k3", "label": "b"}, {"id": "k4", "label": "b"}]}]
    k = qb.score_classify(sets, {"k1": "a", "k2": "a", "k3": "b", "k4": "unsure"})
    src = "The test test_alpha failed with error E42 in file run.py after 120 seconds."
    sm = qb.score_summaries([{"id": "s1", "text": src, "instruction": "Why?", "max_words": 20, "facts": [["test_alpha"], ["E42"], ["run.py"], ["120"]]}],
                            {"s1": "test_alpha failed (E42) in runner.py after 120 s"})
    n = qb.score_notfound([{"id": "n1", "present": False}, {"id": "n2", "present": False}, {"id": "n3", "present": True, "answer": ["60"]}], {"n1": "NOT FOUND", "n2": "30", "n3": "60"})
    return {"format": 1, "kind": "quality", "dataset": "v1", "dataset_sha256": "0" * 64, "date": date,
            "hardware": {"gpu": "Test GPU", "gpu_memory": "8192 MiB", "driver": "1.0", "engine_version": "build 1"}, "model": model, "quantization": quant, "engine": engine,
            "context": 4096, "checklist": c, "classify": k, "summarize": sm, "notfound": n,
            "run": {"requests": 18, "seconds": 3, "failed_requests": {}, "largest_prompt_tokens": 900, "answer_format": "json_schema"}}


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

    def test_the_vram_table_comes_from_the_speed_runs_when_there_is_no_vram_report(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.fixture(d)
            for quant in ("Q1_0", "Q2_0"):
                for slug in ("llama-cpp", "other"):
                    path = os.path.join(root, "m1", "data", "gpu-a", quant, "%s-vram.json" % slug)
                    if os.path.exists(path):
                        os.remove(path)
            r = self.run_tool(root)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(os.path.join(root, "m1", "gpu-a.md")) as f:
                page = f.read()
            self.assertEqual(page.count("### GPU memory (VRAM)"), 3)
            self.assertIn("| Slots | VRAM of the engine | Per extra slot |\n|---|---|---|\n| 1 | 3,000 MiB |  |\n| 2 | 4,000 MiB | +1,000 MiB |", page)
            self.assertNotIn("-vram.json", page)   # no vram report: no link to one
            self.assertEqual(self.run_tool(root, "--check").returncode, 0)

    def with_ram(self, root, cpu=False):
        """Rewrite the llama.cpp reports of the fixture with the RAM fields slot_bench writes."""
        for quant in ("Q1_0", "Q2_0"):
            for kind in ("yesno", "summary", "vram"):
                path = os.path.join(root, "m1", "data", "gpu-a", quant, "llama-cpp-%s.json" % kind)
                if not os.path.exists(path):
                    continue
                with open(path) as f:
                    rep = json.load(f)
                if cpu:
                    rep["hardware"] = {"gpu": "Test CPU (CPU, 8 threads)", "gpu_memory": "16 GiB RAM", "driver": "-", "cpu_only": True, "engine_version": "build 1"}
                for r in rep["runs"]:
                    if cpu:
                        r["vram_mib_after_warmup"] = r["vram_mib_peak"] = None
                    r["ram_mib_after_warmup"], r["ram_anon_mib_after_warmup"] = 1000 + 300 * r["slots"], 400 + 100 * r["slots"]
                    r["ram_mib_peak"], r["ram_anon_mib_peak"] = r["ram_mib_after_warmup"] + 5, r["ram_anon_mib_after_warmup"] + 5
                with open(path, "w") as f:
                    json.dump(rep, f)

    def test_the_memory_table_has_the_ram_of_the_engine_next_to_the_vram(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.fixture(d)
            self.with_ram(root)
            self.assertEqual(self.run_tool(root).returncode, 0)
            with open(os.path.join(root, "m1", "gpu-a.md")) as f:
                chapter = f.read().split("## Q1_0, llama.cpp")[1].split("\n## ")[0]
            self.assertIn("### GPU memory (VRAM) and system memory (RAM)", chapter)
            self.assertIn("| Slots | VRAM of the engine | Per extra slot | RAM of the engine | Per extra slot | RAM, not file cache |", chapter)
            self.assertIn("| 1 | 3,000 MiB |  | 1,300 MiB |  | 500 MiB |", chapter)
            self.assertIn("| 2 | 4,000 MiB | +1,000 MiB | 1,600 MiB | +300 MiB | 600 MiB |", chapter)
            self.assertIn("RAM is the system memory the engine itself uses", chapter)
            self.assertEqual(self.run_tool(root, "--check").returncode, 0)

    def test_a_cpu_result_has_a_ram_section_and_no_vram(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.fixture(d)
            self.with_ram(root, cpu=True)
            self.assertEqual(self.run_tool(root).returncode, 0)
            with open(os.path.join(root, "m1", "gpu-a.md")) as f:
                chapter = f.read().split("## Q1_0, llama.cpp")[1].split("\n## ")[0]
            self.assertIn("### System memory (RAM)", chapter)
            self.assertNotIn("VRAM", chapter.split("### System memory (RAM)")[1].split("### ")[0].split("RAM is the system memory")[0])
            self.assertIn("| Slots | RAM of the engine | Per extra slot | RAM, not file cache |", chapter)

    def test_a_cpu_result_without_ram_has_no_memory_section(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.fixture(d)
            self.with_ram(root, cpu=True)
            for quant in ("Q1_0", "Q2_0"):
                for kind in ("yesno", "summary", "vram"):
                    path = os.path.join(root, "m1", "data", "gpu-a", quant, "llama-cpp-%s.json" % kind)
                    if os.path.exists(path):
                        with open(path) as f:
                            rep = json.load(f)
                        for r in rep["runs"]:
                            for k in [k for k in r if k.startswith("ram_")]:
                                del r[k]
                        with open(path, "w") as f:
                            json.dump(rep, f)
            self.assertEqual(self.run_tool(root).returncode, 0)
            with open(os.path.join(root, "m1", "gpu-a.md")) as f:
                chapter = f.read().split("## Q1_0, llama.cpp")[1].split("\n## ")[0]
            self.assertNotIn("memory", chapter.lower().replace("gpu memory", "").replace("test server", ""))

    def test_an_attach_result_shows_the_ram_in_one_row(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.attach_fixture(d)
            for kind in ("yesno", "summary"):
                path = os.path.join(root, "m1", "data", "gpu-a", "Q4_K_M", "vllm-%s.json" % kind)
                with open(path) as f:
                    rep = json.load(f)
                r = rep["runs"][0]
                r["vram_mib_after_warmup"], r["vram_mib_peak"] = 9000, 9100
                r["ram_mib_after_warmup"], r["ram_anon_mib_after_warmup"], r["ram_mib_peak"], r["ram_anon_mib_peak"] = 5000, 3000, 5200, 3100
                with open(path, "w") as f:
                    json.dump(rep, f)
            self.assertEqual(self.run_tool(root).returncode, 0)
            with open(os.path.join(root, "m1", "gpu-a.md")) as f:
                page = f.read()
            self.assertIn("### GPU memory (VRAM) and system memory (RAM)", page)
            self.assertIn("| Engine | VRAM | RAM | RAM, not file cache |\n|---|---|---|---|\n| vLLM | 9,100 MiB | 5,200 MiB | 3,100 MiB |", page)

    def test_an_attach_chapter_keeps_the_vram_under_load_and_takes_the_ram_from_the_memory_report(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.attach_fixture(d)
            data = os.path.join(root, "m1", "data", "gpu-a", "Q4_K_M")
            for kind in ("yesno", "summary"):
                path = os.path.join(data, "vllm-%s.json" % kind)
                with open(path) as f:
                    rep = json.load(f)
                rep["runs"][0]["vram_mib_after_warmup"], rep["runs"][0]["vram_mib_peak"] = 9000, 9500   # under load
                with open(path, "w") as f:
                    json.dump(rep, f)
            with open(os.path.join(data, "vllm-yesno.json")) as f:
                mem = json.load(f)
            r = mem["runs"][0]
            r["vram_mib_after_warmup"], r["vram_mib_peak"] = 8800, 8800   # one request: lower
            r["ram_mib_after_warmup"], r["ram_anon_mib_after_warmup"], r["ram_mib_peak"], r["ram_anon_mib_peak"] = 5000, 3000, 5200, 3100
            with open(os.path.join(data, "vllm-vram.json"), "w") as f:
                json.dump(mem, f)
            self.assertEqual(self.run_tool(root).returncode, 0)
            with open(os.path.join(root, "m1", "gpu-a.md")) as f:
                page = f.read()
            self.assertIn("| vLLM | 9,500 MiB | 5,200 MiB | 3,100 MiB |", page)   # VRAM of the speed run, RAM of the memory run
            self.assertIn("RAM from `/proc` in a separate run with one request", page)
            self.assertEqual(self.run_tool(root, "--check").returncode, 0)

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

    def quality_fixture(self, d, only=False):
        """fixture() plus a quality report in the Q1_0 llama.cpp chapter, and one for an engine build that has no speed run (Q1_0, "newer build")."""
        root = self.fixture(d)
        dd = os.path.join(root, "m1", "data", "gpu-a", "Q1_0")
        if not only:
            with open(os.path.join(dd, "llama-cpp-quality.json"), "w") as f:
                json.dump(quality_report("Model One", "Q1_0", "llama.cpp"), f)
        with open(os.path.join(dd, "newer-quality.json"), "w") as f:
            json.dump(quality_report("Model One", "Q1_0", "newer build"), f)
        with open(os.path.join(root, "README.md"), "w") as f:
            f.write("# Index\n<!-- bench-table:start -->\n<!-- bench-table:end -->\n\n## Quality\n<!-- quality-table:start -->\n<!-- quality-table:end -->\nend\n")
        return root

    def test_a_quality_report_is_a_quality_section_beside_the_speed_tables(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.quality_fixture(d)
            self.assertEqual(self.run_tool(root).returncode, 0)
            page = open(os.path.join(root, "m1", "gpu-a.md")).read()
            chapter = page[page.index("## Q1_0, llama.cpp\n"):page.index("## Q1_0, newer build")]
            for part in ("### Yes/no checks", "### GPU memory (VRAM)", "### Quality", "dataset v1 of `dispatcher/tools/quality_bench.py`, run on 2026-01-03", "[scoring.md](../scoring.md)",
                         "| Checklist | recall of `yes`: the real problems that were flagged (`unsure` counts as flagged) | 66.7% (2 of 3) |",
                         "| Checklist | precision of `yes`: the flags that were right | 50.0% (1 of 2) |", "| Checklist | `unsure` answers | 20.0% (1 of 5) |",
                         "| Checklist | another answer when asked twice (lower is better) | 20.0% (1 of 5) |", "| Classify | right label | 75.0% (3 of 4) |",
                         "| Summarize | planted facts kept | 75.0% (3 of 4) |", "| Summarize | names and numbers that are not in the source (lower is better) | 25.0% (1 of 4) |",
                         "| Summarize | within the word limit | 1 of 1 |", "| Not found | said so when the text did not hold the answer | 50.0% (1 of 2) |",
                         "| Not found | right value when the text held it | 100.0% (1 of 1) |",
                         "by kind of text: code 50.0% (1 of 2), log 33.3% (1 of 3); by length of the text: under 3,000 characters 50.0% (1 of 2), over 6,000 characters 33.3% (1 of 3).",
                         "1 of 2 `no` answers came with a text in the evidence field, where the prompt asks for an empty one (the client drops it).", "Right labels by set: kinds 75.0% (3 of 4).",
                         "18 requests, one at a time, temperature 0, answer format `json_schema`, context 4096 tokens. No request failed.",
                         "- **Quality (dataset v1):** recall of `yes` 66.7%, precision of `yes` 50.0%, right label 75.0%, planted facts kept 75.0%, invented 25.0%, said \"not found\" when it was not there 50.0%.",
                         "- [`data/gpu-a/Q1_0/llama-cpp-quality.json`](data/gpu-a/Q1_0/llama-cpp-quality.json)"):
                self.assertIn(part, chapter)
            self.assertLess(chapter.index("### GPU memory (VRAM)"), chapter.index("### Quality"))   # after the speed tables, before the raw data
            self.assertLess(chapter.index("### Quality"), chapter.index("### Raw data"))
            other = page[page.index("## Q2_0, llama.cpp\n"):]
            self.assertNotIn("### Quality", other)   # a chapter without a quality file is as before
            model = open(os.path.join(root, "m1", "README.md")).read()
            self.assertIn("| GPU | Quantization | Engine | Dataset | Recall of yes | Precision of yes | Right label | Facts kept | Invented | Said not found | Page |", model)
            self.assertIn("| Test GPU | Q1_0 | llama.cpp | v1 | 66.7% | 50.0% | 75.0% | 75.0% | 25.0% | 50.0% | [gpu-a](gpu-a.md#q1_0-llamacpp) |", model)
            index = open(os.path.join(root, "README.md")).read()
            self.assertIn("| Model One | Q1_0 | llama.cpp | Test GPU | v1 | 66.7% | 50.0% | 75.0% | 75.0% | 25.0% | 50.0% | [page](m1/gpu-a.md#q1_0-llamacpp) |", index)
            self.assertIn("| Model One | Q1_0 | newer build | Test GPU | v1 |", index)
            self.assertTrue(index.endswith("<!-- quality-table:end -->\nend\n"))
            self.assertEqual(self.run_tool(root, "--check").returncode, 0)
            first = {f: open(os.path.join(root, f)).read() for f in ("README.md", "m1/README.md", "m1/gpu-a.md")}
            self.run_tool(root)
            self.assertEqual(first, {f: open(os.path.join(root, f)).read() for f in first})

    def test_a_quality_report_without_a_speed_run_is_a_chapter_of_its_own(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.quality_fixture(d)
            dd = os.path.join(root, "m2", "data", "cpu-b", "I2_S")   # a model that has a quality report and nothing else
            os.makedirs(dd)
            rep = quality_report("Model Two", "I2_S", "cpu engine")
            rep["hardware"] = {"gpu": "Test CPU (CPU, 8 threads)", "gpu_memory": "64 GiB RAM", "driver": "-", "cpu_only": True, "engine_version": "v2"}
            rep["checklist"]["asked_twice"] = 0   # asked once: no row for the second answer
            rep["run"]["failed_requests"] = {"context": 2, "http 500": 1}
            rep["engine_args"] = "--reasoning off"
            rep["note"] = "the chat template of this file | drops the system message"
            with open(os.path.join(dd, "cpu-engine-quality.json"), "w") as f:
                json.dump(rep, f)
            self.assertEqual(self.run_tool(root).returncode, 0)
            page = open(os.path.join(root, "m1", "gpu-a.md")).read()
            self.assertIn("[Q1_0, newer build](#q1_0-newer-build)", page)
            chapter = page[page.index("## Q1_0, newer build"):page.index("## Q2_0, llama.cpp\n")]
            for part in ("| Speed | not measured with this engine build: this chapter has the quality scores only |", "one slot, context 4096 tokens", "### In short\n\n- **Quality (dataset v1):**",
                         "### Quality", "- [`data/gpu-a/Q1_0/newer-quality.json`](data/gpu-a/Q1_0/newer-quality.json)"):
                self.assertIn(part, chapter)
            for part in ("### Yes/no checks", "### GPU memory (VRAM)", "yesno.json"):
                self.assertNotIn(part, chapter)
            index = open(os.path.join(root, "README.md")).read()
            speed = index[:index.index("## Quality")]
            self.assertNotIn("newer build", speed)   # no speed row for it
            self.assertNotIn("Model Two", speed)
            self.assertIn("| Model Two | I2_S | cpu engine | Test CPU (CPU, 8 threads) | v1 |", index)
            two = open(os.path.join(root, "m2", "cpu-b.md")).read()
            self.assertIn("# Model Two on Test CPU (CPU, 8 threads)", two)
            self.assertIn("Requests that failed: context 2, http 500 1.", two)
            self.assertIn("one slot, context 4096 tokens, started with `--reasoning off` |", two)
            self.assertIn("answer format `json_schema`, context 4096 tokens, started with `--reasoning off`.", two)
            self.assertNotIn("thinks first", two)
            self.assertIn("**Note:** the chat template of this file / drops the system message\n\n| Job | Measure | Score |", two)
            self.assertNotIn("another answer when asked twice", two)
            model = open(os.path.join(root, "m2", "README.md")).read()
            self.assertNotIn("requests/s", model)   # no speed table without a speed run
            self.assertIn("| Test CPU (CPU, 8 threads) | I2_S | cpu engine | v1 |", model)
            self.assertEqual(self.run_tool(root, "--check").returncode, 0)

    def test_two_dataset_versions_are_two_rows_and_two_runs_of_one_are_a_mean_with_their_distance(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.quality_fixture(d)
            dd = os.path.join(root, "m1", "data", "gpu-a", "Q1_0")
            for run, order in ((1, None), (2, "reversed")):
                rep = quality_report("Model One", "Q1_0", "llama.cpp", date="2026-02-0%d" % run)
                rep["dataset"] = "v2"
                if order:
                    rep["order"] = order
                    rep["classify"].update(right=4, accuracy=1.0)   # the second run got one more label right
                with open(os.path.join(dd, "llama-cpp-quality-v2-run%d.json" % run), "w") as f:
                    json.dump(rep, f)
            self.assertEqual(self.run_tool(root).returncode, 0)
            page = open(os.path.join(root, "m1", "gpu-a.md")).read()
            chapter = page[page.index("## Q1_0, llama.cpp\n"):page.index("## Q1_0, newer build")]
            v1, v2 = chapter.index("### Quality (dataset v1)"), chapter.index("### Quality (dataset v2)")
            self.assertLess(v1, v2)   # one section per dataset version, the older first
            one, two = chapter[v1:v2], chapter[v2:]
            self.assertIn("| Job | Measure | Score | 95% interval |", one)
            self.assertIn("| Checklist | recall of `yes`: the real problems that were flagged (`unsure` counts as flagged) | 66.7% (2 of 3) | 20.8% to 93.9% |", one)
            self.assertIn("| Summarize | within the word limit | 1 of 1 | - |", one)
            self.assertNotIn("Run 1", one)
            for part in ("dataset v2 of `dispatcher/tools/quality_bench.py`, 2 runs (run 1: the items in the order of the dataset; run 2: the items in the reverse order), run on 2026-02-01 and 2026-02-02.",
                         "| Job | Measure | Run 1 | Run 2 | Mean | 95% interval |\n|---|---|---|---|---|---|\n",
                         "| Classify | right label | 75.0% (3 of 4) | 100.0% (4 of 4) | 87.5% \u00b112.5 | 39.6% to 98.7% |",
                         "| Checklist | precision of `yes`: the flags that were right | 50.0% (1 of 2) | 50.0% (1 of 2) | 50.0% \u00b10.0 |",
                         "| Summarize | within the word limit | 1 of 1 | 1 of 1 | - | - |", "half the distance between the lowest and the highest run",
                         "Checklist mistakes (run 1) (a missed `yes`, or a `yes` that was wrong)", "Run 1: 18 requests, one at a time", "Run 2: 18 requests, one at a time",
                         "- [`data/gpu-a/Q1_0/llama-cpp-quality.json`](data/gpu-a/Q1_0/llama-cpp-quality.json)\n- [`data/gpu-a/Q1_0/llama-cpp-quality-v2-run1.json`](data/gpu-a/Q1_0/llama-cpp-quality-v2-run1.json)\n"
                         "- [`data/gpu-a/Q1_0/llama-cpp-quality-v2-run2.json`](data/gpu-a/Q1_0/llama-cpp-quality-v2-run2.json)\n"):
                self.assertIn(part, two)
            short = chapter[chapter.index("### In short"):chapter.index("### Yes/no checks")]
            self.assertIn("- **Quality (dataset v1):** recall of `yes` 66.7%, precision of `yes` 50.0%, right label 75.0%,", short)
            self.assertIn("- **Quality (dataset v2 (mean of 2 runs)):** recall of `yes` 66.7% \u00b10.0, precision of `yes` 50.0% \u00b10.0, right label 87.5% \u00b112.5,", short)
            model = open(os.path.join(root, "m1", "README.md")).read()
            self.assertIn("| Test GPU | Q1_0 | llama.cpp | v1 | 66.7% | 50.0% | 75.0% | 75.0% | 25.0% | 50.0% | [gpu-a](gpu-a.md#q1_0-llamacpp) |\n"
                          "| Test GPU | Q1_0 | llama.cpp | v2 (mean of 2 runs) | 66.7% \u00b10.0 | 50.0% \u00b10.0 | 87.5% \u00b112.5 | 75.0% \u00b10.0 | 25.0% \u00b10.0 | 50.0% \u00b10.0 | [gpu-a](gpu-a.md#q1_0-llamacpp) |\n", model)
            self.assertIn("A row with several runs shows their mean", model)
            index = open(os.path.join(root, "README.md")).read()
            block = index[index.index("<!-- quality-table:start -->"):index.index("<!-- quality-table:end -->")]
            new, old = block.index("Dataset v2:\n\n| Model |"), block.index("Dataset v1:\n\n| Model |")
            self.assertLess(new, old)   # a table for each version, the newest first: the two are never one ranking
            self.assertIn("| Model One | Q1_0 | llama.cpp | Test GPU | v2 (mean of 2 runs) | 66.7% \u00b10.0 |", block[new:old])
            self.assertNotIn("| v1 |", block[new:old])
            self.assertIn("| Model One | Q1_0 | llama.cpp | Test GPU | v1 | 66.7% |", block[old:])
            self.assertIn("| Model One | Q1_0 | newer build | Test GPU | v1 |", block[old:])
            self.assertNotIn("v2", block[old:])
            self.assertEqual(self.run_tool(root, "--check").returncode, 0)

    def test_ten_runs_are_in_the_order_of_their_numbers_and_a_row_links_to_the_heading_of_its_chapter(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.quality_fixture(d)
            dd = os.path.join(root, "m2", "data", "cpu-b", "I2_S")   # a chapter without a speed run: its first quality report names it
            os.makedirs(dd)
            with open(os.path.join(dd, "eng-quality.json"), "w") as f:
                json.dump(quality_report("Model Two", "I2_S", "engine one"), f)
            for run in (1, 2, 10):
                rep = quality_report("Model Two", "I2_S", "engine one (build 2)", date="2026-02-%02d" % run)   # another engine text than the v1 report
                rep["dataset"] = "v2 (draft)"   # a version name that looks like the cell of a mean
                rep["order"], rep["seed"] = "shuffled", run
                with open(os.path.join(dd, "eng-quality-v2-run%d.json" % run), "w") as f:
                    json.dump(rep, f)
            self.assertEqual(self.run_tool(root).returncode, 0)
            page = open(os.path.join(root, "m2", "cpu-b.md")).read()
            self.assertIn("## I2_S, engine one\n", page)
            self.assertIn("3 runs (run 1: the items shuffled with seed 1; run 2: the items shuffled with seed 2; run 3: the items shuffled with seed 10)", page)
            self.assertLess(page.index("eng-quality.json"), page.index("eng-quality-v2-run1.json"))
            self.assertLess(page.index("eng-quality-v2-run2.json"), page.index("eng-quality-v2-run10.json"))
            model = open(os.path.join(root, "m2", "README.md")).read()
            self.assertIn("| v2 (draft) (mean of 3 runs) |", model)
            self.assertEqual(model.count("[cpu-b](cpu-b.md#i2_s-engine-one) |"), 2)   # both rows link to the heading the chapter really has
            index = open(os.path.join(root, "README.md")).read()
            self.assertEqual(index.count("[page](m2/cpu-b.md#i2_s-engine-one) |"), 2)
            block = index[index.index("Dataset v2 (draft):"):index.index("Dataset v1:")]
            self.assertIn("| Model Two | I2_S | engine one (build 2) |", block)   # its own table, not the one of another version
            self.assertNotIn("Model One", block)
            self.assertEqual(self.run_tool(root, "--check").returncode, 0)

    def test_a_chapter_with_one_dataset_version_has_one_quality_table_in_the_index(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.quality_fixture(d)
            self.assertEqual(self.run_tool(root).returncode, 0)
            index = open(os.path.join(root, "README.md")).read()
            self.assertNotIn("Dataset v1:", index)
            self.assertEqual(index.count("| Model | Quantization | Engine | GPU | Dataset |"), 1)
            self.assertNotIn("CPU:", index)   # one kind of device: no caption

    def test_the_index_has_a_table_for_the_gpus_and_one_for_the_cpus(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.quality_fixture(d)
            for quant, engine, slug in (("I2_S", "cpu engine", "cpu-engine"),):
                dd = os.path.join(root, "m2", "data", "cpu-b", quant)
                os.makedirs(dd)
                hardware = {"gpu": "Test CPU (CPU, 8 threads)", "gpu_memory": "64 GiB RAM", "driver": "-", "cpu_only": True, "engine_version": "v2"}
                for mode in ("yesno", "summary"):
                    rep = report("Model Two", quant, engine, mode)
                    rep["hardware"] = hardware
                    with open(os.path.join(dd, "%s-%s.json" % (slug, mode)), "w") as f:
                        json.dump(rep, f)
                rep = quality_report("Model Two", quant, engine)
                rep["hardware"] = hardware
                with open(os.path.join(dd, "%s-quality.json" % slug), "w") as f:
                    json.dump(rep, f)
            self.assertEqual(self.run_tool(root).returncode, 0)
            index = open(os.path.join(root, "README.md")).read()
            speed, quality = index[:index.index("## Quality")], index[index.index("## Quality"):]
            self.assertLess(speed.index("GPU:\n\n| Model | Quantization | Engine | GPU (memory) |"), speed.index("CPU:\n\n| Model | Quantization | Engine | CPU (RAM) |"))
            gpu, cpu = speed.split("CPU:\n\n")
            self.assertIn("Test GPU (8192 MiB)", gpu)
            self.assertNotIn("Test CPU", gpu)
            self.assertIn("| Model Two | I2_S | cpu engine | Test CPU (CPU, 8 threads) (64 GiB RAM) |", cpu)
            self.assertNotIn("Test GPU", cpu)
            self.assertNotIn("Dataset v1", quality)   # one dataset version: the captions name the device only
            qgpu, qcpu = quality.split("CPU:\n\n")
            self.assertIn("GPU:\n\n| Model | Quantization | Engine | GPU | Dataset |", qgpu)
            self.assertIn("| Model | Quantization | Engine | CPU | Dataset |", qcpu)
            self.assertIn("| Model Two | I2_S | cpu engine | Test CPU (CPU, 8 threads) | v1 |", qcpu)
            self.assertNotIn("Model Two", qgpu)
            self.assertEqual(self.run_tool(root, "--check").returncode, 0)

    def test_an_index_without_the_quality_markers_keeps_its_text(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.quality_fixture(d)
            with open(os.path.join(root, "README.md"), "w") as f:
                f.write("# Index\n<!-- bench-table:start -->\n<!-- bench-table:end -->\nno quality block here\n")
            self.assertEqual(self.run_tool(root).returncode, 0)
            index = open(os.path.join(root, "README.md")).read()
            self.assertTrue(index.endswith("no quality block here\n"))
            self.assertNotIn("Recall of yes", index)
            self.assertIn("### Quality", open(os.path.join(root, "m1", "gpu-a.md")).read())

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


def bench_page_module():
    spec = importlib.util.spec_from_file_location("bench_page", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def row(model, quant, engine, label, vals, gpu="Test GPU", memory="8192 MiB", top=8):
    return (model, quant, engine, gpu, memory, label, top, vals, "docs/benchmarks/x.md")


class ShortTables(unittest.TestCase):
    """The block of the repository README: what every row shares is said once, and the tables hold only the slot counts 1 and 4."""

    def setUp(self):
        self.tool = bench_page_module()

    def rows(self):
        return [
            row("Model A", "Q1_0", "llama.cpp (PrismML build 12303)", "yes/no checks", {1: 1.8, 2: 1.78, 3: 1.77, 4: 1.79}),
            row("Model A", "Q1_0", "llama.cpp (PrismML build 12303)", "summaries", {1: 0.84, 2: 0.94, 3: 1.0, 4: 1.03}),
            row("Model B", "PQ2_0", "llama.cpp (PrismML build 12335)", "yes/no checks", {1: 2.5, 2: 2.39, 3: 2.39, 4: 2.15}),
            row("Model B", "PQ2_0", "llama.cpp (PrismML build 12335)", "summaries", {1: 0.73, 2: 0.95, 3: 1.06, 4: 1.12}),
            row("Model C", "Q2_0", "llama.cpp (PrismML build 12335)", "yes/no checks", {1: 0.49, 2: 0.47}),
            row("Model C", "Q2_0", "llama.cpp (PrismML build 12335)", "summaries", {1: 0.14, 2: 0.19}),
        ]

    def test_one_machine_is_a_note_and_two_tables_of_the_slots_one_and_four(self):
        out = self.tool.short_tables(self.rows())

        note = out.splitlines()[0]
        self.assertIn("Measured on Test GPU (8192 MiB) with llama.cpp (PrismML builds: 12303 for Model A, 12335 for the other models), 8 clients at once.", note)
        self.assertEqual(out.count("| Model | Quantization | 1 slot | 4 slots |"), 2)
        self.assertIn("**Yes/no checks**", out)
        self.assertIn("**Summaries**", out)
        self.assertIn("| Model A | Q1_0 | 1.80 | 1.79 |", out)
        self.assertIn("| Model A | Q1_0 | 0.84 | 1.03 |", out)
        self.assertIn("| Model C | Q2_0 | 0.49 | - |", out)   # a slot count that was not run is a dash
        for gone in ("GPU (memory)", "Engine", "2 slots", "3 slots", "Test,", "clients |"):
            self.assertNotIn(gone, out.split("\n", 1)[1])
        self.assertLess(out.index("**Yes/no checks**"), out.index("**Summaries**"))

    def test_no_featured_row_is_a_sentence_and_no_table(self):
        self.assertEqual(self.tool.short_tables([]), "No featured model has a measured result yet.\n")

    def test_one_engine_is_named_as_it_is(self):
        rows = [row("Model A", "Q1_0", "vLLM 0.35.0", "yes/no checks", {1: 1.0, 4: 2.0})]

        self.assertIn("with vLLM 0.35.0, 8 clients at once.", self.tool.short_tables(rows))

    def test_a_second_gpu_becomes_a_column_and_the_note_names_both(self):
        rows = [row("Model A", "Q1_0", "llama.cpp", "yes/no checks", {1: 1.0, 4: 2.0}),
                row("Model A", "Q1_0", "llama.cpp", "yes/no checks", {1: 3.0, 4: 4.0}, gpu="Other GPU", memory="24000 MiB")]

        out = self.tool.short_tables(rows)

        self.assertIn("Measured on Other GPU (24000 MiB) and Test GPU (8192 MiB)", out)
        self.assertIn("| Model | Quantization | GPU | 1 slot | 4 slots |", out)
        self.assertIn("| Model A | Q1_0 | Other GPU (24000 MiB) | 3.00 | 4.00 |", out)

    def test_a_model_run_on_two_engines_gets_an_engine_column(self):
        rows = [row("Model A", "Q1_0", "llama.cpp", "yes/no checks", {1: 1.0, 4: 2.0}),
                row("Model A", "Q4_K_M", "vLLM", "yes/no checks", {None: 5.0})]

        out = self.tool.short_tables(rows)

        self.assertIn("| Model | Quantization | Engine | 1 slot | 4 slots | engine default |", out)
        self.assertIn("| Model A | Q4_K_M | vLLM | - | - | 5.00 |", out)

    def test_rows_with_other_client_counts_get_a_clients_column(self):
        rows = [row("Model A", "Q1_0", "llama.cpp", "yes/no checks", {1: 1.0, 4: 2.0}, top=8),
                row("Model B", "Q1_0", "llama.cpp", "yes/no checks", {1: 1.0, 4: 2.0}, top=4)]

        out = self.tool.short_tables(rows)

        self.assertIn("| Model | Quantization | Clients | 1 slot | 4 slots |", out)
        self.assertNotIn("clients at once", out)

    def test_the_repository_readme_is_the_generated_block_and_not_stale(self):
        result = subprocess.run([sys.executable, TOOL, os.path.join(REPO, "docs", "benchmarks"), "--readme", os.path.join(REPO, "README.md"), "--check"],  # noqa: S603
                                capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
