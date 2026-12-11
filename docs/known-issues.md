# Known issues

- **The installer has not been run end to end on a clean machine yet.** Checked so far: `--dry-run` as a normal user, rendering of every
  unit and of the dispatcher config, `systemd-analyze verify` on the units, `dispatcher --check-config` on the rendered config, and the
  rollback listing (`deploy/test-installer.sh`, `deploy/test_axiworker_config.py`). The first real run is the install of the live
  setup from this repository; the probes and the automatic rollback are there to catch what the dry run cannot see.
- The model unit's sandbox keeps `PrivateDevices=`, `MemoryDenyWriteExecute=` and `ProtectKernelModules=` off because the CUDA runtime
  and `nvidia-modprobe` need them; other driver stacks may need further relaxation. `journalctl -u axiworker-llm` shows a failed start.
- The dispatcher unit's `SystemCallFilter=@system-service` works with the Python versions tested; a kernel or Python update can change
  that (symptom: status 31/SYS in `journalctl -u dispatcher`; relax the filter).
- `mcp/test.cjs`: 75 of 75 pass (71 without a live worker, `AXIWORKER_LIVE=0`); the live tests need a reachable worker at the
  configured URL. `deploy/test-installer.sh` and `deploy/test_axiworker_config.py` cover the installer, `exporter/test_axiworker_exporter.py`
  the exporter.
- **A model that thinks before it answers gives the worker empty answers.** The Ternary-Bonsai-2 models (2-4B, 2-9B, 2.5-27B) start
  every answer with their thoughts. llama.cpp returns the thoughts apart from the answer, and they use up the answer tokens the client
  allows (220 for a check), so the answer is empty and the client reports an error for every request. Measured with
  `dispatcher/tools/quality_bench.py`: see the quality sections of these models in `docs/benchmarks/`. Start `llama-server` with
  `--reasoning off` for such a model: set `MODEL_REASONING=off` in `/etc/axiworker/axiworker.conf` and run the installer again (the
  default `auto` adds no flag). The speed runs of these models were made with thinking on, so the tokens they count are thoughts.
- **BitNet b1.58 2B4T on bitnet.cpp gives unusable answers through the chat API.** The chat template inside the GGUF file takes only the
  user message (the system message of the client is dropped) and ends the turn right after the assistant prefix; the answers repeat the
  line numbers of the text instead of answering. Measured with `dispatcher/tools/quality_bench.py` (`docs/benchmarks/bitnet-b1-58-2b-4t/`).
  With the chat template of the model card (`System: ...<|eot_id|>User: ...<|eot_id|>Assistant: `, passed with `--jinja --chat-template`) the
  model answers short questions, but the scores stay low: recall of `yes` 70.1% at 37.1% precision, 22.0% right labels, 81.3% invented
  content in summaries (its own row in `docs/benchmarks/`, dataset v2). The template is not the only problem: the long, strict prompt of
  the client is too much for this model.
- Sessions that were open before the clients step keep their old URL until they restart.
- A folder that must never be read (for example a quarantine for untrusted code) is no longer built into the MCP client: list it under
  `deny` in `~/.config/axiworker/config.json` or in `AXIWORKER_DENY` (`mcp/README.md`).
- Grafana does not start ("Datasource provisioning error: data source not found") when you provision the PostgreSQL datasource under a
  name that a datasource already holds in Grafana's database with another uid (for example one you created by hand or from an older
  provisioning file that you later removed: Grafana keeps provisioned datasources when their file disappears). Add the old name to
  `deleteDatasources:` (with `orgId: 1`) at the top of `grafana/provisioning/datasource-axiworker-pg.yaml`, or delete the old
  datasource first, then restart. Keep the old Grafana backup until the new datasource shows "Database Connection OK".
