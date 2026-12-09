# Screenshots

Real dashboards, 1920x1080, over five minutes of gentle load (`dispatcher/tools/repo_audit_load.py`: five simulated low-priority sessions, about 1.6 requests a second).

| Folder | Dashboard | Dashboard JSON |
|---|---|---|
| [local-worker/](local-worker/) | Local worker (Prometheus): queue wait, load, problems, model, GPU, health, speed per request | [localworker.json](../grafana/dashboards/library/localworker.json) |
| [every-request/](every-request/) | Local worker: every request (PostgreSQL): the newest requests, every request over time, per interval, sessions | [localworker-requests.json](../grafana/dashboards/library/localworker-requests.json) |
