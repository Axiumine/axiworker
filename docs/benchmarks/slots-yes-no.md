# Benchmark: how many slots for yes/no checks?

**Question.** Does a second, third or fourth slot (`llama-server -np 2`, `-np 3`, `-np 4`) serve more yes/no checks per second than one slot?

**Answer (one GPU, one model): no.** Throughput is the same, about 1.8 requests/s, with 1 to 4 slots and with 1 to 8 clients. More slots only make the slowest requests slower: with 8 clients p95 goes from 4.8 s (1 slot) to 6.5 s (4 slots).

## Setup

| | |
|---|---|
| Date | 2026-12-09 |
| GPU | NVIDIA RTX PRO 4000 Blackwell, 24 GB, driver 620.70 |
| Engine | llama.cpp b12303 (PrismML build), all layers on the GPU |
| Model | Bonsai-8B Q1_0 |
| Test server | a second `llama-server` on a spare port, context 8,192 tokens per slot, never the dispatcher's own |
| Load | 1 to 8 clients at once, 6 requests each, one request in flight per client |
| Prompt | a chunk of this repository's text files, about 2,400 tokens, then one yes/no question; `max_tokens` 4, temperature 0 |
| Cache | every request has a chunk no other request has, and the engine's prompt cache is off (`cache_prompt` false), so no run can be faster because an earlier one warmed the cache |

## Results

Requests per second (higher is better):

| Clients | 1 slot | 2 slots | 3 slots | 4 slots |
|---|---|---|---|---|
| 1 | 1.78 | 1.77 | 1.77 | 1.78 |
| 2 | 1.84 | 1.78 | 1.80 | 1.79 |
| 3 | 1.80 | 1.75 | 1.73 | 1.72 |
| 4 | 1.77 | 1.76 | 1.74 | 1.73 |
| 5 | 1.80 | 1.78 | 1.76 | 1.81 |
| 6 | 1.82 | 1.78 | 1.85 | 1.79 |
| 7 | 1.79 | 1.76 | 1.81 | 1.79 |
| 8 | 1.80 | 1.78 | 1.77 | 1.79 |

p95 latency, the slowest 5% of requests (lower is better):

| Clients | 1 slot | 2 slots | 3 slots | 4 slots |
|---|---|---|---|---|
| 1 | 0.6 s | 0.6 s | 0.6 s | 0.6 s |
| 2 | 1.2 s | 1.2 s | 1.3 s | 1.2 s |
| 3 | 1.7 s | 2.7 s | 2.2 s | 2.3 s |
| 4 | 2.4 s | 2.5 s | 2.9 s | 3.1 s |
| 5 | 2.9 s | 3.2 s | 4.1 s | 5.1 s |
| 6 | 3.4 s | 3.9 s | 4.2 s | 4.8 s |
| 7 | 4.0 s | 4.5 s | 4.9 s | 5.6 s |
| 8 | 4.8 s | 5.2 s | 5.4 s | 6.5 s |

Raw numbers: [`data/rtx-pro-4000-blackwell-yesno.json`](data/rtx-pro-4000-blackwell-yesno.json).

## Reading

- The work is **prefill**: reading about 2,400 tokens takes almost all of each request, the answer is 4 tokens. Prefill already keeps the GPU busy, so extra slots only share it. Throughput stays flat at about 1.8 requests/s.
- The wait grows with the number of clients (one request at a time per client, so with N clients a request waits for about N-1 others), whatever the slot count.
- More slots make the tail worse because requests wait for each other inside the engine instead of in the fair queue.

## An earlier run that looked different, and why it was wrong

A first version of the script used the same prompts in every run, so the engine's prompt cache made some runs faster (up to 4.4 requests/s with 4 clients) and more slots held more cached prompts. The script now sends unique prompts and turns the cache off; this page holds only the clean numbers. The test `dispatcher/tests/test_slot_bench.py` checks that no prompt repeats.

## Limits of this test

One GPU, one model, one engine build, **one run per setting**: differences of a few percent are noise. Other GPUs, models and prompt lengths may differ; that is what [your result](README.md#send-your-result) can show. A checklist that reuses one prompt for many questions (`--shared-prefix`, cache on) is a different case and is not measured here.

## Reproduce

```
python3 -I dispatcher/tools/slot_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --root . \
  --mode yesno --slots 1,2,3,4 --clients 1,2,3,4,5,6,7,8 --per 6 --out result-yesno.json
```

The script has two tests: `dispatcher/tests/test_slot_bench.py` runs everywhere (a fake engine, exact numbers), and `dispatcher/tests/test_slot_bench_gpu.py` runs on a real GPU when you set `SLOT_BENCH_ENGINE` and `SLOT_BENCH_MODEL` (see "Check the script" in the [index](README.md)).
