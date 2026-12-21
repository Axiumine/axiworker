# Screenshots

**every-request** is a real dashboard, 1920x1080, over five minutes of gentle load (`dispatcher/tools/repo_audit_load.py`: five simulated low-priority sessions, about 1.6 requests a second). **axiworker** and **other-engines** are demo data: the clean-room test (`grafana/library/cleanroom/`) feeds a throwaway Prometheus with synthetic series and takes the pictures, 1,600 pixels wide, so they show how the panels look, not a measurement. Retaken on 2026-12-12 for 0.8.0, they show the panels that came with 0.7.0 and 0.8.0.

| Folder | Dashboard | Dashboard JSON |
|---|---|---|
| [axiworker/](axiworker/) | Axiworker (Prometheus): queue wait, load, problems, model, GPU, health, speed per request. Demo data from the clean-room test, not a measurement | [axiworker.json](../grafana/dashboards/library/axiworker.json) |
| [every-request/](every-request/) | Axiworker: every request (PostgreSQL): the newest requests, every request over time, per interval, sessions | [axiworker-requests.json](../grafana/dashboards/library/axiworker-requests.json) |
| [other-engines/](other-engines/) | Axiworker (other engines) (Prometheus): the same dashboard for vLLM, SGLang and any engine the exporter normalizes. Demo data from the clean-room test, not a measurement | [axiworker-engine.json](../grafana/dashboards/library/axiworker-engine.json) |
