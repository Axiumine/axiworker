#!/usr/bin/python3 -I
"""Read, check and apply /etc/axiworker/axiworker.conf (used by install-axiworker.sh).

    axiworker-config.py CONFIG --env                      print every key as KEY=VALUE (defaults filled in, values checked)
    axiworker-config.py CONFIG --render TEMPLATE [OUT]    fill the @KEY@ placeholders of TEMPLATE, write to OUT or stdout
    axiworker-config.py CONFIG --apply-limits JSON OUT    copy an existing dispatcher config.json to OUT with only the limit keys
                                                          (MAX_QUEUE ... MAX_CONNECTIONS_PER_KEY, and MODEL_PARALLEL as queues.LIGHT.parallel)
                                                          set from CONFIG; every other setting stays
    axiworker-config.py --keys                            print the names of all keys

The config file is KEY=VALUE, one per line; '#' starts a comment line; an optional pair of single or double quotes around the value is
removed. Nothing is expanded or executed: no $VAR, no `command`, no export. An unknown key, a value of the wrong shape and a
missing required key are errors (a typo must not silently fall back to a default). Values are limited to characters that are safe
in a systemd unit, in JSON and on a shell command line, so the installer can pass them around without quoting problems.
Standard library only.
"""
import grp
import ipaddress
import json
import os
import re
import sys

PATH_RE = re.compile(r"^/[A-Za-z0-9._+=,/-]*$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
DEVICE_RE = re.compile(r"^[A-Za-z0-9,_-]{1,200}$")
STATE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)?$")
LOCALURL_RE = re.compile(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}$")
PLACEHOLDER_RE = re.compile(r"@([A-Z][A-Z0-9_]*)@")
COND_RE = re.compile(r"^@@(?:IF ([A-Z][A-Z0-9_]*)|(ELSE)|(END))@@\s*$")

# name: (default, kind, description). default None = required; a callable default is derived from the other values.
# Order is the order of axiworker.conf.example.
ENGINE_KINDS = ("llamacpp", "vllm", "sglang", "trtllm", "generic")   # the adapters of exporter/axiworker_exporter.py
NOT_USED = "/not-used"   # MODEL_FILE and ENGINE_BIN of an ENGINE_KIND other than llamacpp: only the gpu step reads them, and that step is llama.cpp only
KEYS = [
    ("MODEL_FILE", None, "path", "GGUF model file (llama.cpp only)"),
    ("ENGINE_BIN", None, "path", "llama.cpp llama-server binary (built with CUDA) (llama.cpp only)"),
    ("ENGINE_KEY_FILE", None, "path", "file with the model's own API key, one line (root-only; the unit reads it through LoadCredential=)"),
    ("MODEL_ALIAS", "bonsai-8b-q1", "name", "model name clients send"),
    ("MODEL_PORT", "8091", "port", "model port on 127.0.0.1"),
    ("ENGINE_KIND", "llamacpp", "enum:" + "|".join(ENGINE_KINDS), "inference engine the metrics exporter reads; the installer's model unit (gpu step) starts llama.cpp only"),
    ("ENGINE_URL", lambda v: "http://127.0.0.1:" + v["MODEL_PORT"], "localurl", "base URL of the engine's HTTP server for the metrics exporter (local address only: the unit allows no other)"),
    ("MODEL_CONTEXT", "16384", "int:512:2097152", "context of each slot (the unit starts llama-server with -c MODEL_CONTEXT x MODEL_PARALLEL)"),
    ("MODEL_PARALLEL", "1", "int:1:16", "requests the model serves at once (llama-server -np) = the dispatcher's queues.LIGHT.parallel; 1 = one at a time"),
    ("MODEL_THREADS", "4", "int:1:256", "CPU threads (llama-server -t); the GPU does the work"),
    ("MODEL_REASONING", "auto", "enum:auto|on|off", "thinking of the model (llama-server --reasoning); auto leaves the flag out (the engine decides from the chat template), off is for models that think by default"),
    ("MODEL_USER", "axiworker-llm", "user", "system user that runs the model (created when missing)"),
    ("GPU_DEVICE", "0", "device", "CUDA_VISIBLE_DEVICES of the model unit"),
    ("GPU_GROUPS", lambda v: " ".join(g for g in ("video", "render") if _group_exists(g)), "groups", "groups the model user needs for the GPU (default: video and render, those that exist)"),
    ("ENGINE_LIB_PATH", lambda v: os.path.dirname(v["ENGINE_BIN"]) + ":/usr/local/cuda/lib64", "pathlist", "LD_LIBRARY_PATH of the model unit (default: the engine's folder and the CUDA libraries)"),
    ("MIN_DECODE_TPS", "60", "int:1:100000", "the installer's probe fails below this many tokens/s (the CPU stays well under it)"),
    ("QUEUE_PORT", "8090", "port", "dispatcher (queue) port on 127.0.0.1"),
    ("SERVICE_USER", "llmdisp", "user", "system user that runs the dispatcher (created when missing)"),
    ("DISPATCHER_DIR", "/opt/axiworker/dispatcher", "path", "where the dispatcher code is installed"),
    ("DISPATCHER_CONF_DIR", "/etc/axiworker/dispatcher", "path", "dispatcher config and key copies (root:SERVICE_USER, 0750)"),
    ("STATE_NAME", "axiworker/dispatcher", "statename", "StateDirectory= of the dispatcher unit (below /var/lib; one level of sub-folder allowed)"),
    ("AUDIT", "no", "bool", "yes = the dispatcher writes its audit log and request log to PostgreSQL (see docs/install.md)"),
    ("AUDIT_HOST", "", "iporempty", "PostgreSQL server as an IP address (the unit allows no DNS); required when AUDIT=yes"),
    ("AUDIT_PORT", "5432", "port", "PostgreSQL port"),
    ("AUDIT_DBNAME", "llm_dispatcher", "name", "PostgreSQL database"),
    ("AUDIT_USER", "llm_dispatcher", "name", "PostgreSQL writer login"),
    ("AUDIT_REQUEST_LOG", "no", "bool", "yes = also one row per finished request in dispatcher.request_log (needs part 4 of dispatcher/schema.sql)"),
    ("AUDIT_PASS_FILE", lambda v: v["DISPATCHER_CONF_DIR"] + "/dispatcher-pg.pass", "path", "file with the database writer's password, root-only (the unit hands it to the service under the file's own name)"),
    ("AUDIT_CA_FILE", lambda v: v["DISPATCHER_CONF_DIR"] + "/db-ca.crt", "path", "the database server's CA or certificate, root-only (the unit hands it to the service under the file's own name)"),
    ("CLIENT_KEY_FILE", "/etc/axiworker/key", "path", "key the Claude sessions send (the MCP client reads this path by default); created when missing"),
    ("CLIENT_USER", "", "userorempty", "user whose ~/.config/axiworker/config.json is pointed at the queue (default: the user who ran sudo)"),
    ("EXPORTER_DIR", "/opt/axiworker/exporter", "path", "where the metrics exporter is installed"),
    ("TEXTFILE_DIR", "/var/lib/node_exporter/textfile", "path", "node_exporter textfile collector directory"),
    ("MAX_QUEUE", "200", "int:1:100000", "most requests waiting in the queue, all callers together (more get 429)"),
    ("CLIENT_MAX_QUEUE", "32", "int:1:100000", "most queued requests of one X-Client-Id (a session)"),
    ("KEY_MAX_QUEUE", "150", "int:1:100000", "most queued requests of all callers that use one key file"),
    ("CLASS3_MAX_QUEUE", "100", "int:1:100000", "most queued requests of priority class 3 (batch: clients)"),
    ("MAX_TOKENS", "4096", "int:1:1048576", "most tokens one request may ask the model to generate"),
    ("MAX_CONNECTIONS", "1024", "int:1:10000", "open connections of the dispatcher, all callers together"),
    ("MAX_CONNECTIONS_PER_KEY", "96", "int:1:10000", "POST requests of one key file in flight at once (more get 429); keep the number of key files times this below MAX_CONNECTIONS"),
    ("BACKUP_DIR", "/var/backups/axiworker", "path", "where the installer keeps what it replaced (for --rollback)"),
]
NAMES = [k[0] for k in KEYS]


def _group_exists(name):
    try:
        grp.getgrnam(name)
        return True
    except KeyError:
        return False


class ConfigError(Exception):
    pass


def check_value(key, kind, value):
    """Return the checked value or raise ConfigError."""
    if kind == "path":
        if not PATH_RE.match(value) or "//" in value or "/../" in value + "/" or value.endswith("/.."):
            raise ConfigError("%s: %r is not an absolute path made of letters, digits and . _ + = , - /" % (key, value))
    elif kind == "pathlist":
        parts = value.split(":")
        if not all(p and PATH_RE.match(p) and "/../" not in p + "/" for p in parts):
            raise ConfigError("%s: %r is not a colon-separated list of absolute paths" % (key, value))
    elif kind == "name":
        if not NAME_RE.match(value):
            raise ConfigError("%s: %r is not a plain name (letters, digits, . _ -)" % (key, value))
    elif kind == "statename":
        if not STATE_RE.match(value) or ".." in value:
            raise ConfigError("%s: %r is not a name below /var/lib (letters, digits, . _ - and at most one /)" % (key, value))
    elif kind.startswith("enum:"):
        if value not in kind[5:].split("|"):
            raise ConfigError("%s: %r must be one of %s" % (key, value, ", ".join(kind[5:].split("|"))))
    elif kind == "localurl":
        if not LOCALURL_RE.match(value) or not 1 <= int(value.rsplit(":", 1)[1]) <= 65535:
            raise ConfigError("%s: %r must look like http://127.0.0.1:PORT (host 127.0.0.1, localhost or [::1], with a port, no path: "
                              "the metrics unit may only talk to the local machine)" % (key, value))
    elif kind == "bool":
        if value not in ("yes", "no"):
            raise ConfigError("%s: %r must be yes or no" % (key, value))
    elif kind == "iporempty":
        if value:
            try:
                value = str(ipaddress.ip_address(value))
            except ValueError:
                raise ConfigError("%s: %r is not an IP address (the dispatcher unit allows no DNS lookups)" % (key, value))
    elif kind == "user":
        if not USER_RE.match(value):
            raise ConfigError("%s: %r is not a valid user name" % (key, value))
    elif kind == "userorempty":
        if value and not USER_RE.match(value):
            raise ConfigError("%s: %r is not a valid user name" % (key, value))
    elif kind == "port":
        if not value.isdigit() or not 1 <= int(value) <= 65535:
            raise ConfigError("%s: %r is not a port (1-65535)" % (key, value))
        value = str(int(value))
    elif kind.startswith("int:"):
        _, lo, hi = kind.split(":")
        if not value.isdigit() or not int(lo) <= int(value) <= int(hi):
            raise ConfigError("%s: %r is not a whole number from %s to %s" % (key, value, lo, hi))
        value = str(int(value))
    elif kind == "device":
        if not DEVICE_RE.match(value):
            raise ConfigError("%s: %r is not a GPU index list or id" % (key, value))
    elif kind == "groups":
        if not all(USER_RE.match(g) for g in value.split()):
            raise ConfigError("%s: %r is not a list of group names separated by spaces" % (key, value))
    else:  # pragma: no cover - a mistake in KEYS above
        raise ConfigError("internal: unknown kind %s" % kind)
    return value


def parse_file(path):
    """The raw KEY=VALUE pairs of the file, without defaults."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError as e:
        raise ConfigError("cannot read %s: %s" % (path, e.strerror or e))
    raw = {}
    for n, line in enumerate(lines, 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if "=" not in s:
            raise ConfigError("%s line %d: expected KEY=VALUE" % (path, n))
        key, value = s.split("=", 1)
        key, value = key.strip(), value.strip()
        if key not in NAMES:
            raise ConfigError("%s line %d: unknown key %s (known keys: --keys)" % (path, n, key))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key in raw:
            raise ConfigError("%s line %d: %s is set twice" % (path, n, key))
        raw[key] = value
    return raw


def load(path):
    """All keys with defaults filled in and every value checked, as an ordered dict."""
    raw = parse_file(path)
    out = {}
    other_engine = raw.get("ENGINE_KIND", "llamacpp") not in ("", "llamacpp")   # a bad value is reported when ENGINE_KIND itself is checked
    for key, default, kind, _desc in KEYS:
        if key in raw and raw[key] != "":
            value = raw[key]
        elif key in raw and raw[key] == "" and kind == "userorempty":
            value = ""
        elif default is None and other_engine and key in ("MODEL_FILE", "ENGINE_BIN"):
            value = NOT_USED
        elif default is None:
            raise ConfigError("%s is required (see axiworker.conf.example)" % key)
        else:
            value = default(out) if callable(default) else default
        out[key] = check_value(key, kind, value)
    if out["AUDIT"] == "yes" and not out["AUDIT_HOST"]:
        raise ConfigError("AUDIT_HOST is required when AUDIT=yes")
    if out["AUDIT_REQUEST_LOG"] == "yes" and out["AUDIT"] != "yes":
        raise ConfigError("AUDIT_REQUEST_LOG=yes needs AUDIT=yes")
    for key in ("AUDIT_PASS_FILE", "AUDIT_CA_FILE"):   # the file name is the credential name in the unit and in config.json
        if not NAME_RE.match(os.path.basename(out[key])):
            raise ConfigError("%s: %r must end in a plain file name (letters, digits, . _ -)" % (key, out[key]))
    if out["AUDIT"] == "yes" and os.path.basename(out["AUDIT_PASS_FILE"]) == os.path.basename(out["AUDIT_CA_FILE"]):
        raise ConfigError("AUDIT_PASS_FILE and AUDIT_CA_FILE must have different file names (each is one credential of the unit)")
    return out


def derived(values):
    """The checked values plus the names under which the unit hands the two audit files to the service ($CREDENTIALS_DIRECTORY/NAME)."""
    out = dict(values)
    out["AUDIT_PASS_NAME"] = os.path.basename(values["AUDIT_PASS_FILE"])
    out["AUDIT_CA_NAME"] = os.path.basename(values["AUDIT_CA_FILE"])
    out["MODEL_REASONING_ARG"] = "" if values["MODEL_REASONING"] == "auto" else " --reasoning " + values["MODEL_REASONING"]   # no flag for auto: an older llama-server may not know it
    out["MODEL_CONTEXT_TOTAL"] = str(int(values["MODEL_CONTEXT"]) * int(values["MODEL_PARALLEL"]))   # llama-server -c is shared by all slots
    return out


def render(template_text, values):
    """Fill @KEY@ placeholders and keep or drop the lines between @@IF KEY@@ [@@ELSE@@] @@END@@ (KEY is a yes/no key; the marker
    lines themselves never reach the output; blocks may be nested)."""
    def sub(m):
        if m.group(1) not in values:
            raise ConfigError("template uses the unknown placeholder @%s@" % m.group(1))
        return values[m.group(1)]

    out, stack = [], []   # stack of [condition, in_else]
    for line in template_text.splitlines(keepends=True):
        m = COND_RE.match(line.rstrip("\r\n"))
        if m:
            if m.group(1):
                if m.group(1) not in values or values[m.group(1)] not in ("yes", "no"):
                    raise ConfigError("@@IF %s@@: not a yes/no key" % m.group(1))
                stack.append([values[m.group(1)] == "yes", False])
            elif m.group(2):
                if not stack or stack[-1][1]:
                    raise ConfigError("@@ELSE@@ without a matching @@IF@@")
                stack[-1][1] = True
            else:
                if not stack:
                    raise ConfigError("@@END@@ without a matching @@IF@@")
                stack.pop()
            continue
        if all(cond != in_else for cond, in_else in stack):
            out.append(PLACEHOLDER_RE.sub(sub, line))
    if stack:
        raise ConfigError("@@IF@@ without @@END@@")
    return "".join(out)


LIMIT_MAP = [  # conf key -> (path in config.json)
    ("MAX_QUEUE", ("queues", "LIGHT", "max_queue")),
    ("CLIENT_MAX_QUEUE", ("queues", "LIGHT", "client_max_queue")),
    ("KEY_MAX_QUEUE", ("queues", "LIGHT", "key_max_queue")),
    ("CLASS3_MAX_QUEUE", ("queues", "LIGHT", "class_max_queue", "3")),
    ("MAX_TOKENS", ("queues", "LIGHT", "max_tokens")),
    ("MODEL_PARALLEL", ("queues", "LIGHT", "parallel")),
    ("MAX_CONNECTIONS", ("limits", "max_connections")),
    ("MAX_CONNECTIONS_PER_KEY", ("limits", "max_connections_per_key")),
]


KEY_DEFAULT_WHEN_MISSING = {"MODEL_PARALLEL": 1}   # a missing key of config.json means this: it is not written when the conf asks for it


def apply_limits(config, values):
    """Set the limit keys of a loaded dispatcher config.json (a dict) from the checked values; return the keys that changed."""
    changed = []
    for key, path in LIMIT_MAP:
        node = config
        for part in path[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise ConfigError("config.json: %s is not an object" % part)
        new = int(values[key])
        if path[-1] not in node and KEY_DEFAULT_WHEN_MISSING.get(key) == new:
            continue
        if node.get(path[-1]) != new:
            changed.append("%s: %s -> %d" % (".".join(path), node.get(path[-1], "default"), new))
            node[path[-1]] = new
    return changed


def main(argv):
    if argv == ["--keys"]:
        print("\n".join(NAMES))
        return 0
    if len(argv) < 2 or argv[1] not in ("--env", "--render", "--apply-limits"):
        sys.stderr.write(__doc__)
        return 2
    try:
        values = load(argv[0])
        if argv[1] == "--env":
            for k in NAMES:
                print("%s=%s" % (k, values[k]))
            return 0
        if argv[1] == "--apply-limits":
            if len(argv) != 4:
                sys.stderr.write(__doc__)
                return 2
            with open(argv[2], encoding="utf-8") as f:
                config = json.load(f)
            changed = apply_limits(config, values)
            fd = os.open(argv[3], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(config, f, indent=2)
                f.write("\n")
            sys.stderr.write("limits: %s\n" % ("; ".join(changed) if changed else "already as in the config file"))
            return 0
        if len(argv) not in (3, 4):
            sys.stderr.write(__doc__)
            return 2
        with open(argv[2], encoding="utf-8") as f:
            text = render(f.read(), derived(values))
        if argv[2].endswith(".json.in"):
            json.loads(text)  # a rendered JSON config that does not parse is a template or value bug: stop here
        if len(argv) == 4:
            fd = os.open(argv[3], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
        else:
            sys.stdout.write(text)
        return 0
    except (ConfigError, ValueError, OSError) as e:
        sys.stderr.write("axiworker config: %s\n" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
