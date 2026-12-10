# Screenshots

The first two: real dashboards, 1920x1080, over five minutes of gentle load (`dispatcher/tools/repo_audit_load.py`: five simulated low-priority sessions, about 1.6 requests a second).

| Folder | Dashboard | Dashboard JSON |
|---|---|---|
| [local-worker/](local-worker/) | Axiworker (Prometheus): queue wait, load, problems, model, GPU, health, speed per request | [localworker.json](../grafana/dashboards/library/localworker.json) |
| [every-request/](every-request/) | Axiworker: every request (PostgreSQL): the newest requests, every request over time, per interval, sessions | [localworker-requests.json](../grafana/dashboards/library/localworker-requests.json) |
| [other-engines/](other-engines/) | Axiworker (other engines) (Prometheus): the same dashboard for vLLM, SGLang and any engine the exporter normalizes. Demo data from the clean-room test, not a measurement | [localworker-engine.json](../grafana/dashboards/library/localworker-engine.json) |
