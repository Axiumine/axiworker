# Known issues

- **The installer has not been run end to end on a clean machine yet.** Checked so far: `--dry-run` as a normal user, rendering of every
  unit and of the dispatcher config, `systemd-analyze verify` on the units, `dispatcher --check-config` on the rendered config, and the
  rollback listing (`deploy/test-installer.sh`, `deploy/test_axiworker_config.py`). The first real run is the install of the live
  setup from this repository; the probes and the automatic rollback are there to catch what the dry run cannot see.
- The model unit's sandbox keeps `PrivateDevices=`, `MemoryDenyWriteExecute=` and `ProtectKernelModules=` off because the CUDA runtime
  and `nvidia-modprobe` need them; other driver stacks may need further relaxation. `journalctl -u localworker-llm` shows a failed start.
- The dispatcher unit's `SystemCallFilter=@system-service` works with the Python versions tested; a kernel or Python update can change
  that (symptom: status 31/SYS in `journalctl -u dispatcher`; relax the filter).
- `mcp/test.cjs`: 75 of 75 pass (71 without a live worker, `LOCALWORKER_LIVE=0`); the live tests need a reachable worker at the
  configured URL. `deploy/test-installer.sh` and `deploy/test_axiworker_config.py` cover the installer, `exporter/test_localworker_exporter.py`
  the exporter.
- Sessions that were open before the clients step keep their old URL until they restart.
- A folder that must never be read (for example a quarantine for untrusted code) is no longer built into the MCP client: list it under
  `deny` in `~/.config/localworker/config.json` or in `LOCALWORKER_DENY` (`mcp/README.md`).
- Grafana does not start ("Datasource provisioning error: data source not found") when you provision the PostgreSQL datasource under a
  name that a datasource already holds in Grafana's database with another uid (for example one you created by hand or from an older
  provisioning file that you later removed: Grafana keeps provisioned datasources when their file disappears). Add the old name to
  `deleteDatasources:` (with `orgId: 1`) at the top of `grafana/provisioning/datasource-localworker-pg.yaml`, or delete the old
  datasource first, then restart. Keep the old Grafana backup until the new datasource shows "Database Connection OK".
