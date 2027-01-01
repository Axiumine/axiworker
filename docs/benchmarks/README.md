# Benchmarks

Measured numbers about the Axiworker. The tests, the method and how to read the tables are in [tests.md](tests.md); the results are one folder per model, one page per GPU, and in each page a chapter for every quantization and inference engine tested:

```
docs/benchmarks/<model>/<gpu>.md                          the page of one GPU
docs/benchmarks/<model>/data/<gpu>/<quant>/<engine>-*.json  the numbers behind it
```

How good the answers are (not only how fast) and why we score with our own tests: [scoring.md](scoring.md).

We want the same tests on other GPUs, models and quantizations, so the numbers can be compared. See "Send your result" below.

## Results

Requests per second with the most clients tested (higher is better). The default of Axiworker is 1 slot. Results on a GPU and results on a CPU are in separate tables, so a CPU number is never read next to a GPU number.

<!-- bench-table:start -->
GPU:

| Model | Quantization | Engine | GPU (memory) | Test, most clients, requests/s | 1 slot | 2 slots | 3 slots | 4 slots | engine default | Page |
|---|---|---|---|---|---|---|---|---|---|---|
| Bonsai-8B | Q1_0 | llama.cpp (PrismML build 12303) | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | yes/no checks, 8 clients | 1.80 | 1.78 | 1.77 | 1.79 | - | [page](bonsai-8b/rtx-pro-4000-blackwell.md#q1_0-llamacpp-prismml-build-12303) |
| Bonsai-8B | Q1_0 | llama.cpp (PrismML build 12303) | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | summaries, 8 clients | 0.84 | 0.94 | 1.00 | 1.03 | - | [page](bonsai-8b/rtx-pro-4000-blackwell.md#q1_0-llamacpp-prismml-build-12303) |
| Qwen3-4B-Instruct-2507 | BF16 | SGLang | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | yes/no checks, 8 clients | - | - | - | - | 3.85 | [page](qwen3-4b-instruct-2507/rtx-pro-4000-blackwell.md#bf16-sglang) |
| Qwen3-4B-Instruct-2507 | BF16 | SGLang | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | summaries, 8 clients | - | - | - | - | 0.54 | [page](qwen3-4b-instruct-2507/rtx-pro-4000-blackwell.md#bf16-sglang) |
| Qwen3-4B-Instruct-2507 | BF16 | TensorRT-LLM | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | yes/no checks, 8 clients | - | - | - | - | 3.65 | [page](qwen3-4b-instruct-2507/rtx-pro-4000-blackwell.md#bf16-tensorrt-llm) |
| Qwen3-4B-Instruct-2507 | BF16 | TensorRT-LLM | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | summaries, 8 clients | - | - | - | - | 1.22 | [page](qwen3-4b-instruct-2507/rtx-pro-4000-blackwell.md#bf16-tensorrt-llm) |
| Qwen3-4B-Instruct-2507 | BF16 | vLLM | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | yes/no checks, 8 clients | - | - | - | - | 3.93 | [page](qwen3-4b-instruct-2507/rtx-pro-4000-blackwell.md#bf16-vllm) |
| Qwen3-4B-Instruct-2507 | BF16 | vLLM | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | summaries, 8 clients | - | - | - | - | 1.31 | [page](qwen3-4b-instruct-2507/rtx-pro-4000-blackwell.md#bf16-vllm) |
| Qwen3-4B-Instruct-2507 | F16 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | yes/no checks, 8 clients | 2.26 | 2.42 | 2.37 | 2.32 | - | [page](qwen3-4b-instruct-2507/rtx-pro-4000-blackwell.md#f16-llamacpp-prismml-build-12335) |
| Qwen3-4B-Instruct-2507 | F16 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | summaries, 8 clients | 0.28 | 0.47 | 0.62 | 0.72 | - | [page](qwen3-4b-instruct-2507/rtx-pro-4000-blackwell.md#f16-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2-4B | PQ2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | yes/no checks, 8 clients | 2.50 | 2.39 | 2.39 | 2.15 | - | [page](ternary-bonsai-2-4b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2-4B | PQ2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | summaries, 8 clients | 0.73 | 0.95 | 1.06 | 1.12 | - | [page](ternary-bonsai-2-4b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2.5-27B | Q2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | yes/no checks, 8 clients | 0.49 | 0.47 | - | - | - | [page](ternary-bonsai-2-5-27b/rtx-pro-4000-blackwell.md#q2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2.5-27B | Q2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | summaries, 8 clients | 0.14 | 0.19 | - | - | - | [page](ternary-bonsai-2-5-27b/rtx-pro-4000-blackwell.md#q2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2-9B | PQ2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | yes/no checks, 8 clients | 1.76 | 1.69 | 1.69 | 1.66 | - | [page](ternary-bonsai-2-9b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2-9B | PQ2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | summaries, 8 clients | 0.45 | 0.65 | 0.74 | 0.79 | - | [page](ternary-bonsai-2-9b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-8B | PQ2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | yes/no checks, 8 clients | 1.59 | 1.63 | 1.72 | 1.74 | - | [page](ternary-bonsai-8b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-8B | PQ2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell (24467 MiB) | summaries, 8 clients | 0.56 | 0.76 | 0.90 | 0.97 | - | [page](ternary-bonsai-8b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335) |

CPU:

| Model | Quantization | Engine | CPU (RAM) | Test, most clients, requests/s | 1 slot | 2 slots | 3 slots | 4 slots | Page |
|---|---|---|---|---|---|---|---|---|---|
| BitNet-b1.58-2B-4T | I2_S | bitnet.cpp | AMD Ryzen 9 9950X3D 16-Core Processor (CPU, 8 threads) (60 GiB RAM) | yes/no checks, 8 clients | 0.36 | 0.35 | 0.35 | 0.35 | [page](bitnet-b1-58-2b-4t/amd-ryzen-9-9950x3d-cpu.md#i2_s-bitnetcpp) |
| BitNet-b1.58-2B-4T | I2_S | bitnet.cpp | AMD Ryzen 9 9950X3D 16-Core Processor (CPU, 8 threads) (60 GiB RAM) | summaries, 8 clients | 0.08 | 0.13 | 0.15 | 0.13 | [page](bitnet-b1-58-2b-4t/amd-ryzen-9-9950x3d-cpu.md#i2_s-bitnetcpp) |
<!-- bench-table:end -->

A "-" in a table is not a missing result: llama.cpp is measured per slot count (1 to 4 slots), while vLLM and SGLang decide their own concurrency, so their numbers are in the "engine default" column and the slot columns do not apply (and the other way round).

Models: [bonsai-8b](bonsai-8b/README.md), [ternary-bonsai-8b](ternary-bonsai-8b/README.md), [ternary-bonsai-2-4b](ternary-bonsai-2-4b/README.md), [ternary-bonsai-2-9b](ternary-bonsai-2-9b/README.md), [ternary-bonsai-2-5-27b](ternary-bonsai-2-5-27b/README.md), [qwen3-4b-instruct-2507](qwen3-4b-instruct-2507/README.md). A row is added when a result passes the checks below.

**Ternary-Bonsai and the engine build.** The ternary models load with the PrismML build 12335 (4B and 9B in PQ2_0, 27B in Q2_0). The build 12303 could not read them ("failed to read tensor data"), and the file `Ternary-Bonsai-8B-Q2_0.gguf` fails on both builds although it matches its published checksum; the 8B model was measured with its `PQ2_0` file. The 27B model was run with 1 and 2 slots and 1, 2, 4 and 8 clients, 3 requests per client, because of its size.

## Quality of the answers

How good the answers are, not how fast: recall and precision of `yes` on the checklist items, right labels, planted facts kept and invented names in summaries, and how often the model says "not found" when the text does not hold the answer. Scored by `dispatcher/tools/quality_bench.py` on its own dataset; what the columns mean is in [scoring.md](scoring.md). "Invented" is better when lower; every other column is better when higher.

There is a table for each version of the dataset (each one split into GPU and CPU), and the two versions are not comparable. **Dataset v2** is the larger one and the one to rank models with: every model is scored twice (the items in the order of the dataset, then reversed), the table shows the mean of the two runs, and the number after ± is half the distance between them. A score is still a share of a limited number of items: the page of a model gives the 95% interval of each score, and two models whose intervals overlap are not told apart ([scoring.md](scoring.md#how-much-of-a-difference-is-chance)). **Dataset v1** is small (one question is two points) and is kept for the record. The answers of both versions were written before any model saw an item. A person has reviewed the answers of v2 (2026-12-11); those of v1 still need that review, so read the v1 numbers as provisional.

<!-- quality-table:start -->
Dataset v2, GPU:

| Model | Quantization | Engine | GPU | Dataset | Recall of yes | Precision of yes | Right label | Facts kept | Invented | Said not found | Page |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Bonsai-8B | Q1_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell | v2 (mean of 2 runs) | 69.2% ±0.0 | 65.4% ±0.0 | 65.1% ±0.1 | 74.5% ±0.0 | 2.9% ±0.0 | 60.8% ±0.0 | [page](bonsai-8b/rtx-pro-4000-blackwell.md#q1_0-llamacpp-prismml-build-12335) |
| NVIDIA-Nemotron-3.5-Bolt-E4B-4GB | Q4_K_M | llama.cpp (build 4169), reasoning off | NVIDIA RTX PRO 4000 Blackwell | v2 (mean of 2 runs) | 71.3% ±0.7 | 93.2% ±0.2 | 1.0% ±0.0 | 85.7% ±0.0 | 0.9% ±0.0 | 86.1% ±0.0 | [page](nemotron-3-5-bolt-e4b-4gb/rtx-pro-4000-blackwell.md#q4_k_m-llamacpp-build-4169-reasoning-off) |
| Ornith-1.5-9B | Q5_K_M | llama.cpp (build 4169), reasoning off | NVIDIA RTX PRO 4000 Blackwell | v2 (mean of 2 runs) | 95.2% ±0.2 | 78.1% ±0.0 | 90.0% ±0.0 | 97.8% ±0.0 | 11.7% ±0.0 | 96.2% ±0.0 | [page](ornith-1-5-9b/rtx-pro-4000-blackwell.md#q5_k_m-llamacpp-build-4169-reasoning-off) |
| Qwen3-4B-Instruct-2507 | F16 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell | v2 (mean of 2 runs) | 83.5% ±0.2 | 76.7% ±0.0 | 82.4% ±0.1 | 85.7% ±0.0 | 8.8% ±0.0 | 84.8% ±0.0 | [page](qwen3-4b-instruct-2507/rtx-pro-4000-blackwell.md#f16-llamacpp-prismml-build-12335) |
| Qwen3.5-9B | Q5_K_M | llama.cpp (build 4169), reasoning off | NVIDIA RTX PRO 4000 Blackwell | v2 (mean of 2 runs) | 94.1% ±0.0 | 80.6% ±0.0 | 89.9% ±0.0 | 92.6% ±0.0 | 6.0% ±0.0 | 100.0% ±0.0 | [page](qwen3-5-9b/rtx-pro-4000-blackwell.md#q5_k_m-llamacpp-build-4169-reasoning-off) |
| Ternary-Bonsai-2-4B | PQ2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell | v2 (mean of 2 runs) | 50.0% ±0.2 | 96.5% ±0.0 | 0.0% ±0.0 | 0.0% ±0.0 | n/a | 0.0% ±0.0 | [page](ternary-bonsai-2-4b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2-4B | PQ2_0 | llama.cpp (PrismML build 12335), reasoning off | NVIDIA RTX PRO 4000 Blackwell | v2 (mean of 2 runs) | 81.5% ±0.4 | 76.9% ±0.1 | 74.1% ±0.0 | 81.0% ±0.0 | 9.2% ±0.0 | 91.1% ±0.0 | [page](ternary-bonsai-2-4b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335-reasoning-off) |
| Ternary-Bonsai-2.5-27B | Q2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell | v2 (mean of 2 runs) | 46.4% ±0.2 | 100.0% ±0.0 | 3.7% ±0.0 | 0.0% ±0.0 | n/a | 74.7% ±1.3 | [page](ternary-bonsai-2-5-27b/rtx-pro-4000-blackwell.md#q2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2.5-27B | Q2_0 | llama.cpp (PrismML build 12335), reasoning off | NVIDIA RTX PRO 4000 Blackwell | v2 (mean of 2 runs) | 98.6% ±0.0 | 96.5% ±0.0 | 95.8% ±0.0 | 94.8% ±0.0 | 9.2% ±0.0 | 100.0% ±0.0 | [page](ternary-bonsai-2-5-27b/rtx-pro-4000-blackwell.md#q2_0-llamacpp-prismml-build-12335-reasoning-off) |
| Ternary-Bonsai-2-9B | PQ2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell | v2 (mean of 2 runs) | 20.4% ±0.0 | 97.9% ±2.1 | 0.0% ±0.0 | 0.0% ±0.0 | n/a | 0.0% ±0.0 | [page](ternary-bonsai-2-9b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2-9B | PQ2_0 | llama.cpp (PrismML build 12335), reasoning off | NVIDIA RTX PRO 4000 Blackwell | v2 (mean of 2 runs) | 88.7% ±0.0 | 78.7% ±0.0 | 84.1% ±0.0 | 85.7% ±0.0 | 3.0% ±0.0 | 88.0% ±0.6 | [page](ternary-bonsai-2-9b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335-reasoning-off) |
| Ternary-Bonsai-8B | PQ2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell | v2 (mean of 2 runs) | 75.6% ±0.0 | 74.6% ±0.0 | 83.4% ±0.1 | 80.5% ±0.0 | 1.3% ±0.0 | 58.2% ±0.0 | [page](ternary-bonsai-8b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335) |
| ZAYA1.5-8B-Diffusion | BF16 | vLLM | NVIDIA RTX PRO 4000 Blackwell | v2 | 77.4% | 64.0% | 46.4% | 83.5% | 7.6% | 97.5% | [page](zaya1-5-8b-diffusion/rtx-pro-4000-blackwell.md#bf16-vllm) |
| ZAYA1.5-8B-Diffusion | FP8 | vLLM | NVIDIA RTX PRO 4000 Blackwell | v2 | 85.1% | 60.2% | 41.2% | 81.4% | 8.8% | 93.7% | [page](zaya1-5-8b-diffusion/rtx-pro-4000-blackwell.md#fp8-vllm) |

Dataset v2, CPU:

| Model | Quantization | Engine | CPU | Dataset | Recall of yes | Precision of yes | Right label | Facts kept | Invented | Said not found | Page |
|---|---|---|---|---|---|---|---|---|---|---|---|
| BitNet-b1.58-2B-4T | I2_S | bitnet.cpp | AMD Ryzen 9 9950X3D 16-Core Processor (CPU, 8 threads) | v2 (mean of 2 runs) | 53.4% ±1.4 | 35.1% ±0.6 | 19.6% ±0.0 | 6.1% ±0.0 | 80.7% ±0.0 | 12.7% ±1.3 | [page](bitnet-b1-58-2b-4t/amd-ryzen-9-9950x3d-cpu.md#i2_s-bitnetcpp) |
| BitNet-b1.58-2B-4T | I2_S | bitnet.cpp, chat template of the model card | AMD Ryzen 9 9950X3D 16-Core Processor (CPU, 8 threads) | v2 (mean of 2 runs) | 70.1% ±0.5 | 37.1% ±0.0 | 22.0% ±0.0 | 7.4% ±0.0 | 81.3% ±0.0 | 12.0% ±0.6 | [page](bitnet-b1-58-2b-4t/amd-ryzen-9-9950x3d-cpu.md#i2_s-bitnetcpp-chat-template-of-the-model-card) |

Dataset v1, GPU:

| Model | Quantization | Engine | GPU | Dataset | Recall of yes | Precision of yes | Right label | Facts kept | Invented | Said not found | Page |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Bonsai-8B | Q1_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell | v1 | 68.1% | 84.2% | 72.5% | 74.3% | 0.0% | 95.0% | [page](bonsai-8b/rtx-pro-4000-blackwell.md#q1_0-llamacpp-prismml-build-12335) |
| Qwen3-4B-Instruct-2507 | F16 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell | v1 | 72.3% | 94.4% | 80.0% | 97.3% | 4.4% | 100.0% | [page](qwen3-4b-instruct-2507/rtx-pro-4000-blackwell.md#f16-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2-4B | PQ2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell | v1 | 42.5% | 100.0% | 0.0% | 0.0% | n/a | 0.0% | [page](ternary-bonsai-2-4b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2-4B | PQ2_0 | llama.cpp (PrismML build 12335), reasoning off | NVIDIA RTX PRO 4000 Blackwell | v1 | 74.5% | 92.1% | 70.0% | 86.5% | 7.4% | 100.0% | [page](ternary-bonsai-2-4b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335-reasoning-off) |
| Ternary-Bonsai-2.5-27B | Q2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell | v1 | 48.9% | 100.0% | 0.0% | 18.9% | 13.3% | 80.0% | [page](ternary-bonsai-2-5-27b/rtx-pro-4000-blackwell.md#q2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2.5-27B | Q2_0 | llama.cpp (PrismML build 12335), reasoning off | NVIDIA RTX PRO 4000 Blackwell | v1 | 95.7% | 95.7% | 90.0% | 97.3% | 8.9% | 100.0% | [page](ternary-bonsai-2-5-27b/rtx-pro-4000-blackwell.md#q2_0-llamacpp-prismml-build-12335-reasoning-off) |
| Ternary-Bonsai-2-9B | PQ2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell | v1 | 34.0% | 100.0% | 0.0% | 0.0% | n/a | 0.0% | [page](ternary-bonsai-2-9b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335) |
| Ternary-Bonsai-2-9B | PQ2_0 | llama.cpp (PrismML build 12335), reasoning off | NVIDIA RTX PRO 4000 Blackwell | v1 | 85.1% | 87.0% | 80.0% | 87.8% | 3.5% | 100.0% | [page](ternary-bonsai-2-9b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335-reasoning-off) |
| Ternary-Bonsai-8B | PQ2_0 | llama.cpp (PrismML build 12335) | NVIDIA RTX PRO 4000 Blackwell | v1 | 76.6% | 100.0% | 75.0% | 91.9% | 3.2% | 95.0% | [page](ternary-bonsai-8b/rtx-pro-4000-blackwell.md#pq2_0-llamacpp-prismml-build-12335) |
| ZAYA1.5-8B-Diffusion | BF16 | vLLM | NVIDIA RTX PRO 4000 Blackwell | v1 | 66.0% | 73.7% | 42.5% | 89.2% | 5.2% | 100.0% | [page](zaya1-5-8b-diffusion/rtx-pro-4000-blackwell.md#bf16-vllm) |
| ZAYA1.5-8B-Diffusion | BF16 | vLLM (no drafter) | NVIDIA RTX PRO 4000 Blackwell | v1 | 68.1% | 72.5% | 45.0% | 90.5% | 9.4% | 100.0% | [page](zaya1-5-8b-diffusion/rtx-pro-4000-blackwell.md#bf16-vllm-no-drafter) |
| ZAYA1.5-8B-Diffusion | FP8 | vLLM | NVIDIA RTX PRO 4000 Blackwell | v1 | 76.6% | 67.4% | 47.5% | 91.9% | 10.1% | 100.0% | [page](zaya1-5-8b-diffusion/rtx-pro-4000-blackwell.md#fp8-vllm) |

Dataset v1, CPU:

| Model | Quantization | Engine | CPU | Dataset | Recall of yes | Precision of yes | Right label | Facts kept | Invented | Said not found | Page |
|---|---|---|---|---|---|---|---|---|---|---|---|
| BitNet-b1.58-2B-4T | I2_S | bitnet.cpp | AMD Ryzen 9 9950X3D 16-Core Processor (CPU, 8 threads) | v1 | 44.7% | 21.4% | 12.5% | 1.4% | 94.5% | 25.0% | [page](bitnet-b1-58-2b-4t/amd-ryzen-9-9950x3d-cpu.md#i2_s-bitnetcpp) |
<!-- quality-table:end -->

## Send your result

You need an NVIDIA GPU, a built `llama-server` and a GGUF model. The script starts its own server on a spare port (default 8095), so your running worker is not touched. The speed tests (the three runs below) take about 10 minutes each for a model of 8B or less, so about half an hour in all; a 27B model takes about four times longer. The quality runs are listed after them with their own times.

1. Get the repository and run the tests (replace the paths; `--quantization` is found in the file name when you leave it out):

   ```
   python3 -I dispatcher/tools/slot_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --root . \
     --mode yesno --slots 1,2,3,4 --clients 1,2,3,4,5,6,7,8 --per 6 --engine-name "llama.cpp" --out result-yesno.json
   python3 -I dispatcher/tools/slot_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --root . \
     --mode summary --slots 1,2,3,4 --clients 1,2,3,4,5,6,7,8 --per 4 --engine-name "llama.cpp" --out result-summary.json
   python3 -I dispatcher/tools/slot_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --root . \
     --mode summary --slots 1,2,3,4 --clients 1 --per 1 --engine-name "llama.cpp" --out result-vram.json
   ```

   The third run is only for the GPU memory (VRAM) per slot count. If the engine files belong to another user, add `--run-as thatuser` (the script then starts the engine through `sudo -n -u thatuser`).

   **Another engine (vLLM, SGLang, TensorRT-LLM, any OpenAI-compatible server):** start it yourself with prefix caching off, then attach. There is no slot sweep (the engine batches on its own); say how you started it in `--settings`. It has been run on a real vLLM 0.35.0 and SGLang 1.0.0 (see "Inference engines" in [tests.md](tests.md)):

   ```
   python3 -I dispatcher/tools/slot_bench.py --attach http://127.0.0.1:8000 --request-model NAME_THE_SERVER_EXPECTS --engine-name vLLM \
     --engine-version 0.x.y --settings "max-num-seqs 32, prefix caching off" --model-name MODEL --quantization Q4_K_M --root . \
     --mode yesno --clients 1,2,3,4,5,6,7,8 --per 6 [--api-key-file key.txt] [--engine-pid PID] --out result-yesno.json
   ```

   Run it again with `--mode summary --per 4 --out result-summary.json`. The address and the key are not written to the files.

   **Quality of the answers (optional; two runs, each 8 to 13 minutes on the reference GPU for a model of 4B to 9B, 31 minutes for the 27B model, 65 to 90 minutes on a CPU):** the same model on its own server with one slot, scored on our dataset (see [scoring.md](scoring.md)); with another engine use `--attach` and the options above:

   ```
   python3 -I dispatcher/tools/quality_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --engine-name "llama.cpp" --out result-quality-v2-run1.json
   python3 -I dispatcher/tools/quality_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --engine-name "llama.cpp" --order reversed --out result-quality-v2-run2.json
   ```

   The two runs are dataset v2 with the items in the order of the dataset and reversed: the page shows their mean and how far they are apart.
2. Let the machine be quiet while it runs: no other GPU work, no benchmark on a shared card.
3. Open the JSON files and read them. They hold the GPU name and memory, the driver, the engine version line, the model name, the quantization and the numbers. They hold no host name, user name or path. Remove anything you do not want public.
4. Send it as a pull request (below). Without a GitHub account for PRs, open an issue with the form [Benchmark result](../../issues/new?template=benchmark.yml) and paste the files; a maintainer does the steps below for you.

### The pull request, step by step

These are the rules; a pull request that follows them is merged quickly.

1. Branch from `main`, one result set per pull request.
2. Put the files, exactly as the script wrote them, here (folder names are lower case; use an existing model or GPU folder when there is one, else make a new one):
   - `docs/benchmarks/<model>/data/<gpu>/<quantization>/<engine>-yesno.json`
   - `docs/benchmarks/<model>/data/<gpu>/<quantization>/<engine>-summary.json`
   - `docs/benchmarks/<model>/data/<gpu>/<quantization>/<engine>-vram.json` (llama.cpp only, the third run: the VRAM and the RAM of the engine for each slot count)
   - `docs/benchmarks/<model>/data/<gpu>/<quantization>/<engine>-quality-v2-run1.json` and `<engine>-quality-v2-run2.json` (the two quality runs, when you made them; `<engine>-quality.json` is a run of the older dataset v1)

   For example `docs/benchmarks/bonsai-8b/data/rtx-4090/Q1_0/llama-cpp-yesno.json`. `<engine>` is the engine as a file name (`llama-cpp`, `vllm`, `sglang`); add the build when two builds of an engine are compared (`llama-cpp-prism-b12335`).
3. Run `python3 -I dispatcher/tools/bench_page.py docs/benchmarks --readme README.md` and commit what it rewrites (the GPU page, the model page, the two tables). Check it with `python3 -I dispatcher/tools/bench_page.py docs/benchmarks --readme README.md --check` and `python3 -I -m unittest discover -s dispatcher/tests -p test_bench_page.py`; CI runs them again.
4. Add one line to "Benchmark credits" in the top README: your GitHub name (or "anonymous"), the GPU, the model, the quantization and the engine. Contributors of accepted results are named there and nowhere else; say "anonymous" to stay out of the list.
5. Commit with a signed commit and a message like `docs(benchmarks): <model> on <GPU>` (150 characters at most, see CONTRIBUTING.md). Open the pull request into `main`.
6. Check the files for anything private before you push: the JSON holds the GPU name and memory, the driver, the engine version line, the model name, the quantization and the numbers, and no host name, user name or path. The CI job "Private references scan" fails the pull request otherwise.

**Thanks.** We read every result; the ones that pass the checks go into the tables and your name into the credits. A result that is clearly different from the others for the same setup is not rejected: we ask you to run it again, and if it repeats, it stays (that is how we learn about a driver or an engine version that matters).

What makes a result comparable: the same script version, the same test, the model, quantization and engine named in the issue, a quiet machine, and the numbers as the script wrote them. We do not edit the numbers; we may ask you to run again if a value looks off (for example a GPU that was also used by something else).

## Check the script

See "Check the script" in [tests.md](tests.md): a test that runs everywhere with a fake engine, an opt-in test on a real GPU, and a test that the pages match their data.
