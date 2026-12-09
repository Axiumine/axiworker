# The tests

Two tests, run by `dispatcher/tools/slot_bench.py` against its own `llama-server` on a spare port (never the dispatcher's or the model's own). Each is repeated with 1 to 4 slots (`llama-server -np N`, context 8,192 tokens per slot) and 1 to 8 clients at once, every client with one request in flight at a time.

| Test | `--mode` | What a request is | Like |
|---|---|---|---|
| Yes/no checks | `yesno` | a chunk of text (about 2,400 tokens) and one yes/no question; `max_tokens` 4 | `local_checklist`, `local_classify` |
| Long answers | `summary` | a chunk of text (about 2,400 tokens) and "Summarize the text above in about 150 words."; `max_tokens` 300, answers about 160 tokens | `local_summarize` |

## Method

- **Prompts:** chunks of this repository's text files. Every request has a chunk no other request of the whole benchmark has, drawn from a seeded generator, so every run sends the very same prompts and the numbers of two machines can be compared.
- **Cache:** the engine's prompt cache is off (`cache_prompt` false) unless you pass `--shared-prefix`, so no run is faster because an earlier one warmed the cache.
- **Numbers:** requests per second over the whole run, p50 and p95 latency, answer tokens per second, and the GPU memory of the engine (VRAM, from `nvidia-smi`).
- **One run per setting.** Differences of a few percent are noise.

## How to read the tables

- **Requests/s flat across slots:** the work is prefill (reading the prompt), which already keeps the GPU busy, so more slots only share it. This is the yes/no case.
- **Requests/s rising with slots:** part of each request is decoding (writing the answer), which uses little of the GPU, so slots can decode together. This is the long-answer case, and the gain is limited because every request still has to read its prompt first.
- **p95 rising with slots:** requests wait for each other inside the engine instead of in the dispatcher's fair queue.
- **VRAM:** each slot costs its context (the KV cache); the weights and buffers are paid once.

## Inference engines

The tables carry the engine as a column. The script starts `llama-server` (llama.cpp, any build; the 1-bit and ternary models used here need the PrismML build). Other engines work differently (vLLM, SGLang and TensorRT-LLM batch requests continuously and have no fixed slot count), so their results would answer another question; the script does not start them yet. If you run another engine, say so in the issue and send the numbers from your own load tool.

## History: runs that were wrong and were removed

A first version of the script used the same prompts in several runs. The engine's prompt cache then made later runs faster, and more slots held more cached prompts, which showed a gain for slots that was not there (up to +37% for summaries, up to 4.4 requests/s for yes/no checks). The script now sends unique prompts and turns the cache off; the tables in the pages hold only the clean numbers. `dispatcher/tests/test_slot_bench.py` checks that no prompt repeats within a benchmark.

## Check the script

- `dispatcher/tests/test_slot_bench.py` runs everywhere, with no GPU: the script end to end against a fake engine (exact counts, the same prompts in every run, no prompt repeated, cache off, slots limiting the requests, the VRAM reading, a report with nothing about the machine in it).
- `dispatcher/tests/test_slot_bench_gpu.py` runs on a real GPU, with a real engine and model, and is skipped unless you set `SLOT_BENCH_ENGINE` and `SLOT_BENCH_MODEL` (and `SLOT_BENCH_RUN_AS` when the engine files belong to another user). It checks what only a real engine can show: answers come back and are counted, the engine really sits on the GPU, a second slot costs memory, the report is complete. About two minutes; it asserts no speeds.
- `dispatcher/tests/test_bench_page.py` checks that the pages in this folder are exactly what `dispatcher/tools/bench_page.py` generates from the data files.
