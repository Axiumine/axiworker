# Benchmarks

Measured numbers about the local worker, each with its own page: what was asked, the setup, the table, how to read it and how to repeat it.
We want the same tests on other GPUs, so the numbers can be compared. See "Send your result" below.

| Benchmark | Question | Result on the reference machine |
|---|---|---|
| [Slots for yes/no checks](slots-yes-no.md) | Do 2, 3 or 4 slots serve more checks per second? | No: about 1.8 requests/s at every slot count, and a slower tail with more slots |
| [Slots for long answers](slots-long-answers.md) | Do 2, 3 or 4 slots serve more summaries per second? | A little: 0.84, 0.94, 1.00, 1.03 requests/s with 8 clients (+19 to 23% at 3 to 4 slots) |

Reference machine: NVIDIA RTX PRO 4000 Blackwell (24 GB), llama.cpp b12303 (PrismML build), Bonsai-8B Q1_0. The default is 1 slot (`MODEL_PARALLEL=1`).

## Results from other machines

| GPU (memory) | Engine | Model | Test (8 clients, requests/s) | 1 slot | 2 slots | 3 slots | 4 slots | By |
|---|---|---|---|---|---|---|---|---|
| RTX PRO 4000 Blackwell (24 GB) | llama.cpp b12303 | Bonsai-8B Q1_0 | yes/no checks | 1.80 | 1.78 | 1.77 | 1.79 | the maintainers |
| RTX PRO 4000 Blackwell (24 GB) | llama.cpp b12303 | Bonsai-8B Q1_0 | summaries | 0.84 | 0.94 | 1.00 | 1.03 | the maintainers |

The files behind the table are in [`data/`](data/). A row is added when a result passes the checks below.

## Send your result

You need an NVIDIA GPU, a built `llama-server` and a GGUF model. The script starts its own server on a spare port (default 8095), so your running worker is not touched. It takes about 10 minutes per test.

1. Get the repository and run the two tests (replace the paths):

   ```
   python3 -I dispatcher/tools/slot_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --root . \
     --mode yesno --slots 1,2,3,4 --clients 1,2,3,4,5,6,7,8 --per 6 --out result-yesno.json
   python3 -I dispatcher/tools/slot_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --root . \
     --mode summary --slots 1,2,3,4 --clients 1,2,3,4,5,6,7,8 --per 4 --out result-summary.json
   ```

   If the engine files belong to another user, add `--run-as thatuser` (the script then starts the engine through `sudo -n -u thatuser`).
2. Let the machine be quiet while it runs: no other GPU work, no benchmark on a shared card.
3. Open the JSON files and read them. They hold the GPU name and memory, the driver, the engine version line, the model file name and the numbers. They hold no host name, user name or path. Remove anything you do not want public.
4. Open an issue with the form [Benchmark result](../../issues/new?template=benchmark.yml) and paste the files.

**Thanks.** Contributors of accepted results are named in the README ("Benchmark credits") and in the "By" column above, with their GitHub user name if they agree. Say "no" in the form to stay out of the list.

What makes a result comparable: the same script version, the same test, the model and engine named in the issue, a quiet machine, and the numbers as the script wrote them. We do not edit the numbers; we may ask you to run again if a value looks off (for example a GPU that was also used by something else).

## Check the script

Two tests, both in `dispatcher/tests/`:

- `test_slot_bench.py` runs everywhere, with no GPU: it drives the script end to end against a fake engine. Exact counts of requests and tokens, the same prompts in every run, no prompt repeated within a run, the engine cache off, slots that limit the requests in the engine, the VRAM reading, and a report with nothing about the machine in it.
- `test_slot_bench_gpu.py` runs on a real GPU, with a real engine and model, and is skipped unless you point it at them. It checks what only a real engine can show: the answers come back and are counted, the engine really sits on the GPU, a second slot costs memory, and the report is complete. It takes about two minutes and does not assert speeds.

  ```
  SLOT_BENCH_ENGINE=/path/to/llama-server SLOT_BENCH_MODEL=/path/to/model.gguf [SLOT_BENCH_RUN_AS=user] \
    python3 -I -m unittest dispatcher/tests/test_slot_bench_gpu.py
  ```

  It passed on the reference machine (RTX PRO 4000 Blackwell, Bonsai-8B Q1_0, llama.cpp build 12303) on 2026-12-09.
