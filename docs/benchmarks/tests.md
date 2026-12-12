# The tests

Two tests, run by `dispatcher/tools/slot_bench.py` against its own `llama-server` on a spare port (never the dispatcher's or the model's own). Each is repeated with 1 to 4 slots (`llama-server -np N`, context 8,192 tokens per slot) and 1 to 8 clients at once, every client with one request in flight at a time.

| Test | `--mode` | What a request is | Like |
|---|---|---|---|
| Yes/no checks | `yesno` | a chunk of text (about 2,400 tokens) and one yes/no question; `max_tokens` 4 | `local_checklist`, `local_classify` |
| Long answers | `summary` | a chunk of text (about 2,400 tokens) and "Summarize the text above in about 150 words."; `max_tokens` 300, answers about 160 tokens | `local_summarize` |

A third test measures how good the answers are, not how fast: `dispatcher/tools/quality_bench.py`, with its own items and scores. It is described in [scoring.md](scoring.md), and its results are the "Quality" section of each model page.

## Method

- **Prompts:** chunks of this repository's text files. Every request has a chunk no other request of the whole benchmark has, drawn from a seeded generator, so every run sends the very same prompts and the numbers of two machines can be compared.
- **Cache:** the engine's prompt cache is off (`cache_prompt` false) unless you pass `--shared-prefix`, so no run is faster because an earlier one warmed the cache.
- **Numbers:** requests per second over the whole run, p50 and p95 latency, answer tokens per second, and the memory of the engine: the GPU memory (VRAM, from `nvidia-smi`) and the system memory (RAM, from `/proc`).
- **One run per setting.** Differences of a few percent are noise.

## How to read the tables

- **Requests/s flat across slots:** the work is prefill (reading the prompt), which already keeps the GPU busy, so more slots only share it. This is the yes/no case.
- **Requests/s rising with slots:** part of each request is decoding (writing the answer), which uses little of the GPU, so slots can decode together. This is the long-answer case, and the gain is limited because every request still has to read its prompt first.
- **p95 rising with slots:** requests wait for each other inside the engine instead of in the dispatcher's fair queue.
- **VRAM:** each slot costs its context (the KV cache); the weights and buffers are paid once.
- **RAM:** the system memory the engine itself uses, not the memory of the machine. A GPU run holds the weights in VRAM, so its RAM is small (the runtime, the buffers, the weights while they load); a CPU run holds the weights and the KV cache in RAM. It is the resident memory (`VmRSS`) of the engine process and its children after the warm-up request; "not file cache" is the part that is not backed by a file (`RssAnon`), the part that needs real RAM. The workers of vLLM and SGLang share pages, which this sum can count twice. A CPU chapter also names the machine's total RAM ("60 GiB RAM"), which is the machine and not the engine. Results measured before the RAM was added (the page has a VRAM table and no RAM column) have no engine RAM.

## Inference engines

The tables carry the engine as a column. By default the script starts `llama-server` (llama.cpp, any build; the 1-bit and ternary models used here need the PrismML build) once per slot count. Other engines (vLLM, SGLang, TensorRT-LLM, any server that speaks the OpenAI chat-completions API) batch requests continuously and have no fixed slot count, so they are tested in **attach mode**: you start the engine yourself and the script only sends the load.

**Status: run on a real vLLM 0.35.0, a real SGLang 1.0.0 and a real TensorRT-LLM 1.3.0** (RTX PRO 4000 Blackwell, driver 620, CUDA 13.5, 2026-12-09 and 2026-12-11, Qwen3-4B-Instruct-2507 in BF16; results in [qwen3-4b-instruct-2507](qwen3-4b-instruct-2507/)). Flags that worked: vLLM `--disable-prefix-caching`, `--max-num-seqs`, `--gpu-memory-utilization`; SGLang `--disable-radix-cache`, `--max-running-requests`, `--mem-fraction-static`, `--enable-metrics`. On Blackwell SGLang compiles flashinfer kernels at the first start: put the system CUDA toolkit first (`CUDA_HOME=/usr/local/cuda` and its `bin` first in `PATH`), otherwise the pip `nvcc` and the pip headers differ and the build stops with "CUDA compiler and CUDA toolkit headers are incompatible". Attach mode is also tested against a fake OpenAI-compatible server (`dispatcher/tests/test_slot_bench.py`) and by an opt-in live test (`dispatcher/tests/test_slot_bench_attach_live.py`).

What attach mode measures: the same load as the default mode (unique deterministic prompts from `--root`, `--mode yesno` or `summary`, `--clients` sweep, requests/s, p50 and p95 latency, answer tokens/s), sent to `POST /v1/chat/completions`. What it does not:

- **No slot count.** The engine decides its own concurrency; the page shows one column, "engine default", and the `--settings` text you gave (for example `max-num-seqs 32`).
- **Engine-side caching differs.** The `cache_prompt` field is llama.cpp specific and is not sent. The report says `"prompt_cache": "engine default"`. Start the engine with prefix caching OFF, or its numbers are not comparable with the llama.cpp ones (the prompts never repeat, but the engine's own cache policy still decides what it keeps).
- **No per-engine tuning.** One request at a time per client, temperature 0, no engine-specific options. A tuned engine may be faster.
- **VRAM and RAM** only with `--engine-pid` (the engine process and its children: the VRAM from `nvidia-smi`, the RAM from `/proc`; `--vram-pid` is the old name); otherwise the page says "not measured". Inside a container the PIDs differ: give the PID the host sees (for Docker, `docker inspect -f '{{.State.Pid}}' NAME`).
- It is the engine's own batching versus llama.cpp slots: compare throughput at the same client count, not "slots".

Flags to start the engine for comparable numbers, checked in the official documentation (the names change between versions: check `--help` of your version first):

- **vLLM:** the prefix caching page <https://docs.vllm.ai/en/latest/features/automatic_prefix_caching.html> names `--enable-prefix-caching` and says to use `--no-enable-prefix-caching` to run without it; the engine arguments page <https://docs.vllm.ai/en/latest/configuration/engine_args.html> lists `--enable-prefix-caching, --disable-prefix-caching` and `--max-num-seqs` ("Maximum number of sequences to be processed in a single iteration"). Neither page states the default, so set the flag explicitly. Which of the two off-forms your version accepts we could not verify.
- **SGLang:** `--disable-radix-cache` ("Disable RadixAttention for prefix caching") and `--max-running-requests` ("The maximum number of running requests"), from <https://docs.sglang.io/advanced_features/server_arguments.html>.
- **TensorRT-LLM:** in the file you give to `--extra_llm_api_options`, set `kv_cache_config:` with `enable_block_reuse: false` (checked on a live 1.3.0), and say it in `--settings`. Give `--max_seq_len 8192` or more: the summary prompts reach about 4,100 tokens and a smaller limit answers 400.

The attach command line (the address is never copied into the report; `--api-key-file` is read when the script runs and never printed):

```
python3 -I dispatcher/tools/slot_bench.py --attach http://127.0.0.1:8000 --request-model NAME_THE_SERVER_EXPECTS \
  --engine-name vLLM --engine-version 0.x.y --settings "max-num-seqs 32, prefix caching off" \
  --model-name MODEL --quantization Q4_K_M --root . --mode yesno --clients 1,2,3,4,5,6,7,8 --per 6 \
  [--api-key-file key.txt] [--engine-pid PID] --out result-yesno.json
```

`--engine`, `--model`, `--slots` and `--run-as` do not work with `--attach`. Put the engine's own settings in `--settings`: they are printed on the page.

## History: runs that were wrong and were removed

A first version of the script used the same prompts in several runs. The engine's prompt cache then made later runs faster, and more slots held more cached prompts, which showed a gain for slots that was not there (up to +37% for summaries, up to 4.4 requests/s for yes/no checks). The script now sends unique prompts and turns the cache off; the tables in the pages hold only the clean numbers. `dispatcher/tests/test_slot_bench.py` checks that no prompt repeats within a benchmark.

## Check the script

- `dispatcher/tests/test_slot_bench.py` runs everywhere, with no GPU: the script end to end against a fake engine (exact counts, the same prompts in every run, no prompt repeated, cache off, slots limiting the requests, the VRAM reading, a report with nothing about the machine in it).
- `dispatcher/tests/test_slot_bench_gpu.py` runs on a real GPU, with a real engine and model, and is skipped unless you set `SLOT_BENCH_ENGINE` and `SLOT_BENCH_MODEL` (and `SLOT_BENCH_RUN_AS` when the engine files belong to another user). It checks what only a real engine can show: answers come back and are counted, the engine really sits on the GPU, a second slot costs memory, the report is complete. About two minutes; it asserts no speeds.
- `dispatcher/tests/test_slot_bench.py` also covers attach mode with a fake OpenAI-compatible server (no process started, `slots` null, the Bearer key sent and never printed, no address, key or path in the report, unique and repeatable prompts).
- `dispatcher/tests/test_slot_bench_attach_live.py` is the opt-in test against a real engine you started: set `SLOT_BENCH_ATTACH_URL` and `SLOT_BENCH_ATTACH_MODEL` (and `SLOT_BENCH_ATTACH_KEY_FILE`). Answers come back, tokens are counted, the report is complete; no speeds are asserted.
- `dispatcher/tests/test_bench_page.py` checks that the pages in this folder are exactly what `dispatcher/tools/bench_page.py` generates from the data files, and renders attach results (one "engine default" column, the settings text, VRAM "not measured") and quality reports (a quality section beside the speed tables, a chapter of its own when there is no speed run).
- `dispatcher/tests/test_quality_bench.py` checks the quality test with no GPU: the answers are read as the real client reads them (the same raw answers go through `mcp/lib/lwlib.cjs` when `node` is installed) and the prompts are the client's, every score on hand-made answers, the script end to end against a fake OpenAI-compatible server and a fake `llama-server`, a report with no address, key, path or model text, that dataset v1 is complete and unchanged and still gets the same scores for the same answers, and that dataset v2 meets its minimums (enough questions of both answers, 15 items or more for every label, no item twice, every request within 4,096 tokens) and is unchanged. Run it alone with `python3 -I -m unittest discover -s dispatcher/tests -p test_quality_bench.py`.
