# Install Axiworker on a clean machine

This installs the model (llama.cpp on the GPU), the queue in front of it (the dispatcher), the metrics exporter and, on the client side,
the `axiworker` command that agent sessions use (or the MCP server; Claude Code is the reference client). Everything that differs from machine to machine (model file, engine binary, key files,
ports, users, folders, GPU) is in one file, `/etc/axiworker/axiworker.conf`; the installer renders the systemd units from templates
and changes nothing else. Plan for about 30 minutes, most of it building llama.cpp.

## What you need

| Requirement | Notes |
|---|---|
| Linux with systemd 247 or newer, and `sudo` | The installer creates two system users, three units and one timer. |
| NVIDIA GPU and driver | `nvidia-smi -L` must list the card. The measured model needs about 4 GB of VRAM (16k context, one slot by default). The worker never runs on the CPU: the unit refuses to start without a GPU. |
| llama.cpp built with CUDA | Gives `llama-server`. Build steps below. The CUDA toolkit is needed only to build it. |
| A GGUF model file | Any model llama.cpp can load. The setup measured in `docs/runbook.md` runs Bonsai-8B in the 1-bit `Q1_0` format with PrismML's llama.cpp build b12303; that quantization needs a build that supports it. |
| `python3` | The system `/usr/bin/python3` (Debian and Ubuntu: `apt install python3`; the dispatcher itself needs only the standard library). The dispatcher and the installer use it; a Python from a version manager does not work for the units. |
| `curl`, `useradd`, `getent` | Normally already there. |
| Node.js | Only on the machines where the agent runs (the client). A current LTS release. |
| node_exporter with the textfile collector | Only for metrics. Start it with `--collector.textfile.directory=<dir>` and give the same folder as `TEXTFILE_DIR`. Without node_exporter, install with `--skip-metrics`. |

Ports 8090 (queue) and 8091 (model) are used on `127.0.0.1` only; change them with `QUEUE_PORT` and `MODEL_PORT` if they are taken.

## 1. Get the repository

```
git clone https://github.com/Axiumine/axiworker
cd axiworker
```

Use a `vX.Y.Z` tag for a released version; the `main` branch is where the next version is built.

## 2. Build llama.cpp with CUDA

```
git clone https://github.com/ggml-org/llama.cpp
cd llama.cpp
cmake -B build -DGGML_CUDA=ON
cmake --build build --config Release -j
```

The binary is `build/bin/llama-server`. Put it (with its shared libraries, if your build made any) in a folder that belongs to root,
for example `/opt/axiworker/engine/`, and note the path: it is `ENGINE_BIN`. A 1-bit `Q1_0` model needs a llama.cpp build that
supports that format (see the table above).

## 3. Get the model

Download the GGUF into a folder that root controls (for example `/opt/axiworker/models/`) and note the path: it is `MODEL_FILE`.
The model user only needs to read the file (every folder on the way must be traversable by it). The unit sees `/home` read-only, so a model under a home directory works when its permissions allow that.

## 4. Write the config file

```
sudo install -d -m 0755 /etc/axiworker
sudo install -m 0644 deploy/axiworker.conf.example /etc/axiworker/axiworker.conf
sudoedit /etc/axiworker/axiworker.conf
```

Set the three required keys and leave the rest at their defaults unless you have a reason:

```
MODEL_FILE=/opt/axiworker/models/model.gguf
ENGINE_BIN=/opt/axiworker/engine/llama-server
ENGINE_KEY_FILE=/etc/axiworker/engine.key
```

`deploy/axiworker.conf.example` documents every key and its default: ports, model name and context, users, folders, the GPU
(`GPU_DEVICE`), the folder node_exporter reads (`TEXTFILE_DIR`) and the speed below which the installer decides the model is not on
the GPU (`MIN_DECODE_TPS`, default 60 tokens per second). Values are checked before anything changes: an unknown key, a port out of
range or a path with a space stops the installer with a message. Keys are never written in this file.

The model step starts llama.cpp. To monitor another engine (vLLM, SGLang, ...) that you run yourself, see "Other inference engines" below.

## 5. Look before you change anything

```
bash deploy/install-axiworker.sh --dry-run
```

This works as a normal user and changes nothing. It checks the config and the machine (python3, the model file, the engine
binary, `nvidia-smi`, the textfile folder) and prints every step as `+ command`. A line `! would stop here: ...` is something to
fix before the real run. `--render-to DIR` also leaves the rendered units and the dispatcher config in `DIR`, so you can read exactly
what will be installed.

## 6. Install

```
sudo bash deploy/install-axiworker.sh
```

In order, each step with a probe:

1. **gpu**: creates `MODEL_USER` and a random model key (`ENGINE_KEY_FILE`, mode 0600) if they do not exist, installs
   `axiworker-llm.service`, starts it, waits for `/health`, sends one request and measures the decode speed, and checks with
   `nvidia-smi` that the process is on the card. If any of this fails, or the speed is below `MIN_DECODE_TPS`, the installer puts
   everything back and exits with "GPU RULE NOT MET".
2. **dispatcher**: creates `SERVICE_USER` (default `llmdisp`) and a random client key (`CLIENT_KEY_FILE`, default
   `/etc/axiworker/key`, mode 0644: the sessions read it) if missing, installs every module of `dispatcher/` in `DISPATCHER_DIR`, the
   config and key copies in `DISPATCHER_CONF_DIR`, starts `dispatcher.service` (state in `/var/lib/axiworker/dispatcher`) and sends a
   request through the queue. **An existing `config.json` in `DISPATCHER_CONF_DIR` is never overwritten**: it is kept as it is, so a
   tuned config or one with the audit log on survives a re-install. `--replace-config` writes the rendered default instead (the old file
   is backed up first). If the kept config has audit on but `AUDIT=no`, the installer stops (the unit would not hand the database
   password to the service): set `AUDIT=yes` ("With the audit log" below) or use `--replace-config`.
3. **metrics**: installs the exporter in `EXPORTER_DIR` and `axiworker-metrics.timer` (every 15 s); after 20 s checks that
   `TEXTFILE_DIR/axiworker.prom` exists and reports the engine as up. It reads the engine named by `ENGINE_KIND` (default `llamacpp`).
4. **clients**: sets `url` in `~/.config/axiworker/config.json` of `CLIENT_USER` (default: the user who ran `sudo`) to
   `http://127.0.0.1:8090/v1`; the file is created if missing.

```mermaid
flowchart TD
    START["install-axiworker.sh"] --> RENDER["Read axiworker.conf<br/>render units and config, back up what is replaced"]
    RENDER --> GPU["1. gpu: model unit, health, one request,<br/>decode speed, process on the card"]
    GPU -->|"probe fails or speed below MIN_DECODE_TPS"| RB["Roll back everything<br/>GPU RULE NOT MET"]
    GPU -->|ok| DISP["2. dispatcher: users, keys, modules,<br/>kept config.json, one request through the queue"]
    DISP --> MET["3. metrics: exporter and 15 s timer,<br/>textfile reports the model as up"]
    MET --> CLI["4. clients: point the client at the queue"]
    CLI --> DONE["Print the backup folder"]
```

The queue and connection limits are keys of `axiworker.conf` too (`docs/runbook.md`, "Limits"); to apply a changed limit to an existing `config.json` run the installer with `--update-limits`.

Skip steps with `--skip-gpu`, `--skip-dispatcher`, `--skip-metrics`, `--skip-clients`. Run the installer again at any time: it
replaces its own files and restarts the units. The last lines print the backup folder.

If the machine has other users, make the client key readable only by the group that may use the worker
(`chgrp` and `chmod 0640` on `CLIENT_KEY_FILE`, and the same group in the sessions' user accounts): anyone who can read the key can
queue work on your GPU.

## 7. Verify

```
systemctl is-active axiworker-llm dispatcher axiworker-metrics.timer
curl -s http://127.0.0.1:8090/health
curl -s -H @<(printf 'Authorization: Bearer %s\n' "$(head -n1 /etc/axiworker/key)") -H 'X-Client-Id: manual-test' \
  -H 'Content-Type: application/json' http://127.0.0.1:8090/v1/chat/completions \
  -d '{"model":"bonsai-8b-q1","messages":[{"role":"user","content":"Say OK."}],"max_tokens":8}'
grep -c . /var/lib/node_exporter/textfile/axiworker.prom
nvidia-smi --query-compute-apps=pid,used_memory --format=csv     # the llama-server process is listed
```

Use your `MODEL_ALIAS`, `QUEUE_PORT`, `CLIENT_KEY_FILE` and `TEXTFILE_DIR` if you changed them. The key goes through a process
substitution, so it does not appear in the process list. `journalctl -u axiworker-llm -u dispatcher -n 50` shows the logs; they hold
ids, times and counts, never prompts or answers.

## 8. Connect your agent (Claude Code shown)

On each machine where sessions run, as the user who runs them, three small steps.

**1. The command** (Node.js 18 or newer):

```
npm install -g @axiumine/axiworker
axiworker status          # "reachable": true
```

The package is signed with npm provenance (`npm audit signatures`). Settings (URL, key file, extra allowed folders, folders that are never read) go in
`~/.config/axiworker/config.json`; the installer already wrote `url`. `mcp/README.md` lists every key and the `AXIWORKER_*` variables.

**2. The permission.** Allow the command once, instead of a question for every call: add `Bash(axiworker:*)` to `permissions.allow` in the settings of your agent.

**3. The prompt.** Put this block in the `CLAUDE.md` your agent reads (`~/.claude/CLAUDE.md` for every project, or the CLAUDE.md of one project). Change the
port (`8090`) and the file roots to yours; nothing in it is a secret. Written in caveman ultra style (short fragments, no filler): the model reads it the same and it costs fewer tokens on every session start.

````markdown
## Axiworker (small local model): Claude plans, the worker executes

Local 1-bit model (llama.cpp, fair queue 127.0.0.1:8090, few requests at once (default 1), shared by all sessions) = free worker. Use CLI `axiworker` via Bash (`axiworker --help`). Orchestrator-worker: you = plan + judge. Worker = repetitive reading.

- **Trigger: about to read >12,000 chars (~250 lines) only to learn something from it → axiworker first, not `cat`/`Read`.** Output of a command → save to file, pass path. Subagents too: put this line in their prompt. Exact text needed (to edit, debug, review) → read it yourself.
- Delegate (when up):
  - Big input summary (logs, diffs, generated files, test output, many files) → `axiworker summarize --instruction "..." --file PATH`. Raw text stays out of your context.
  - Find 1 value in long file → `axiworker summarize --max-words 30 --instruction "What is X? Reply with the value only, or NOT FOUND if the text does not say it." --file PATH`.
  - Extract a list from long text (failed tests, names, URLs) → `axiworker summarize --max-words 400 --instruction "List every X, one per line, exactly as written. Nothing else." --file PATH`. Fixed pattern → `grep` instead. Before acting: `grep` the items in the source.
  - Narrow checks over many files/diffs/items → write precise yes/no Qs first (1 property each, e.g. "Diff builds SQL by string concat?") → `axiworker checklist --check "Q1" --check "Q2" --file 'GLOB'`.
  - Labels/triage (issue kind, file kind, log cause, review-comment kind) → `axiworker classify --label a --label b --instruction "..." --file PATH` (or `--items-file F.json`). Not reliable: commit type from subject line alone, semver bump.
- Never delegate: reasoning, design, debugging, code changes, security verdicts, final decisions, single short item (do it yourself; 1 big file = OK), secrets (worker refuses secret files; never paste secrets).
- Escalation = yours. Answers = unverified hints, fenced untrusted. Read every `yes`/`unsure` yourself before acting/reporting. `no` = "not flagged", not proof. Before merge gate/final verdict: review flagged items yourself. Partial (`not_processed`, busy) = rest unchecked → do yourself or rerun later.
- Checks: short, concrete, 1 property, answerable from text alone. Vague ("is code good?") = noise.
- Readable files: session folder + `roots` in `~/.config/axiworker/config.json`. Else refused → read yourself.
- Queue classes (lower first): 1 = default, you in a session, someone waits (wait ≤5 min). 2 = CI, hooks, pipelines: `--priority 2` (≤15 min). 3 = bulk/nightly loops over many items: `--priority 3` (≤6 h, yields to 1 and 2). Name each job: `--client-id NAME`. A session needs no flag.
- Down/busy/slow (exit 1, "Axiworker unavailable"): do task yourself. No retry loop.
````

New sessions read it when they start; sessions that were open before keep calling their old URL. To check it, ask a new session to "summarize this 5,000-line log"
(give a path): it should run `axiworker summarize`, and `axiworker status` or the dashboard shows the request arriving.

Other setups are in [claude-md.md](claude-md.md): the few lines to change for **MCP as the fallback** or **MCP only** (register the server with
`claude mcp add --scope user axiworker -- "$(command -v node)" "$(command -v axiworker-mcp)"`), and the line to add if you also run a yes/no gating tool such as Jev.
Why the block names these jobs, with their scores: [claude-md.md](claude-md.md#which-jobs-to-hand-over-and-how-well-they-score).

Optional: the reminder hook `axiworker-reminder`, for your prompts (`UserPromptSubmit`) and for subagents (`SubagentStart`): what it is for and how to register it is in
[mcp/README.md](../mcp/README.md#reminder-hook-optional).

## 9. Monitoring (optional)

The exporter writes `axiworker_*` and `dispatcher_*` series to the textfile; node_exporter serves them, so Prometheus needs no new
scrape job. Load the alert rules from `prometheus/rules/axiworker.yml` and import the dashboards from `grafana/` (see the README in
each folder). For llama.cpp use the dashboard "Axiworker"; for another engine use "Axiworker (other engines)" (below).

## Other inference engines (vLLM, SGLang, others)

The queue (dispatcher) talks to any OpenAI-compatible server, and the monitoring has an adapter per engine. What the installer does
NOT do: start another engine. Its model step (`axiworker-llm`) starts llama.cpp's `llama-server` and nothing else, so for another
engine **you run the engine yourself** and the installer only does the queue, the metrics and the clients.

1. Start the engine on `127.0.0.1:MODEL_PORT` (the dispatcher and the exporter both use that port), with `MODEL_ALIAS`
   as its served model name (the dispatcher passes the model name a client sent on unchanged) and an API key if you want one (SGLang: `--api-key`; SGLang
   needs `--enable-metrics` for `/metrics`; vLLM serves `/metrics` on its API port; TensorRT-LLM's `trtllm-serve` serves `/prometheus/metrics` only when its extra options file (`--extra_llm_api_options`) holds `return_perf_metrics: true`; it comes as NVIDIA's container, which needs the NVIDIA Container Toolkit and the GPU given with `--device nvidia.com/gpu=all`: with Docker 29, `--gpus all` fails with "AMD CDI spec not found", and a CDI spec written for an older driver fails too, the toolkit's `nvidia-cdi-refresh` service keeps it current). Put the key in `ENGINE_KEY_FILE` (root-only, one
   line), or any one line when the engine needs none: the installer creates this file only in the llama.cpp model step.
2. In `/etc/axiworker/axiworker.conf` set the engine and leave `MODEL_FILE` and `ENGINE_BIN` out (they are llama.cpp only):

```
ENGINE_KEY_FILE=/etc/axiworker/engine.key
ENGINE_KIND=vllm              # llamacpp (default) | vllm | sglang | trtllm | generic
MODEL_PORT=8000
#ENGINE_URL=http://127.0.0.1:8000   # default: http://127.0.0.1:MODEL_PORT, a local address only
```

3. `sudo bash deploy/install-axiworker.sh --dry-run`, then without `--dry-run`. With `ENGINE_KIND` other than `llamacpp` the installer
   skips the gpu step by itself and says so; the GPU rule and `MIN_DECODE_TPS` of that step are not applied to your engine.
4. Dashboard: generate and import "Axiworker (other engines)" (`axiworker-engine`, `grafana/make-axiworker-dashboard.py --engine
   normalized`; `deploy-grafana.sh --engine-dashboard` installs it too). It reads the engine-independent series below.

What the exporter writes for every engine (`axiworker_engine_*`; llama.cpp fills them as well, next to its own
`axiworker_llamacpp_*`): `axiworker_engine_info{engine}`, `axiworker_engine_up`, and, when the engine has them,
`axiworker_engine_requests_running`, `_requests_waiting`, `_prompt_tokens_total`, `_generation_tokens_total`,
`_kv_cache_usage_ratio` (0 to 1) and `axiworker_engine_request_e2e_seconds` (`_sum` and `_count`). A series the engine does not
expose is left out, never made up. `generic` has none of these: only `axiworker_engine_up` and `axiworker_engine_probe_seconds`, the
time of one `GET /v1/models`.

Metric names the adapters read (checked against these pages and on live engines, see below; the `_total` counters are what the metrics route shows):

| Series | vLLM | SGLang | TensorRT-LLM | llama.cpp |
|---|---|---|---|---|
| running | `vllm:num_requests_running` | `sglang:num_running_reqs` | none in 1.3.0 | `llamacpp:requests_processing` |
| waiting | `vllm:num_requests_waiting` | `sglang:num_queue_reqs` | none in 1.3.0 | `llamacpp:requests_deferred` |
| prompt tokens | `vllm:prompt_tokens_total` | `sglang:prompt_tokens_total` | `trtllm_prompt_tokens_total` (since 1.3.0) | `llamacpp:prompt_tokens_total` |
| generated tokens | `vllm:generation_tokens_total` | `sglang:generation_tokens_total` | `trtllm_generation_tokens_total` (since 1.3.0) | `llamacpp:tokens_predicted_total` |
| KV cache usage | `vllm:kv_cache_usage_perc` (0 to 1) | `sglang:token_usage` (ratio of the token pool) | none in 1.3.0 | not mapped (not in its `/metrics`) |
| end-to-end latency | `vllm:e2e_request_latency_seconds` (histogram) | `sglang:e2e_request_latency_seconds` (histogram) | `trtllm_e2e_request_latency_seconds` (histogram) | none |

Sources: vLLM <https://github.com/vllm-project/vllm/blob/main/vllm/v1/metrics/loggers.py> and <https://docs.vllm.ai/en/latest/design/metrics.html>;
SGLang <https://docs.sglang.io/references/production_metrics.html> and
<https://docs.nvidia.com/aiperf/latest/server-metrics/ai-perf-server-metrics-reference.md> (meaning of `token_usage`, `num_queue_reqs`,
`num_running_reqs`); llama.cpp: the recorded `exporter/testdata/llama_metrics_sample.txt`. Counters and histograms with several label
sets (vLLM engines, SGLang `is_streaming`) are summed; SGLang gauges repeat per rank (`tp_rank`...), so the largest is used.
TensorRT-LLM: `trtllm-serve` (PyTorch backend, 1.3.0) exposes counters and histograms only at `/prometheus/metrics`, so the dashboard "Axiworker (other engines)" shows its running, waiting and KV panels empty; its `/metrics` is a JSON list of iteration stats, not Prometheus text, and stayed empty under load. To add an engine, add a class
in `exporter/axiworker_exporter.py` (a mapping of a few names, and `metrics_path` when it is not `/metrics`), a recorded sample in `exporter/testdata/` and a test.

**What is verified, and what is not.** Checked on the reference machine (RTX PRO 4000 Blackwell, Qwen3-4B-Instruct-2507, 2026-12-09 and 2026-12-11):

- **Metric names, live.** `exporter/testdata/vllm_metrics_live.txt` and `sglang_metrics_live.txt` are the metrics of a live vLLM 0.35.0 and SGLang 1.0.0 under load, `trtllm_metrics_live.txt` that of a live TensorRT-LLM 1.3.0 (NGC container, `trtllm-serve`), all not edited; the tests run the exporter on them, and the exporter was also run against the live TensorRT-LLM.
- **Metric names, other versions (source only).** The names the exporter reads are defined in the source of vLLM 0.10.0 to 0.35.0 (ten releases) and SGLang 0.4.0 to 1.0.0 (eight), read from each tag. In TensorRT-LLM the token counters appear in 1.3.0; 1.1.0 and 1.2.x have the histograms only. That is "defined in the source", not "served live": a different version may still differ.
- **The dispatcher in front of vLLM, SGLang and TensorRT-LLM** (run it on your engine with `dispatcher/tools/engine_check.py`, which exits 1 when a check fails). With `parallel` 1 and 4 and 31 requests from 8 client ids: every request answered, the engine never held more than `parallel` requests (vLLM and SGLang: their own running gauge, sampled; TensorRT-LLM has none, so its average number of requests inside the engine was 1.0 and 3.45), the client that came late was served before the flood from another client ended, and the dispatcher's token counters equal the engine's `usage` (with TensorRT-LLM's prefix reuse the counted prompt tokens plus the cached ones are the `usage` number).
- **Not verified.** `*_constructed.txt` are written from the documentation with several engine indexes or ranks, only to test the summing; one GPU cannot produce them. Other engine versions were not run. SGLang needed `ninja` on its PATH and a `libcudart.so` link on the linker path (its kernel compiler) to start here, and vLLM needed a working directory its user can enter; that is the engines' setup, not the queue's.

Also, with another engine: the per-request speed panels of the dispatcher stay empty (the speeds come from llama.cpp's `timings`; the
dispatcher then counts tokens from `usage` only), and the alert `AxiworkerSlowDecode` is llama.cpp only (`docs/alerts.md`).

## With the audit log (PostgreSQL, optional)

The installer's default queue has no database. With `AUDIT=yes` the dispatcher also records every deadline expiry, cancellation and
disconnect, and with `AUDIT_REQUEST_LOG=yes` one row per finished request (ids, times and counts, never prompts or answers); the
second Grafana dashboard ("every request") reads those rows. Needs a PostgreSQL server (16 and 18 were tested), reachable from the dispatcher machine by an
IP address (the unit allows no DNS lookups and lets the service reach that one address only).

1. A database admin creates the roles and the database and applies `dispatcher/schema.sql` (part 4 is the request log), then
   `deploy/grafana-reader.sql` for Grafana's read-only login. Both files say how to run them and how to set the passwords; the
   database address in the examples is `db.example.com`.
2. On the dispatcher machine, before the installer runs:
   ```
   sudo install -d -m 0750 /etc/axiworker/dispatcher
   sudo python3 dispatcher/tools/pg_secret.py /etc/axiworker/dispatcher/dispatcher-pg.pass   # prints the ALTER ROLE for the admin
   sudo install -m 0600 -o root -g root ca.crt /etc/axiworker/dispatcher/db-ca.crt          # the CA (or server certificate) of your PostgreSQL
   sudo apt install python3-psycopg
   ```
   Both files stay root-only: the unit hands them to the service through `LoadCredential=`.
3. In `/etc/axiworker/axiworker.conf`: `AUDIT=yes`, `AUDIT_HOST=<IP of the database>` and, once part 4 of the schema is applied,
   `AUDIT_REQUEST_LOG=yes` (more keys: `AUDIT_PORT`, `AUDIT_DBNAME`, `AUDIT_USER`). The two root-only files default to
   `<DISPATCHER_CONF_DIR>/dispatcher-pg.pass` and `<DISPATCHER_CONF_DIR>/db-ca.crt`; `AUDIT_PASS_FILE` and `AUDIT_CA_FILE` name other files.
   The unit hands each file to the service under its own file name, which is the name `config.json` reads it by
   (`${CREDENTIALS_DIRECTORY}/<file name>`).
4. Run the installer (dry run first). It checks that `python3-psycopg` and the two files are there. With a fresh install the rendered
   config has the audit block on. With an existing `config.json` (kept, see above) either add the block from
   `dispatcher/config.example.json` yourself or run the installer with `--replace-config`.
5. On the Grafana host (the short way: `grafana/deploy/deploy-grafana.sh`, then `dispatcher/tools/check_request_log.py`; both are described in [audit.md](audit.md)): copy `grafana/provisioning/datasource-axiworker-pg.yaml` to `/etc/grafana/provisioning/datasources/`, edit
   the database address in it, put the reader's password in `/etc/grafana/secrets/axiworker-pg.pass` and the database CA in
   `/etc/grafana/secrets/axiworker-pg-ca.crt` (root:grafana, 0640 and 0644), copy `grafana/provisioning/dashboards-axiworker.yaml` and the
   dashboards (`grafana/README.md`), then restart `grafana-server`. The datasource uid is `axiworker-pg`, the one the dashboard expects.
6. Check: one row per request, for example `psql -h db.example.com -U grafana_llm_read -d llm_dispatcher -c 'select count(*) from dispatcher.request_log'`
   grows while a session works.

## Site-specific hardening

The units hold nothing that belongs to one machine. To close more of the file system for the model or the queue (for example folders
with other data that must stay invisible to them), put a drop-in next to the unit instead of editing the rendered file; the installer
never touches drop-ins other than the old `gpu.conf`:

```
sudo install -d /etc/systemd/system/axiworker-llm.service.d
printf '[Service]\nInaccessiblePaths=-/srv/other-data\n' | sudo tee /etc/systemd/system/axiworker-llm.service.d/site-hardening.conf
sudo systemctl daemon-reload && sudo systemctl restart axiworker-llm
```

## Roll back

The installer prints the backup folder at the end (`BACKUP_DIR/install-<time>`, root-only). Everything it replaced is copied there,
with a manifest of what it created.

```
sudo bash deploy/install-axiworker.sh --rollback /var/backups/axiworker/install-<time>
```

restores the replaced files, stops and removes the units and files the run created, and restarts the units that existed before. It
leaves the system users, the code folders, generated key files and the config file (harmless). To remove everything by hand:

```
sudo systemctl disable --now axiworker-metrics.timer dispatcher axiworker-llm
sudo rm -f /etc/systemd/system/axiworker-llm.service /etc/systemd/system/dispatcher.service \
  /etc/systemd/system/axiworker-metrics.service /etc/systemd/system/axiworker-metrics.timer
sudo systemctl daemon-reload
```

and delete `DISPATCHER_DIR`, `EXPORTER_DIR`, `DISPATCHER_CONF_DIR`, the key files and `TEXTFILE_DIR/axiworker.prom`.

## Move an older installation to this layout

An installation made by an earlier version of the installer used other folder and user names. To keep them, set these keys in
`/etc/axiworker/axiworker.conf` before running the new installer, together with the paths of the model, engine and keys you already
use; the installer then replaces the old files in place (and the old `gpu.conf` drop-in, backed up first):

```
MODEL_USER=llmrun
DISPATCHER_DIR=/opt/llm-dispatcher
DISPATCHER_CONF_DIR=/etc/llm-dispatcher
STATE_NAME=llm-dispatcher
EXPORTER_DIR=/usr/local/lib/axiworker
```

`SERVICE_USER` already defaults to `llmdisp`. If the old installation already writes the audit log, also set `AUDIT=yes`, `AUDIT_HOST`
and, when its password and CA files are not called `dispatcher-pg.pass` and `db-ca.crt` in `DISPATCHER_CONF_DIR`, `AUDIT_PASS_FILE` and
`AUDIT_CA_FILE` to the files it uses: the installer compares the credential names the kept `config.json` reads with the ones the unit
hands over and stops (before changing anything) when they differ. The existing `config.json` in `DISPATCHER_CONF_DIR` is kept (see step 2), and the new
unit runs the same code and the same config file, so the move is: install, check `systemctl is-active dispatcher`, done; an old state
folder (`/var/lib/llm-dispatcher`) stays in use through `STATE_NAME`. Keep `ENGINE_KEY_FILE` and `CLIENT_KEY_FILE` on the files that exist: the installer only creates a key that is missing and never
changes one that is there. The model unit now gets its key through `LoadCredential=`, so the key file may stay root-only.
