# Benchmark: how many slots for long answers (summaries)?

**Question.** For work with long answers, such as `local_summarize`, does a second, third or fourth slot serve more requests per second?

**Answer (one GPU, one model): a little.** With 3 or 4 slots the throughput is about 17 to 29% higher than with 1 slot once 3 or more clients send work; 2 slots give about 11 to 18%. With 1 or 2 clients there is no gain. Three slots get most of the gain; the fourth adds little.

## Setup

| | |
|---|---|
| Date | 2026-12-09 |
| GPU | NVIDIA RTX PRO 4000 Blackwell, 24 GB, driver 620.70 |
| Engine | llama.cpp b12303 (PrismML build), all layers on the GPU |
| Model | Bonsai-8B Q1_0 |
| Test server | a second `llama-server` on a spare port, context 8,192 tokens per slot, never the dispatcher's own |
| Load | 1 to 8 clients at once, 4 requests each, one request in flight per client |
| Prompt | a chunk of this repository's text files, about 2,400 tokens, then "Summarize the text above in about 150 words."; `max_tokens` 300, temperature 0; the answers were about 160 tokens |
| Cache | every request has a chunk no other request has, and the engine's prompt cache is off (`cache_prompt` false) |

## Results

Requests per second (higher is better):

| Clients | 1 slot | 2 slots | 3 slots | 4 slots |
|---|---|---|---|---|
| 1 | 0.87 | 0.84 | 0.83 | 0.84 |
| 2 | 0.84 | 0.94 | 0.90 | 0.85 |
| 3 | 0.83 | 0.95 | 1.01 | 0.97 |
| 4 | 0.84 | 0.93 | 1.00 | 1.03 |
| 5 | 0.77 | 0.91 | 0.97 | 0.99 |
| 6 | 0.80 | 0.90 | 0.98 | 1.00 |
| 7 | 0.84 | 0.98 | 1.02 | 1.04 |
| 8 | 0.84 | 0.94 | 1.00 | 1.03 |

Answer tokens per second, all clients together:

| Clients | 1 slot | 2 slots | 3 slots | 4 slots |
|---|---|---|---|---|
| 1 | 141 | 136 | 136 | 137 |
| 2 | 135 | 151 | 144 | 138 |
| 3 | 142 | 158 | 170 | 164 |
| 4 | 135 | 155 | 162 | 167 |
| 5 | 128 | 150 | 163 | 165 |
| 6 | 137 | 158 | 172 | 178 |
| 7 | 131 | 154 | 159 | 162 |
| 8 | 133 | 151 | 162 | 165 |

p95 latency, the slowest 5% of requests (lower is better):

| Clients | 1 slot | 2 slots | 3 slots | 4 slots |
|---|---|---|---|---|
| 1 | 1.2 s | 1.2 s | 1.2 s | 1.2 s |
| 2 | 2.5 s | 2.8 s | 2.9 s | 2.7 s |
| 3 | 3.8 s | 3.5 s | 4.1 s | 4.0 s |
| 4 | 4.9 s | 4.8 s | 6.2 s | 5.7 s |
| 5 | 7.4 s | 6.4 s | 6.6 s | 7.2 s |
| 6 | 8.6 s | 7.4 s | 6.6 s | 6.7 s |
| 7 | 8.6 s | 8.1 s | 8.0 s | 8.0 s |
| 8 | 9.8 s | 9.0 s | 9.6 s | 8.7 s |

Raw numbers: [`data/rtx-pro-4000-blackwell-summary.json`](data/rtx-pro-4000-blackwell-summary.json).

## Reading

- A summary spends part of its time **decoding** (writing about 160 tokens), and a decode step uses little of the GPU, so several slots can decode together. That is where the gain comes from.
- The gain is limited because every request still has to read about 2,400 tokens first, and prefill does not gain from more slots (see [the yes/no benchmark](slots-yes-no.md)).
- With one client, or two, a second slot changes nothing: there is nothing to run next to the first request.
- The model's own decode speed with one request at a time is 325 tok/s (see `docs/runbook.md`). The "answer tokens/s" above is lower because it counts the whole time, prefill included.

## What it means for Axiworker

`MODEL_PARALLEL` in `axiworker.conf` sets the number of slots (`llama-server -np`) and the number of requests the dispatcher keeps in the model; the default is 1. On this GPU a summary-heavy load gains about 20% at 3 slots; a load of checklists and classes gains nothing and gets a slower tail. With more than 1 slot each slot has its own context (`MODEL_CONTEXT`) and the dispatcher no longer holds a slot for one session's burst (the burst reuses the prompt cache of one slot). Keep 1 unless your work is mostly long answers.

## GPU memory (VRAM) per slot count

Measured with `nvidia-smi` on the test server (Bonsai-8B Q1_0, context 8,192 tokens per slot, all layers on the GPU), after the warm-up request and again after the load (the peak was within 10 MiB):

| Slots | VRAM of the engine | Per extra slot |
|---|---|---|
| 1 | 2,542 MiB | |
| 2 | 3,694 MiB | +1,152 MiB |
| 3 | 4,846 MiB | +1,152 MiB |
| 4 | 5,998 MiB | +1,152 MiB |

Each slot costs about 1.15 GB for its 8,192-token context (the KV cache); the weights and buffers cost about 1.4 GB once. With the dispatcher's `MODEL_CONTEXT` of 16,384 per slot the per-slot cost is about twice that. Raw numbers: [`data/rtx-pro-4000-blackwell-vram.json`](data/rtx-pro-4000-blackwell-vram.json).

## An earlier run that looked different, and why it was wrong

A first version of the script reused the same prompts in several runs, so the engine's prompt cache made later runs faster, more so with more slots (it showed up to +37%). The script now sends unique prompts and turns the cache off; this page holds only the clean numbers.

## Limits of this test

One GPU, one model, one engine build, **one run per setting**: differences of a few percent are noise. The prompts are text of this repository, not of your agent. Send [your result](README.md#send-your-result) to compare.

## Reproduce

```
python3 -I dispatcher/tools/slot_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --root . \
  --mode summary --slots 1,2,3,4 --clients 1,2,3,4,5,6,7,8 --per 4 --out result-summary.json
```

The script has two tests: `dispatcher/tests/test_slot_bench.py` runs everywhere (a fake engine, exact numbers), and `dispatcher/tests/test_slot_bench_gpu.py` runs on a real GPU when you set `SLOT_BENCH_ENGINE` and `SLOT_BENCH_MODEL` (see "Check the script" in the [index](README.md)).
