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

ATTACH mode: test ANOTHER engine (vLLM, SGLang, TensorRT-LLM, any server that speaks the OpenAI chat-completions API). The script then starts
and stops nothing: you start the engine yourself and give its address. It sweeps --clients only, because such engines batch requests
continuously and have no fixed slot count; the engine decides its own concurrency (say how you set it in --settings).

    python3 -I dispatcher/tools/slot_bench.py --attach http://127.0.0.1:8000 --request-model MODEL_NAME_THE_SERVER_EXPECTS \
      --engine-name vLLM --engine-version 0.x.y --settings "max-num-seqs 32" --quantization Q4_K_M --model-name MyModel \
      --root . --mode yesno --clients 1,2,4,8 --api-key-file key.txt --out result-yesno.json

For numbers that can be compared, start the engine with its PREFIX CACHING OFF: the script sends no llama.cpp `cache_prompt` field in attach
mode (the report says "prompt_cache": "engine default"). --engine-pid PID adds the GPU memory of that process (and its child processes) from
nvidia-smi and its RAM from /proc; without it the report has no VRAM and no RAM. The attach address, the key and every path stay out of the report.

MEMORY: every run has the VRAM and the system RAM of the engine after the warm-up request and the highest value seen between the client counts:
ram_mib_* is the resident memory (VmRSS) of the engine process and its children, ram_anon_mib_* the part of it that is not file cache (RssAnon).
Children that share pages (the worker processes of vLLM and SGLang) can count a shared page twice. The memory pass for the pages is one yes/no
run with one request: --mode summary --slots 1,2,3,4 --clients 1 --per 1 (llama.cpp), written as <engine>-vram.json.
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


def cpu_info(threads):
    """CPU model, thread count and RAM for a CPU-only engine (bitnet.cpp): stored in the same fields as a GPU, so the pages need no change."""
    name = "unknown CPU"
    try:
        with open("/proc/cpuinfo") as f:
            name = next((ln.split(":", 1)[1].strip() for ln in f if ln.startswith("model name")), name)
    except OSError:
        pass
    mem = ""
    try:
        with open("/proc/meminfo") as f:
            kb = int(next(ln for ln in f if ln.startswith("MemTotal")).split()[1])
        mem = "%d GiB RAM" % round(kb / 1048576)
    except (OSError, StopIteration, ValueError):
        pass
    return {"gpu": "%s (CPU, %d threads)" % (name, threads), "gpu_memory": mem or "system RAM", "driver": "-", "cpu_only": True}


def hardware(engine, run_as="", version=None, cpu_threads=0):
    """GPU model, memory and driver, and the engine's version line: what makes results comparable. No host name, user name, path or address.
    version: a text given by the user (attach mode): the engine is not run then."""
    info = {}
    if cpu_threads:
        info.update(cpu_info(cpu_threads))
    else:
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"], capture_output=True, text=True, timeout=15).stdout
            name, mem, drv = [x.strip() for x in out.splitlines()[0].split(",")]
            info.update({"gpu": name, "gpu_memory": mem, "driver": drv})
        except Exception:
            info["gpu"] = "unknown (nvidia-smi not available)"
    if version is not None:
        info["engine_version"] = version[:120] or "unknown"
        return info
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


def tree_pids(pid):
    """The set of this process and all its descendants (empty when the process is gone)."""
    parents = {}
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                with open("/proc/%s/stat" % d) as f:
                    parents[int(d)] = int(f.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                pass
    out = set()
    for p in parents:
        q = p
        for _ in range(64):
            if q == pid:
                out.add(p)
                break
            q = parents.get(q, 0)
            if q <= 1:
                break
    return out


def vram_of_pid(pid):
    """GPU memory in MiB of this process and its child processes (vLLM and SGLang run one worker process per GPU), or None."""
    try:
        mine = tree_pids(pid)
        out = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"], capture_output=True,
                             text=True, timeout=15).stdout
        total = 0
        for line in out.splitlines():
            p, mem = [x.strip() for x in line.split(",")]
            if int(p) in mine:
                total += int(mem)
        return total or None
    except Exception:
        return None


def ram_of_pid(pid):
    """(resident, anonymous) system memory in MiB of this process and its descendants, from /proc/PID/status (VmRSS and RssAnon, which any user
    can read), or (None, None) when the process is gone. A `sudo` wrapper is left out: it is not the engine."""
    resident = anon = 0
    found = False
    for p in tree_pids(pid):
        try:
            with open("/proc/%d/comm" % p) as f:
                if f.read().strip() == "sudo":
                    continue
            fields = {}
            with open("/proc/%d/status" % p) as f:
                for line in f:
                    k, _, v = line.partition(":")
                    if k in ("VmRSS", "RssAnon"):
                        fields[k] = int(v.split()[0])   # kB
        except (OSError, ValueError, IndexError):
            continue
        if "VmRSS" in fields:
            found = True
            resident += fields["VmRSS"]
            anon += fields.get("RssAnon", 0)
    return (round(resident / 1024), round(anon / 1024)) if found else (None, None)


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


def request(url, prompt, max_tokens, cache_prompt=True, model="bench", key=""):
    """One chat completion. cache_prompt None: the field is not sent (attach mode: it is llama.cpp specific). key: Bearer key, never printed."""
    fields = {"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens, "temperature": 0}
    if cache_prompt is not None:
        fields["cache_prompt"] = cache_prompt
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    t0 = time.time()
    with urllib.request.urlopen(urllib.request.Request(url, json.dumps(fields).encode(), headers), timeout=300) as r:
        d = json.load(r)
    try:
        return time.time() - t0, d["usage"]["prompt_tokens"], d["usage"]["completion_tokens"]
    except (KeyError, TypeError):
        raise RuntimeError("the answer has no usage.prompt_tokens / usage.completion_tokens")


def run(target, text, mode, case, clients, per, shared, chunk_chars=9000):
    """target: {"url", "model", "key", "cache": True/False, or None to send no cache_prompt field}."""
    url = target["url"]
    lat, toks, outs, errors, lock = [], [], [], [], threading.Lock()
    max_tokens = 4 if mode == "yesno" else 300

    def chunk(rng):
        s = rng.randrange(0, len(text) - chunk_chars)
        return text[s:s + chunk_chars]

    def worker(i):
        # one seed per (case, client): no two requests of a whole benchmark share a chunk, so the engine's prompt cache cannot make a
        # later run faster, and every invocation sends the very same prompts
        rng = random.Random(1000 * (case + 1) + i)
        c = chunk(rng)
        for k in range(per):
            if not shared:
                c = chunk(rng)
            ask = QUESTIONS[k % len(QUESTIONS)] + " Answer YES or NO." if mode == "yesno" else "Summarize the text above in about 150 words."
            try:
                dt, pt, ct = request(url, c + "\n\n" + ask, max_tokens, None if target["cache"] is None else shared, target["model"], target["key"])
            except Exception as e:
                with lock:
                    errors.append("%s: %s" % (type(e).__name__, e))
                return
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
    if errors:
        sys.exit("a request failed (%d of %d clients): %s" % (len(errors), clients, errors[0]))
    lat.sort()
    n = len(lat)
    return {"requests": n, "wall_s": round(wall, 1), "req_per_s": round(n / wall, 2), "p50_s": round(lat[n // 2], 2),
            "p95_s": round(lat[max(0, int(n * 0.95) - 1)], 2), "avg_prompt_tokens": int(statistics.mean(toks)),
            "avg_answer_tokens": int(statistics.mean(outs)), "answer_tok_per_s_total": round(sum(outs) / wall)}


def ram_after_warmup(ram):
    """The two RAM fields of a run right after the warm-up request; ram() gives (resident, anonymous) in MiB or (None, None)."""
    resident, anon = ram()
    return {"ram_mib_after_warmup": resident, "ram_anon_mib_after_warmup": anon}


def sweep(target, text, a, result, vram, ram=lambda: (None, None)):
    """Run every --clients case against target, add the numbers to result; vram() gives the engine's GPU memory in MiB or None, ram() its
    system memory in MiB as (resident, anonymous) or (None, None)."""
    peak = result["vram_mib_after_warmup"]
    ram_peak, anon_peak = result.get("ram_mib_after_warmup"), result.get("ram_anon_mib_after_warmup")
    for case, c in enumerate(int(x) for x in a.clients.split(",")):
        result["clients_%d" % c] = run(target, text, a.mode, case, c, a.per, a.shared_prefix, a.chunk_chars)
        peak = max(peak or 0, vram() or 0) or None
        resident, anon = ram()
        ram_peak, anon_peak = max(ram_peak or 0, resident or 0) or None, max(anon_peak or 0, anon or 0) or None
    result["vram_mib_peak"] = peak
    result["ram_mib_peak"], result["ram_anon_mib_peak"] = ram_peak, anon_peak


def attach_main(a, text):
    """Attach mode: the engine is already running, we only send load to it. Nothing is started or stopped."""
    missing = [o for o, v in (("--request-model", a.request_model), ("--engine-name", a.engine_name), ("--quantization", a.quantization)) if not v]
    if missing:
        sys.exit("attach mode needs " + ", ".join(missing))
    for opt, v in (("--engine", a.engine), ("--model", a.model), ("--run-as", a.run_as), ("--slots", a.slots)):
        if v:
            sys.exit("%s does not work with --attach (the engine is not started; its own concurrency is not set here)" % opt)
    if not re.match(r"https?://[^/\s]+", a.attach):
        sys.exit("--attach needs a base URL such as http://127.0.0.1:8000")
    base = a.attach.rstrip("/")
    url = base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")
    model_name = a.model_name
    if not model_name:
        if a.request_model.startswith(("/", "~", ".")) or "\\" in a.request_model:
            sys.exit("--request-model looks like a path: give --model-name, so no path reaches the report")
        model_name = a.request_model
    key = ""
    if a.api_key_file:
        with open(a.api_key_file) as f:
            key = f.read().strip()
    labels = [a.engine_name, a.engine_version, a.settings, a.quantization, model_name]
    for needle in (base, re.sub(r"^https?://", "", base), key):
        if needle and any(needle in x for x in labels):
            sys.exit("a label (engine name, version, settings, model name) holds the attach address or the key: the report must not")
    target = {"url": url, "model": a.request_model, "key": key, "cache": None}
    try:
        request(url, text[:a.chunk_chars] + "\nWarm up. Answer in one line.", 8, None, a.request_model, key)
    except Exception as e:
        sys.exit("the warm-up request failed: %s: %s" % (type(e).__name__, e))
    vram = (lambda: vram_of_pid(a.vram_pid)) if a.vram_pid else (lambda: None)
    ram = (lambda: ram_of_pid(a.vram_pid)) if a.vram_pid else (lambda: (None, None))
    result = {"slots": None, "settings": a.settings, "attached": True, "mode": a.mode, "shared_prefix": a.shared_prefix, "prompt_cache": "engine default",
              "vram_mib_after_warmup": vram(), **ram_after_warmup(ram)}
    sweep(target, text, a, result, vram, ram)
    print(json.dumps(result), flush=True)
    report = {"format": 1, "hardware": hardware("", version=a.engine_version), "model": model_name, "quantization": a.quantization, "engine": a.engine_name,
              "mode": a.mode, "shared_prefix": a.shared_prefix, "attached": True, "settings": a.settings, "prompt_cache": "engine default", "runs": [result]}
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--engine", default="", help="path of llama-server (required unless --attach)")
    ap.add_argument("--model", default="", help="GGUF model file (required unless --attach)")
    ap.add_argument("--root", default=".", help="folder whose text files make the prompts (default: current folder)")
    ap.add_argument("--mode", choices=("yesno", "summary"), default="yesno")
    ap.add_argument("--slots", default="", help="slot counts to test, comma separated (default 1,2,4; not with --attach)")
    ap.add_argument("--clients", default="8,1", help="numbers of concurrent clients to test, comma separated (default 8,1)")
    ap.add_argument("--chunk-chars", type=int, default=9000, help="characters of text in each prompt (default 9000, about 3,000 tokens). Use less for a model whose context is short, for example 5000 for BitNet b1.58 2B4T (4,096 tokens)")
    ap.add_argument("--per", type=int, default=6, help="requests per client (default 6)")
    ap.add_argument("--port", type=int, default=8095, help="spare port for the test server (default 8095; never the dispatcher's or the model's)")
    ap.add_argument("--run-as", default="", help="start the engine as this user through sudo -n")
    ap.add_argument("--cpu", type=int, default=0, metavar="THREADS", help="the engine runs on the CPU only (for example bitnet.cpp): start it with -ngl 0 and this many threads, and put the CPU model (not a GPU) in the report")
    ap.add_argument("--quantization", default="", help="quantization of the model for the report, for example Q1_0 (default: found in the file name; required with --attach)")
    ap.add_argument("--engine-name", default="", help="inference engine for the report, for example \"llama.cpp (PrismML build)\" (default llama.cpp; required with --attach, for example vLLM)")
    ap.add_argument("--model-name", default="", help="name of the model for the report, for example Bonsai-8B-Q1_0 (default: the file name; with --attach: the --request-model)")
    ap.add_argument("--out", default="", help="also write the whole result as one JSON file (for docs/benchmarks/README.md, section Send your result)")
    ap.add_argument("--shared-prefix", action="store_true", help="each client keeps one chunk and only changes the question (prompt cache on, like local_checklist); without it every request has a new chunk and the prompt cache is off (with --attach: only the prompts change, the engine's caching is its own)")
    g = ap.add_argument_group("attach mode (an engine you started yourself: vLLM, SGLang, TensorRT-LLM, any OpenAI-compatible server)")
    g.add_argument("--attach", default="", metavar="BASE_URL", help="base URL of the running server, for example http://127.0.0.1:8000. Nothing is started or stopped. The address is NOT copied into the report")
    g.add_argument("--request-model", default="", help="the model name the server expects in the request (required with --attach)")
    g.add_argument("--api-key-file", default="", help="file with the Bearer key, read when the script runs, never printed or written to the report")
    g.add_argument("--engine-version", default="", help="engine version, free text, for the report (for example 0.11.0)")
    g.add_argument("--settings", default="", help="the engine's own concurrency settings as you ran it, copied into the report (for example \"max-num-seqs 32\"). Start the engine with prefix caching OFF for comparable numbers")
    g.add_argument("--engine-pid", "--vram-pid", dest="vram_pid", type=int, default=0, help="PID of the engine process: its GPU memory (and its child processes') is read from nvidia-smi and its RAM from /proc; without it the report has no VRAM and no RAM (--vram-pid is the old name)")
    a = ap.parse_args()
    text = load_text(a.root)
    if a.attach:
        report = attach_main(a, text)
    else:
        if not (a.engine and a.model):
            ap.error("--engine and --model are required (or use --attach to test a server that is already running)")
        for opt, v in (("--request-model", a.request_model), ("--api-key-file", a.api_key_file), ("--engine-version", a.engine_version),
                       ("--settings", a.settings), ("--engine-pid", a.vram_pid)):
            if v:
                ap.error("%s needs --attach" % opt)
        report = bench_llama_server(a, text)
    if a.out:
        with open(a.out, "w") as f:
            json.dump(report, f, indent=2)
            f.write("\n")
        print("wrote " + a.out + " (GPU, memory, driver, engine version, model name and the numbers: no host name, user name or path)")


def bench_llama_server(a, text):
    """The default mode: start our own llama-server once per slot count and test it."""
    url = "http://127.0.0.1:%d/v1/chat/completions" % a.port
    engine_dir = os.path.dirname(os.path.abspath(a.engine))
    report = {"format": 1, "hardware": hardware(a.engine, a.run_as, cpu_threads=a.cpu), "model": a.model_name or os.path.splitext(os.path.basename(a.model))[0], "quantization": a.quantization or guess_quant(a.model),
              "engine": a.engine_name or "llama.cpp", "mode": a.mode,
              "shared_prefix": a.shared_prefix, "runs": []}
    for slots in [int(x) for x in (a.slots or "1,2,4").split(",")]:
        env_part = ["env", "LD_LIBRARY_PATH=%s:/usr/local/cuda/lib64" % engine_dir] + ([] if a.cpu else ["CUDA_VISIBLE_DEVICES=0"])
        cmd = (["sudo", "-n", "-u", a.run_as] + env_part if a.run_as else []) + [a.engine, "-m", a.model, "--host", "127.0.0.1", "--port", str(a.port),
               "-c", str(8192 * slots), "-np", str(slots), "-ngl", "0" if a.cpu else "99", "-t", str(a.cpu or 4), "--jinja", "--no-webui"]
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
            request(url, text[:a.chunk_chars] + "\nWarm up. Answer in one line.", 8, cache_prompt=False)
            ram = lambda: ram_of_pid(proc.pid)   # our own child (the engine, or `sudo` with the engine below it)
            result = {"slots": slots, "mode": a.mode, "shared_prefix": a.shared_prefix, "context_per_slot": 8192,
                      "vram_mib_after_warmup": vram_of_port(a.port), **ram_after_warmup(ram)}
            sweep({"url": url, "model": "bench", "key": "", "cache": True}, text, a, result, lambda: vram_of_port(a.port), ram)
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
    return report


if __name__ == "__main__":
    main()
