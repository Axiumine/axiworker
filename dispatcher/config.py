"""Dispatcher configuration: one JSON file, strictly validated (unknown keys are errors; keys starting with "_" are comments)."""

from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from httpio import Limits

log = logging.getLogger("dispatcher")

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class ConfigError(Exception):
    pass


@dataclass
class KeyGroup:
    name: str
    path: str
    best_priority: int = 1      # the best (lowest) priority class a caller using this key may ask for


@dataclass
class QueueCfg:
    name: str
    host: str
    port: int
    key_file: str
    upstream_model: str | None
    models: list
    max_queue: int
    class_max_queue: dict
    upstream_timeout_s: float
    connect_timeout_s: float
    initial_service_s: float
    client_max_queue: int = 32       # queued requests of one client id (X-Client-Id) in this queue
    key_max_queue: int = 150         # queued requests of all callers using one key file in this queue
    max_tokens: int = 4096           # answer length a request may ask for; more is clamped (and a missing value is set to it)
    parallel: int = 1                # requests in flight to the model at once; must equal llama-server -np (1 = one at a time)


@dataclass
class AuditCfg:
    enabled: bool = False
    host: str = ""
    port: int = 5432
    dbname: str = ""
    user: str = ""
    password_file: str = ""
    sslmode: str = "verify-ca"
    sslrootcert: str = ""
    spool: str = ""
    application_name: str = "llm-dispatcher"
    buffer_max: int = 10000
    batch_rows: int = 200
    flush_interval_s: float = 1.0
    spool_max_bytes: int = 100 * 1024 * 1024
    connect_timeout_s: float = 5.0
    write_timeout_s: float = 10.0
    probe_interval_s: float = 30.0
    max_backoff_s: float = 30.0
    key_rate_per_min: int = 300        # audit rows per key file per minute (the rest is only counted); 0 = no limit. Never per client id: that is caller-chosen
    request_log: bool = False          # also write one row per finished request (dispatcher.request_log); only effective with enabled
    request_log_rate_per_min: int = 600    # request-log rows per key file per minute, its own budget, so that it can never use up the budget of the audit events; 0 = no limit


@dataclass
class Config:
    host: str
    port: int
    key_groups: list
    queues: dict
    default_queue: str | None
    alias_map: dict
    default_class: int
    client_prefix: list                      # [(prefix, class)] longest prefix first
    deadline_s: dict
    max_deadline_s: float
    class2_every: int
    burst_max_requests: int
    burst_max_seconds: float
    burst_overdue_factor: float
    burst_grace_s: float
    burst_follow_window_s: float
    limits: Limits
    max_connections: int
    poll_interval_s: float
    trusted_proxies: set
    shutdown_grace_s: float
    log_level: str
    audit: AuditCfg = field(default_factory=AuditCfg)
    max_idle_connections: int = 128
    max_connections_per_key: int = 96      # requests of one key file in flight at once (body being read, queued, running); the rest get 429


def _keys(d, allowed, where):
    if not isinstance(d, dict):
        raise ConfigError(f"{where} must be a JSON object")
    for k in d:
        if k not in allowed and not str(k).startswith("_"):
            raise ConfigError(f"{where}: unknown key {k!r}")


def _num(d, key, default, lo, hi, where, integer=False):
    v = d.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ConfigError(f"{where}.{key} must be a number")
    if not lo <= v <= hi:
        raise ConfigError(f"{where}.{key} must be between {lo} and {hi}")
    if integer:
        if int(v) != v:
            raise ConfigError(f"{where}.{key} must be a whole number")
        return int(v)
    return float(v)


def _expand(value, where):
    """${CREDENTIALS_DIRECTORY} and ${STATE_DIRECTORY} (set by systemd for LoadCredential= and StateDirectory=) in a path."""
    for name in ("CREDENTIALS_DIRECTORY", "STATE_DIRECTORY"):
        token = "${" + name + "}"
        if token in value:
            env = os.environ.get(name, "").split(":")[0]
            if not env:
                raise ConfigError(f"{where}: {token} is used but the variable is not set (the unit needs LoadCredential= / StateDirectory=)")
            value = value.replace(token, env)
    return value


def _path(d, key, default, where, allow_empty=True):
    v = _str(d, key, default, where, allow_empty)
    return None if v is None else _expand(v, f"{where}.{key}")


def _str(d, key, default, where, allow_empty=True):
    v = d.get(key, default)
    if v is None and default is None:
        return None
    if not isinstance(v, str) or (not allow_empty and not v.strip()):
        raise ConfigError(f"{where}.{key} must be a {'non-empty ' if not allow_empty else ''}string")
    return v


def _queue(name, d, where):
    _keys(d, {"upstream", "upstream_key_file", "upstream_model", "models", "max_queue", "class_max_queue", "upstream_timeout_s",
              "connect_timeout_s", "initial_service_s", "yaml_repair", "client_max_queue", "key_max_queue", "max_tokens", "parallel"}, where)
    url = urlsplit(_str(d, "upstream", None, where, allow_empty=False) if "upstream" in d else "")
    if url.scheme != "http" or not url.hostname or url.port is None or url.path not in ("", "/") or url.query or url.username or url.password:
        raise ConfigError(f"{where}.upstream must look like http://127.0.0.1:8080 (http, host, port, no path)")
    if url.hostname not in LOOPBACK:
        raise ConfigError(f"{where}.upstream must be on this machine (127.0.0.1, ::1 or localhost); the models never leave it")
    models = d.get("models")
    if not isinstance(models, list) or not models or not all(isinstance(m, str) and m.strip() and len(m) <= 200 for m in models):
        raise ConfigError(f"{where}.models must be a non-empty list of model names")
    if len(set(models)) != len(models):
        raise ConfigError(f"{where}.models has duplicates")
    ccap = {}
    raw = d.get("class_max_queue", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}.class_max_queue must be an object like {{\"3\": 100}}")
    for k, v in raw.items():
        if k not in ("1", "2", "3") or isinstance(v, bool) or not isinstance(v, int) or v < 1:
            raise ConfigError(f"{where}.class_max_queue: keys 1, 2, 3 with whole numbers >= 1")
        ccap[int(k)] = v
    um = d.get("upstream_model")
    if um is not None and (not isinstance(um, str) or not um.strip()):
        raise ConfigError(f"{where}.upstream_model must be a string or null")
    yr = d.get("yaml_repair", False)        # deprecated: accepted so that an existing config still loads, and ignored
    if not isinstance(yr, bool):
        raise ConfigError(f"{where}.yaml_repair must be true or false")
    if yr:
        log.warning("%s.yaml_repair is ignored: the dispatcher no longer rewrites answers (remove the key)", where)
    return QueueCfg(
        name=name, host=url.hostname, port=url.port, key_file=_path(d, "upstream_key_file", "", where),
        upstream_model=um, models=list(models),
        max_queue=_num(d, "max_queue", 200, 1, 100000, where, integer=True), class_max_queue=ccap,
        upstream_timeout_s=_num(d, "upstream_timeout_s", 900, 0.1, 86400, where),
        connect_timeout_s=_num(d, "connect_timeout_s", 3, 0.1, 60, where),
        initial_service_s=_num(d, "initial_service_s", 5, 0.01, 3600, where),
        client_max_queue=_num(d, "client_max_queue", 32, 1, 100000, where, integer=True),
        key_max_queue=_num(d, "key_max_queue", 150, 1, 100000, where, integer=True),
        max_tokens=_num(d, "max_tokens", 4096, 1, 1 << 20, where, integer=True),
        parallel=_num(d, "parallel", 1, 1, 16, where, integer=True))


def _audit(d):
    where = "audit"
    _keys(d, {"enabled", "host", "port", "dbname", "user", "password_file", "sslmode", "sslrootcert", "spool", "application_name", "buffer_max",
              "batch_rows", "flush_interval_s", "spool_max_bytes", "connect_timeout_s", "write_timeout_s", "probe_interval_s", "max_backoff_s", "key_rate_per_min",
              "request_log", "request_log_rate_per_min"}, where)
    enabled = d.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("audit.enabled must be true or false")
    request_log = d.get("request_log", False)
    if not isinstance(request_log, bool):
        raise ConfigError("audit.request_log must be true or false")
    a = AuditCfg(
        enabled=enabled, host=_str(d, "host", "", where), port=_num(d, "port", 5432, 1, 65535, where, integer=True),
        dbname=_str(d, "dbname", "", where), user=_str(d, "user", "", where), password_file=_path(d, "password_file", "", where),
        sslmode=_str(d, "sslmode", "verify-ca", where), sslrootcert=_path(d, "sslrootcert", "", where), spool=_path(d, "spool", "", where),
        application_name=_str(d, "application_name", "llm-dispatcher", where, allow_empty=False),
        buffer_max=_num(d, "buffer_max", 10000, 1, 1_000_000, where, integer=True), batch_rows=_num(d, "batch_rows", 200, 1, 5000, where, integer=True),
        flush_interval_s=_num(d, "flush_interval_s", 1.0, 0.01, 3600, where), spool_max_bytes=_num(d, "spool_max_bytes", 100 * 1024 * 1024, 1024, 1 << 40, where, integer=True),
        connect_timeout_s=_num(d, "connect_timeout_s", 5.0, 1, 120, where), write_timeout_s=_num(d, "write_timeout_s", 10.0, 0.05, 600, where),
        probe_interval_s=_num(d, "probe_interval_s", 30.0, 0.05, 3600, where), max_backoff_s=_num(d, "max_backoff_s", 30.0, 0.01, 3600, where),
        key_rate_per_min=_num(d, "key_rate_per_min", 300, 0, 1_000_000, where, integer=True),
        request_log=request_log, request_log_rate_per_min=_num(d, "request_log_rate_per_min", 600, 0, 1_000_000, where, integer=True))
    if enabled:
        for k in ("host", "dbname", "user", "password_file", "spool"):
            if not getattr(a, k).strip():
                raise ConfigError(f"audit.{k} is required when the audit log is enabled")
        if a.sslmode not in ("require", "verify-ca", "verify-full"):
            raise ConfigError("audit.sslmode must be require, verify-ca or verify-full (the audit log never goes over plain text)")
        if a.sslmode != "require" and not a.sslrootcert.strip():
            raise ConfigError(f"audit.sslrootcert is required with sslmode {a.sslmode}")
        if not os.path.isabs(a.spool):
            raise ConfigError("audit.spool must be an absolute directory path")
    return a


def parse_config(raw):
    _keys(raw, {"listen", "auth", "queues", "default_queue", "priority", "burst", "limits", "poll_interval_s", "trusted_proxies",
                "shutdown_grace_s", "log_level", "audit"}, "config")
    listen = raw.get("listen", {})
    _keys(listen, {"host", "port"}, "listen")
    host = _str(listen, "host", "127.0.0.1", "listen", allow_empty=False)
    if host not in LOOPBACK:
        raise ConfigError("listen.host must be 127.0.0.1 (or ::1, localhost): the dispatcher is only reachable through the local nginx")
    port = _num(listen, "port", 8090, 1, 65535, "listen", integer=True)

    auth = raw.get("auth")
    _keys(auth if auth is not None else {}, {"key_files"}, "auth")
    files = (auth or {}).get("key_files")
    if not isinstance(files, list) or not files:
        raise ConfigError("auth.key_files must list at least one key file")
    groups = []
    for i, f in enumerate(files):
        where = f"auth.key_files[{i}]"
        if isinstance(f, str):
            f = {"path": f}
        _keys(f, {"path", "name", "best_priority"}, where)
        path = _path(f, "path", None, where, allow_empty=False) if "path" in f else None
        if not path:
            raise ConfigError(f"{where}.path is required")
        groups.append(KeyGroup(_str(f, "name", f"keys{i + 1}", where, allow_empty=False), path, _num(f, "best_priority", 1, 1, 3, where, integer=True)))

    qraw = raw.get("queues")
    if not isinstance(qraw, dict) or not [k for k in qraw if not (isinstance(k, str) and k.startswith("_"))]:
        raise ConfigError("queues must define at least one queue")
    queues = {}
    alias = {}
    for name, qd in qraw.items():
        if isinstance(name, str) and name.startswith("_"):
            continue                                          # a comment
        if not isinstance(name, str) or not name.replace("_", "").isalnum() or len(name) > 32:
            raise ConfigError(f"queue name {name!r} must be letters, digits and underscores")
        q = _queue(name, qd, f"queues.{name}")
        queues[name] = q
        for m in q.models:
            if m in alias:
                raise ConfigError(f"model name {m!r} is listed in queues {alias[m]} and {name}")
            alias[m] = name
    default_queue = raw.get("default_queue")
    if default_queue is not None and default_queue not in queues:
        raise ConfigError("default_queue must be one of the configured queues")

    pr = raw.get("priority", {})
    _keys(pr, {"default_class", "client_prefix", "deadline_s", "max_deadline_s", "class2_every"}, "priority")
    prefixes = []
    for p, c in (pr.get("client_prefix", {"job:": 2, "batch:": 3}) or {}).items():
        if not p or isinstance(c, bool) or c not in (1, 2, 3):
            raise ConfigError("priority.client_prefix maps a non-empty prefix to 1, 2 or 3")
        prefixes.append((p, c))
    prefixes.sort(key=lambda x: -len(x[0]))
    dl = {1: 300.0, 2: 1800.0, 3: 21600.0}
    for k, v in (pr.get("deadline_s") or {}).items():
        if k not in ("1", "2", "3") or isinstance(v, bool) or not isinstance(v, (int, float)) or not 0.05 <= v <= 604800:
            raise ConfigError("priority.deadline_s: keys 1, 2, 3 with seconds between 0.05 and 604800")
        dl[int(k)] = float(v)
    max_dl = _num(pr, "max_deadline_s", 86400, 1, 604800, "priority")

    b = raw.get("burst", {})
    _keys(b, {"max_requests", "max_seconds", "overdue_factor", "grace_s", "follow_window_s"}, "burst")
    lim = raw.get("limits", {})
    _keys(lim, {"max_body_bytes", "max_header_bytes", "max_headers", "header_timeout_s", "body_timeout_s", "write_timeout_s",
                "keepalive_timeout_s", "max_connections", "max_idle_connections", "max_connections_per_key"}, "limits")
    limits = Limits(
        max_header_bytes=_num(lim, "max_header_bytes", 16384, 1024, 1 << 20, "limits", integer=True),
        max_headers=_num(lim, "max_headers", 100, 8, 1000, "limits", integer=True),
        max_body_bytes=_num(lim, "max_body_bytes", 1024 * 1024, 1024, 256 << 20, "limits", integer=True),
        header_timeout_s=_num(lim, "header_timeout_s", 10, 0.05, 600, "limits"),
        body_timeout_s=_num(lim, "body_timeout_s", 30, 0.05, 3600, "limits"),
        write_timeout_s=_num(lim, "write_timeout_s", 30, 0.05, 3600, "limits"),
        keepalive_timeout_s=_num(lim, "keepalive_timeout_s", 60, 0.05, 3600, "limits"))
    tp = raw.get("trusted_proxies", ["127.0.0.1", "::1"])
    if not isinstance(tp, list) or not all(isinstance(x, str) for x in tp):
        raise ConfigError("trusted_proxies must be a list of addresses")
    level = _str(raw, "log_level", "INFO", "config").upper()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise ConfigError("log_level must be DEBUG, INFO, WARNING or ERROR")
    return Config(
        host=host, port=port, key_groups=groups, queues=queues, default_queue=default_queue, alias_map=alias,
        default_class=_num(pr, "default_class", 1, 1, 3, "priority", integer=True), client_prefix=prefixes,
        deadline_s=dl, max_deadline_s=max_dl, class2_every=_num(pr, "class2_every", 4, 2, 100, "priority", integer=True),
        burst_max_requests=_num(b, "max_requests", 4, 1, 1000, "burst", integer=True),
        burst_max_seconds=_num(b, "max_seconds", 10, 0.01, 3600, "burst"),
        burst_overdue_factor=_num(b, "overdue_factor", 2.0, 0.0, 1000, "burst"),
        burst_grace_s=_num(b, "grace_s", 0.25, 0, 10, "burst"),
        burst_follow_window_s=_num(b, "follow_window_s", 2.0, 0.01, 600, "burst"),
        limits=limits, max_connections=_num(lim, "max_connections", 1024, 1, 10000, "limits", integer=True),
        max_idle_connections=_num(lim, "max_idle_connections", 128, 1, 10000, "limits", integer=True),
        max_connections_per_key=_num(lim, "max_connections_per_key", 96, 1, 10000, "limits", integer=True),
        poll_interval_s=_num(raw, "poll_interval_s", 5, 0.05, 3600, "config"), trusted_proxies=set(tp),
        shutdown_grace_s=_num(raw, "shutdown_grace_s", 10, 0, 600, "config"), log_level=level, audit=_audit(raw.get("audit", {})))


def load_config(path):
    try:
        with open(path, "rb") as f:
            data = f.read((1 << 20) + 1)
        if len(data) > 1 << 20:
            raise ConfigError("the config file is larger than 1 MiB")
        raw = json.loads(data)
    except OSError as e:
        raise ConfigError(f"cannot read the config file: {e.strerror}") from None
    except ValueError as e:
        raise ConfigError(f"the config file is not valid JSON: {e}") from None
    return parse_config(raw)
