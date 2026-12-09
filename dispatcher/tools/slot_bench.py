#!/usr/bin/env python3
"""How many requests per second does llama-server serve with 1, 2 or 4 slots? A reproducible test for docs/benchmarks/README.md.

It starts its OWN llama-server on a spare port (never the one the dispatcher uses), once per slot count, sends the same load to it and prints one
JSON line per slot count. The prompts are chunks of text files under --root (about 3,000 tokens each); nothing is sent anywhere else.

    python3 -I dispatcher/tools/slot_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --root . --mode yesno
    python3 -I dispatcher/tools/slot_bench.py --engine ... --model ... --mode summary --slots 1,2,4 --run-as llmrun

--mode yesno   a yes/no question per chunk, answer cut at 4 tokens (prefill-bound, like a checklist)
--mode summary a summary of about 150 words per chunk, answer up to 300 tokens (decode-bound, like local_summarize)
--run-as USER  start the engine through `sudo -n -u USER` (when the engine files belong to another user); the engine's folder is added to
               LD_LIBRARY_PATH. The context of the test server is 8,192 tokens per slot. Standard library only.
"""
import argparse
import glob
import json
import os
import random
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.request

QUESTIONS = ("Does this text contain a hard-coded password, API key or token?", "Does this text contain a TODO or FIXME?",
             "Does this text contain an SQL string built by concatenation?", "Does this text mention a private IP address?",
             "Does this text swallow an exception silently?", "Does this text contain a shell command with sudo?")


def hardware(engine, run_as=""):
    """GPU model, memory and driver, and the engine's version line: what makes results comparable. No host name, user name, path or address."""
    info = {}
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"], capture_output=True, text=True, timeout=15).stdout
        name, mem, drv = [x.strip() for x in out.splitlines()[0].split(",")]
        info.update({"gpu": name, "gpu_memory": mem, "driver": drv})
    except Exception:
        info["gpu"] = "unknown (nvidia-smi not available)"
    try:
        lib = os.path.dirname(os.path.abspath(engine)) + ":/usr/local/cuda/lib64"
        cmd = (["sudo", "-n", "-u", run_as, "env", "LD_LIBRARY_PATH=" + lib] if run_as else []) + [engine, "--version"]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=dict(os.environ, LD_LIBRARY_PATH=lib))
        line = next((ln for ln in (out.stdout + out.stderr).splitlines() if "version" in ln.lower()), "")
        info["engine_version"] = line.strip()[:120]
    except Exception:
        info["engine_version"] = "unknown"
    return info


def vram_of_port(port):
    """GPU memory in MiB of the process that serves this port (nvidia-smi compute apps matched by the command line), or None."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"], capture_output=True,
                             text=True, timeout=15).stdout
        total = 0
        for line in out.splitlines():
            pid, mem = [x.strip() for x in line.split(",")]
            try:
                with open("/proc/%s/cmdline" % pid, "rb") as f:
                    cmd = f.read().replace(b"\0", b" ").decode(errors="ignore")
            except OSError:
                continue
            if "--port %d " % port in cmd + " ":
                total += int(mem)
        return total or None
    except Exception:
        return None


def guess_quant(path):
    """The quantization named in a GGUF file name (Q1_0, PQ2_0, Q4_K_M, IQ3_XS, BF16 ...), or "unknown"."""
    m = re.search(r"(?<![A-Za-z0-9])((?:[IP]?Q\d(?:_[A-Z0-9]+)*)|BF16|F16|F32)(?![A-Za-z0-9])", os.path.basename(path), re.I)
    return m.group(1).upper() if m else "unknown"


def load_text(root):
    files = [f for f in glob.glob(os.path.join(root, "**", "*"), recursive=True)
             if os.path.isfile(f) and f.endswith((".py", ".md", ".cjs", ".sh", ".sql")) and "/.git/" not in f]
    text = "\n".join(open(f, errors="ignore").read() for f in sorted(files))
    if len(text) < 20000:
        sys.exit("--root holds too little text (need about 20 KB of .py .md .cjs .sh .sql files)")
    return text


def request(url, prompt, max_tokens, cache_prompt=True):
    body = json.dumps({"model": "bench", "messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens, "temperature": 0,
                       "cache_prompt": cache_prompt}).encode()
    t0 = time.time()
    with urllib.request.urlopen(urllib.request.Request(url, body, {"Content-Type": "application/json"}), timeout=300) as r:
        d = json.load(r)
    return time.time() - t0, d["usage"]["prompt_tokens"], d["usage"]["completion_tokens"]


def run(url, text, mode, case, clients, per, shared):
    lat, toks, outs, lock = [], [], [], threading.Lock()
    max_tokens = 4 if mode == "yesno" else 300

    def chunk(rng):
        s = rng.randrange(0, len(text) - 9000)
        return text[s:s + 9000]

    def worker(i):
        # one seed per (case, client): no two requests of a whole benchmark share a chunk, so the engine's prompt cache cannot make a
        # later run faster, and every invocation sends the very same prompts
        rng = random.Random(1000 * (case + 1) + i)
        c = chunk(rng)
        for k in range(per):
            if not shared:
                c = chunk(rng)
            ask = QUESTIONS[k % len(QUESTIONS)] + " Answer YES or NO." if mode == "yesno" else "Summarize the text above in about 150 words."
            dt, pt, ct = request(url, c + "\n\n" + ask, max_tokens, cache_prompt=shared)
            with lock:
                lat.append(dt)
                toks.append(pt)
                outs.append(ct)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(clients)]
    t0 = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.time() - t0
    lat.sort()
    n = len(lat)
    return {"requests": n, "wall_s": round(wall, 1), "req_per_s": round(n / wall, 2), "p50_s": round(lat[n // 2], 2),
            "p95_s": round(lat[max(0, int(n * 0.95) - 1)], 2), "avg_prompt_tokens": int(statistics.mean(toks)),
            "avg_answer_tokens": int(statistics.mean(outs)), "answer_tok_per_s_total": round(sum(outs) / wall)}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--engine", required=True, help="path of llama-server")
    ap.add_argument("--model", required=True, help="GGUF model file")
    ap.add_argument("--root", default=".", help="folder whose text files make the prompts (default: current folder)")
    ap.add_argument("--mode", choices=("yesno", "summary"), default="yesno")
    ap.add_argument("--slots", default="1,2,4", help="slot counts to test, comma separated (default 1,2,4)")
    ap.add_argument("--clients", default="8,1", help="numbers of concurrent clients to test, comma separated (default 8,1)")
    ap.add_argument("--per", type=int, default=6, help="requests per client (default 6)")
    ap.add_argument("--port", type=int, default=8095, help="spare port for the test server (default 8095; never the dispatcher's or the model's)")
    ap.add_argument("--run-as", default="", help="start the engine as this user through sudo -n")
    ap.add_argument("--quantization", default="", help="quantization of the model for the report, for example Q1_0 (default: found in the file name)")
    ap.add_argument("--engine-name", default="llama.cpp", help="inference engine for the report, for example \"llama.cpp (PrismML build)\" (default llama.cpp; this script starts llama-server)")
    ap.add_argument("--model-name", default="", help="name of the model for the report, for example Bonsai-8B-Q1_0 (default: the file name)")
    ap.add_argument("--out", default="", help="also write the whole result as one JSON file (for docs/benchmarks/README.md, section Send your result)")
    ap.add_argument("--shared-prefix", action="store_true", help="each client keeps one chunk and only changes the question (prompt cache on, like local_checklist); without it every request has a new chunk and the prompt cache is off")
    a = ap.parse_args()
    text = load_text(a.root)
    url = "http://127.0.0.1:%d/v1/chat/completions" % a.port
    engine_dir = os.path.dirname(os.path.abspath(a.engine))
    report = {"format": 1, "hardware": hardware(a.engine, a.run_as), "model": a.model_name or os.path.splitext(os.path.basename(a.model))[0], "quantization": a.quantization or guess_quant(a.model),
              "engine": a.engine_name, "mode": a.mode,
              "shared_prefix": a.shared_prefix, "runs": []}
    for slots in [int(x) for x in a.slots.split(",")]:
        env_part = ["env", "LD_LIBRARY_PATH=%s:/usr/local/cuda/lib64" % engine_dir, "CUDA_VISIBLE_DEVICES=0"]
        cmd = (["sudo", "-n", "-u", a.run_as] + env_part if a.run_as else []) + [a.engine, "-m", a.model, "--host", "127.0.0.1", "--port", str(a.port),
               "-c", str(8192 * slots), "-np", str(slots), "-ngl", "99", "-t", "4", "--jinja", "--no-webui"]
        env = os.environ if a.run_as else dict(os.environ, LD_LIBRARY_PATH=engine_dir + ":/usr/local/cuda/lib64")
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        try:
            for _ in range(180):
                try:
                    urllib.request.urlopen("http://127.0.0.1:%d/health" % a.port, timeout=2)
                    break
                except Exception:
                    time.sleep(1)
            else:
                sys.exit("the test server did not start (slots %d)" % slots)
            request(url, text[:9000] + "\nWarm up. Answer in one line.", 8, cache_prompt=False)
            result = {"slots": slots, "mode": a.mode, "shared_prefix": a.shared_prefix, "context_per_slot": 8192,
                      "vram_mib_after_warmup": vram_of_port(a.port)}
            peak = result["vram_mib_after_warmup"]
            for case, c in enumerate(int(x) for x in a.clients.split(",")):
                result["clients_%d" % c] = run(url, text, a.mode, case, c, a.per, a.shared_prefix)
                now = vram_of_port(a.port)
                peak = max(peak or 0, now or 0) or None
            result["vram_mib_peak"] = peak
            print(json.dumps(result), flush=True)
            report["runs"].append(result)
        finally:
            # stop only the server of this test. Without --run-as it is our own child. Through sudo the engine belongs to another user: kill
            # only that user's process that holds the spare port (-u keeps the pattern from matching this script, which is ours; the bracket
            # keeps it from matching its own command line)
            if a.run_as:
                subprocess.run(["sudo", "-n", "pkill", "-u", a.run_as, "-f", "[-]-port %d " % a.port], check=False)
            else:
                proc.terminate()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
    if a.out:
        with open(a.out, "w") as f:
            json.dump(report, f, indent=2)
            f.write("\n")
        print("wrote " + a.out + " (GPU, memory, driver, engine version, model name and the numbers: no host name, user name or path)")


if __name__ == "__main__":
    main()
