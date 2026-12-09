# Benchmark: how many slots for long answers (summaries)?

**Question.** For work with long answers, such as `local_summarize`, does a second or fourth slot serve more requests per second?

**Answer (one GPU, one model): somewhat.** With 4 slots the throughput was 18% higher with 8 clients and 36% higher with 4 clients. With one client there is no gain. Each slot gets its own context, so a slot has only a share of the memory.

## Setup

| | |
|---|---|
| Date | 2026-12-09 |
| GPU | NVIDIA RTX PRO 4000 Blackwell, 24 GB, driver 620.70 |
| Engine | llama.cpp b12303 (PrismML build), all layers on the GPU |
| Model | Bonsai-8B Q1_0 |
| Test server | a second `llama-server` on a spare port, context 8,192 tokens per slot, never the dispatcher's own |
| Load | 8 clients (4 requests each), 4 clients (4 each), 1 client (6) |
| Prompt | a chunk of this repository's text files, about 2,400 tokens, then "Summarize the text above in about 150 words."; `max_tokens` 300, temperature 0; the answers were about 160 tokens |

## Results

| Clients | Slots | Requests/s | Answer tokens/s (all clients) | p50 | p95 |
|---|---|---|---|---|---|
| 8 | 1 | 0.89 | 144 | 8.74 s | 9.56 s |
| 8 | 2 | 0.95 | 152 | 8.41 s | 8.82 s |
| 8 | 4 | 1.05 | 168 | 7.51 s | 8.61 s |
| 4 | 1 | 0.99 | 164 | 3.99 s | 4.77 s |
| 4 | 2 | 1.17 | 199 | 2.80 s | 4.53 s |
| 4 | 4 | 1.35 | 224 | 2.32 s | 4.98 s |
| 1 | 1 | 1.12 | 177 | 0.88 s | 1.09 s |
| 1 | 2 | 1.10 | 172 | 0.89 s | 1.05 s |
| 1 | 4 | 1.08 | 167 | 0.96 s | 1.10 s |

Raw numbers: [`data/rtx-pro-4000-blackwell-summary.json`](data/rtx-pro-4000-blackwell-summary.json).

## Reading

- A summary spends part of its time **decoding** (writing about 160 tokens), and a decode step uses little of the GPU, so several slots can decode together. That is where the gain comes from.
- The gain is limited because every request still has to read about 2,400 tokens first, and prefill does not gain from more slots (see [the yes/no benchmark](slots-yes-no.md)).
- With one client, or when one request is enough to keep the queue short, a second slot changes nothing.
- The model's own decode speed with one request at a time is 325 tok/s (see `docs/runbook.md`). The "answer tokens/s" above is lower because it counts the whole time, prefill included.

## What it means for Axiworker

The dispatcher sends one request at a time to the model, and the installer starts `llama-server` with `-np 1`. For checklists and classes (prefill-bound) that is right. For summaries, parallel slots could raise throughput by roughly 18 to 36% on this GPU, at the price of a smaller context per slot and a per-slot speed in the metrics. This is a possible option (a `MODEL_PARALLEL` key and a per-queue in-flight limit); it is not built yet.

## Limits of this test

One GPU, one model, one engine build, **one run per setting**: differences of a few percent are noise, and the 8-client gain (18%) is closer to that than the 4-client one (36%). The prompts are text of this repository, not of your agent. Send [your result](README.md#send-your-result) to compare.

## Reproduce

```
python3 -I dispatcher/tools/slot_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --root . \
  --mode summary --slots 1,2,4 --clients 8,4,1 --per 4 --out result-summary.json
```

The script is tested without a GPU (`dispatcher/tests/test_slot_bench.py`).
