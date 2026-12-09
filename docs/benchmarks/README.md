# Benchmarks

Measured numbers about the local worker, each with its own page: what was asked, the setup, the table, how to read it and how to repeat it.
We want the same tests on other GPUs, so the numbers can be compared. See "Send your result" below.

| Benchmark | Question | Result on the reference machine |
|---|---|---|
| [Slots for yes/no checks](slots-yes-no.md) | Do 2 or 4 slots serve more checks per second? | No: 1.83, 1.80, 1.78 requests/s (1, 2, 4 slots) |
| [Slots for long answers](slots-long-answers.md) | Do 2 or 4 slots serve more summaries per second? | Somewhat: 0.99, 1.17, 1.35 requests/s with 4 clients (+36% at 4 slots) |

Reference machine: NVIDIA RTX PRO 4000 Blackwell (24 GB), llama.cpp b12303 (PrismML build), Bonsai-8B Q1_0.

## Results from other machines

| GPU (memory) | Engine | Model | Test | 1 slot | 2 slots | 4 slots | By |
|---|---|---|---|---|---|---|---|
| RTX PRO 4000 Blackwell (24 GB) | llama.cpp b12303 | Bonsai-8B Q1_0 | yes/no, 8 clients, requests/s | 1.83 | 1.80 | 1.78 | the maintainers |
| RTX PRO 4000 Blackwell (24 GB) | llama.cpp b12303 | Bonsai-8B Q1_0 | summaries, 4 clients, requests/s | 0.99 | 1.17 | 1.35 | the maintainers |
| RTX PRO 4000 Blackwell (24 GB) | llama.cpp b12303 | Bonsai-8B Q1_0 | summaries, 8 clients, requests/s | 0.89 | 0.95 | 1.05 | the maintainers |

The files behind the table are in [`data/`](data/). A row is added when a result passes the checks below.

## Send your result

You need an NVIDIA GPU, a built `llama-server` and a GGUF model. The script starts its own server on a spare port (default 8095), so your running worker is not touched. It takes a few minutes per test.

1. Get the repository and run the two tests (replace the paths):

   ```
   python3 -I dispatcher/tools/slot_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --root . \
     --mode yesno --slots 1,2,4 --clients 8,1 --per 6 --out result-yesno.json
   python3 -I dispatcher/tools/slot_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --root . \
     --mode summary --slots 1,2,4 --clients 8,4,1 --per 4 --out result-summary.json
   ```

   If the engine files belong to another user, add `--run-as thatuser` (the script then starts the engine through `sudo -n -u thatuser`).
2. Let the machine be quiet while it runs: no other GPU work, no benchmark on a shared card.
3. Open the JSON files and read them. They hold the GPU name and memory, the driver, the engine version line, the model file name and the numbers. They hold no host name, user name or path. Remove anything you do not want public.
4. Open an issue with the form [Benchmark result](../../issues/new?template=benchmark.yml) and paste the files.

**Thanks.** Contributors of accepted results are named in the README ("Benchmark credits") and in the "By" column above, with their GitHub user name if they agree. Say "no" in the form to stay out of the list.

What makes a result comparable: the same script version, the same test, the model and engine named in the issue, a quiet machine, and the numbers as the script wrote them. We do not edit the numbers; we may ask you to run again if a value looks off (for example a GPU that was also used by something else).

## Check the script without a GPU

`python3 -I -m unittest dispatcher/tests/test_slot_bench.py` runs the script end to end against a fake engine: exact counts of requests and tokens, the same prompts in every run, slots that limit the requests in the engine, and a report with nothing about the machine in it.
