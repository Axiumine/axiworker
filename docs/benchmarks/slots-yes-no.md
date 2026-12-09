# Benchmark: how many slots for yes/no checks?

**Question.** Does a second or fourth slot (`llama-server -np 2`, `-np 4`) serve more yes/no checks per second than one slot?

**Answer (one GPU, one model): no.** Throughput is the same with 1, 2 and 4 slots. With 4 slots the slowest requests (p95) are about 70% slower.

## Setup

| | |
|---|---|
| Date | 2026-12-09 |
| GPU | NVIDIA RTX PRO 4000 Blackwell, 24 GB, driver 620.70 |
| Engine | llama.cpp b12303 (PrismML build), all layers on the GPU |
| Model | Bonsai-8B Q1_0 |
| Test server | a second `llama-server` on a spare port, context 8,192 tokens per slot, never the dispatcher's own |
| Load | 8 clients at once, 6 requests each (48 in all) |
| Prompt | a chunk of this repository's text files, about 2,400 tokens, then one yes/no question; `max_tokens` 4, temperature 0 |
| Variant | "distinct": every request has a new chunk (no prompt cache). "same prefix": a client keeps its chunk and only changes the question (prompt cache hits, like `local_checklist`) |

## Results (8 clients)

| Slots | Distinct prompts: requests/s | p50 | p95 | Same prefix: requests/s | p50 | p95 |
|---|---|---|---|---|---|---|
| 1 | 1.83 | 4.35 s | 4.58 s | 4.89 | 1.00 s | 3.89 s |
| 2 | 1.80 | 4.40 s | 5.03 s | 4.88 | 1.02 s | 3.78 s |
| 4 | 1.78 | 4.00 s | 7.76 s | 4.87 | 1.08 s | 4.65 s |

One client alone: 1.91, 1.85 and 2.43 requests/s with 1, 2 and 4 slots. The 4-slot value is a single run and I cannot explain it; it is not used for any conclusion.

Raw numbers: [`data/rtx-pro-4000-blackwell-yesno.json`](data/rtx-pro-4000-blackwell-yesno.json).

## Reading

- The work is **prefill**: reading about 2,400 tokens takes almost all of each request, the answer is 4 tokens. Prefill already keeps the GPU busy, so extra slots only share it.
- The prompt cache gives the big gain (4.9 against 1.8 requests/s), and it works the same with any slot count.
- More slots make the tail worse (p95 7.76 s at 4 slots) because requests wait for each other inside the engine instead of in the fair queue.

## Limits of this test

One GPU, one model, one engine build, **one run per setting**: differences of a few percent are noise. Other GPUs, models and prompt lengths may differ; that is what [your result](README.md#send-your-result) can show.

## Reproduce

```
python3 -I dispatcher/tools/slot_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --root . \
  --mode yesno --slots 1,2,4 --clients 8,1 --per 6 --out result-yesno.json
```

Add `--shared-prefix` for the "same prefix" variant. The script is tested without a GPU (`dispatcher/tests/test_slot_bench.py`).
