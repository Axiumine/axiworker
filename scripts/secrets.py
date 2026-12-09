#!/usr/bin/env python3
"""Named secrets for Axiworker scripts: Infisical first, then the environment, then .env.

Order of lookup for one secret name:

1. Infisical, when it is configured. An Infisical value always wins. When Infisical
   is configured but cannot answer (unreachable, identity refused, secret missing,
   bad response) the call fails with the cause. It never falls back to the
   environment or to .env, because that would hide a broken setup.
2. The process environment (only when Infisical is not configured).
3. The .env file at the repository root (only when Infisical is not configured).

Connection settings come from the environment, or from a user-level file outside
the repository (default ~/.config/axiworker/infisical.env, mode 600), so they are
set once per machine:

    INFISICAL_URL            base URL of the server, https (http only on loopback)
    INFISICAL_CLIENT_ID      machine identity, universal auth
    INFISICAL_CLIENT_SECRET  machine identity secret
    INFISICAL_PROJECT_ID     project id
    INFISICAL_ENV            environment slug, for example "prod"
    INFISICAL_SECRET_PATH    folder of the secrets, default "/"
    INFISICAL_CA_FILE        optional PEM file with the CA that signs the server
    INFISICAL_API_VERSION    optional, "v4" (default) or "v3" for older servers
    INFISICAL_TIMEOUT        optional, seconds per request, default 10

A secret value is never printed or logged by this module and never appears in an
exception message. It reaches a child process only through that process's
environment (see SecretStore.child_env and the "run" command).

Standard library only. Import this file by path, not as "import secrets": the name
would shadow the standard library module of the same name.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import ssl
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from ipaddress import ip_address
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

REQUIRED_KEYS = (
    "INFISICAL_URL",
    "INFISICAL_CLIENT_ID",
    "INFISICAL_CLIENT_SECRET",
    "INFISICAL_PROJECT_ID",
    "INFISICAL_ENV",
)
OPTIONAL_KEYS = (
    "INFISICAL_SECRET_PATH",
    "INFISICAL_CA_FILE",
    "INFISICAL_API_VERSION",
    "INFISICAL_TIMEOUT",
)
CONNECTION_KEYS = REQUIRED_KEYS + OPTIONAL_KEYS

DEFAULT_TIMEOUT = 10.0
MAX_BODY = 1 << 20  # largest response read, in bytes
MAX_ERROR_DETAIL = 200  # longest server message copied into an error
MAX_DOTENV = 1 << 20

LOOPBACK_NAMES = ("localhost",)

# Error kinds, in SecretError.kind.
CONFIG = "config"  # settings missing or unusable
UNREACHABLE = "unreachable"  # no answer from the server
AUTH = "auth"  # identity or token refused
DENIED = "denied"  # identity may not read the secret
MISSING = "missing"  # secret not found
SERVER = "server"  # unexpected answer


class SecretError(Exception):
    """A secret could not be resolved. The text never holds a secret value."""

    def __init__(self, name: str, kind: str, detail: str):
        self.name = name
        self.kind = kind
        self.detail = detail
        super().__init__(f"{name}: {kind}: {detail}")


class Resolved:
    """A secret value with the place it came from. repr() hides the value."""

    __slots__ = ("name", "source", "_value")

    def __init__(self, name: str, source: str, value: str):
        self.name = name
        self.source = source
        self._value = value

    @property
    def value(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"Resolved(name={self.name!r}, source={self.source!r}, value=<hidden>)"

    __str__ = __repr__


def _scrub(text: str, hidden: tuple) -> str:
    """Remove every hidden string from text and cut it to a short single line."""
    for item in hidden:
        if item:
            text = text.replace(item, "[redacted]")
    text = "".join(c if c.isprintable() else " " for c in text)
    text = " ".join(text.split())
    if len(text) > MAX_ERROR_DETAIL:
        text = text[:MAX_ERROR_DETAIL] + "..."
    return text


def parse_env_text(text: str) -> dict:
    """Parse KEY=VALUE lines: optional "export ", "#" comments, simple quotes.

    No variable expansion, no escape processing. Lines that do not parse are skipped.
    """
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[7:].lstrip()
        key, sep, rest = line.partition("=")
        key = key.strip()
        if not sep or not key or any(c.isspace() for c in key):
            continue
        rest = rest.strip()
        if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in "\"'":
            value = rest[1:-1]
        else:
            if rest and rest[0] in "\"'":
                # an unterminated quote is not a value we can trust
                continue
            cut = rest.find(" #")
            value = (rest if cut < 0 else rest[:cut]).strip()
        values[key] = value
    return values


def _read_env_file(path: Path, what: str, must_be_private: bool) -> dict:
    """Read a KEY=VALUE file. A missing file is an empty result."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise SecretError(what, CONFIG, f"cannot stat {path}: {exc.strerror or type(exc).__name__}") from None
    if not stat.S_ISREG(info.st_mode):
        raise SecretError(what, CONFIG, f"{path} is not a regular file")
    if info.st_size > MAX_DOTENV:
        raise SecretError(what, CONFIG, f"{path} is larger than {MAX_DOTENV} bytes")
    if must_be_private and os.name == "posix":
        if info.st_mode & 0o077:
            raise SecretError(
                what, CONFIG,
                f"{path} must not be readable by group or others (run: chmod 600 {path})",
            )
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise SecretError(what, CONFIG, f"{path} must be owned by the current user")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else type(exc).__name__
        raise SecretError(what, CONFIG, f"cannot read {path}: {reason}") from None
    return parse_env_text(text)


def connection_file_path(environ) -> Path:
    """The user-level connection file: AXIWORKER_INFISICAL_FILE, else the XDG default."""
    override = environ.get("AXIWORKER_INFISICAL_FILE")
    if override:
        return Path(override)
    base = environ.get("XDG_CONFIG_HOME")
    if base and os.path.isabs(base):
        return Path(base) / "axiworker" / "infisical.env"
    home = environ.get("HOME") or os.path.expanduser("~")
    return Path(home) / ".config" / "axiworker" / "infisical.env"


def _is_loopback(host: str) -> bool:
    if host.lower() in LOOPBACK_NAMES:
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


class Connection:
    """Validated Infisical connection settings. repr() hides the client secret."""

    __slots__ = (
        "url", "client_id", "client_secret", "project_id", "environment",
        "secret_path", "ca_file", "api", "timeout",
    )

    def __init__(self, **kw):
        for key in self.__slots__:
            setattr(self, key, kw[key])

    @property
    def host(self) -> str:
        return urllib.parse.urlsplit(self.url).hostname or ""

    @property
    def origin(self) -> str:
        parts = urllib.parse.urlsplit(self.url)
        return f"{parts.scheme}://{parts.netloc}"

    def __repr__(self) -> str:
        return (
            f"Connection(url={self.url!r}, client_id={self.client_id!r}, "
            f"client_secret=<hidden>, project_id={self.project_id!r}, "
            f"environment={self.environment!r}, secret_path={self.secret_path!r})"
        )

    __str__ = __repr__


def load_connection(environ, file_path=None):
    """Return a Connection, or None when Infisical is not configured at all.

    The process environment overrides the connection file value by value. Setting
    some of the required keys but not all is an error, never "not configured".
    """
    path = Path(file_path) if file_path else connection_file_path(environ)
    from_file = _read_env_file(path, "infisical", must_be_private=True)
    merged = {k: from_file[k] for k in CONNECTION_KEYS if from_file.get(k)}
    merged.update({k: environ[k] for k in CONNECTION_KEYS if environ.get(k)})
    if not any(k in merged for k in REQUIRED_KEYS):
        return None
    absent = [k for k in REQUIRED_KEYS if k not in merged]
    if absent:
        raise SecretError("infisical", CONFIG, "incomplete settings, missing " + ", ".join(absent))

    url = merged["INFISICAL_URL"].strip().rstrip("/")
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise SecretError("infisical", CONFIG, "INFISICAL_URL is not a valid URL") from None
    if parts.scheme not in ("http", "https") or not host:
        raise SecretError("infisical", CONFIG, "INFISICAL_URL must be an http(s) URL with a host")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise SecretError("infisical", CONFIG, "INFISICAL_URL must not hold credentials, query or fragment")
    if parts.scheme == "http" and not _is_loopback(host):
        raise SecretError("infisical", CONFIG, "INFISICAL_URL must be https (http is accepted only on loopback)")

    api = merged.get("INFISICAL_API_VERSION", "v4").lower()
    if api not in ("v3", "v4"):
        raise SecretError("infisical", CONFIG, "INFISICAL_API_VERSION must be v3 or v4")
    try:
        timeout = float(merged.get("INFISICAL_TIMEOUT", DEFAULT_TIMEOUT))
    except ValueError:
        raise SecretError("infisical", CONFIG, "INFISICAL_TIMEOUT must be a number of seconds") from None
    if not 0 < timeout <= 300:
        raise SecretError("infisical", CONFIG, "INFISICAL_TIMEOUT must be between 0 and 300 seconds")
    secret_path = merged.get("INFISICAL_SECRET_PATH", "/")
    if not secret_path.startswith("/"):
        raise SecretError("infisical", CONFIG, "INFISICAL_SECRET_PATH must start with /")
    ca_file = merged.get("INFISICAL_CA_FILE")
    if ca_file and not os.path.isfile(ca_file):
        raise SecretError("infisical", CONFIG, f"INFISICAL_CA_FILE {ca_file} is not a file")
    return Connection(
        url=url,
        client_id=merged["INFISICAL_CLIENT_ID"],
        client_secret=merged["INFISICAL_CLIENT_SECRET"],
        project_id=merged["INFISICAL_PROJECT_ID"],
        environment=merged["INFISICAL_ENV"],
        secret_path=secret_path,
        ca_file=ca_file,
        api=api,
        timeout=timeout,
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it could carry the bearer token to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class InfisicalClient:
    """Universal-auth login and secret read over the Infisical REST API."""

    def __init__(self, conn: Connection):
        self._conn = conn
        self._token = None
        self._token_until = 0.0

    def _opener(self):
        handlers = [_NoRedirect()]
        if _is_loopback(self._conn.host):
            handlers.append(urllib.request.ProxyHandler({}))
        if self._conn.origin.startswith("https"):
            try:
                ctx = ssl.create_default_context(cafile=self._conn.ca_file)
            except (OSError, ssl.SSLError) as exc:
                raise SecretError("infisical", CONFIG, f"cannot load INFISICAL_CA_FILE: {type(exc).__name__}") from None
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        return urllib.request.build_opener(*handlers)

    def _call(self, name, method, path, query=None, body=None, token=None):
        """One HTTP call. Returns the decoded JSON object. Raises SecretError."""
        conn = self._conn
        url = conn.url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Accept": "application/json", "User-Agent": "axiworker-secrets"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        hidden = (conn.client_secret, token or "")
        refused = None  # (status code, short server message) of an HTTP error answer
        try:
            with self._opener().open(request, timeout=conn.timeout) as resp:
                raw = resp.read(MAX_BODY + 1)
                status = resp.status
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                err = json.loads(exc.read(4096).decode("utf-8", "replace"))
                if isinstance(err, dict) and isinstance(err.get("message"), str):
                    detail = _scrub(err["message"], hidden)
            except (ValueError, OSError):
                pass
            exc.close()
            refused = (exc.code, detail)
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, ssl.SSLCertVerificationError):
                text = "TLS certificate not accepted (" + _scrub(str(reason.verify_message or "verify failed"), hidden) + ")"
            elif isinstance(reason, (socket.timeout, TimeoutError)):
                text = f"timed out after {conn.timeout:g}s"
            elif isinstance(reason, OSError):
                text = _scrub(reason.strerror or type(reason).__name__, hidden)
            else:
                text = _scrub(str(reason), hidden)
            raise SecretError(name, UNREACHABLE, f"cannot reach {conn.origin}: {text}") from None
        except (socket.timeout, TimeoutError):
            raise SecretError(name, UNREACHABLE, f"cannot reach {conn.origin}: timed out after {conn.timeout:g}s") from None
        except (http.client.HTTPException, OSError) as exc:
            raise SecretError(name, UNREACHABLE, f"cannot reach {conn.origin}: {type(exc).__name__}") from None
        if refused is not None:
            self._raise_status(name, path, *refused)
        if status != 200:
            raise SecretError(name, SERVER, f"unexpected HTTP status {status}")
        if len(raw) > MAX_BODY:
            raise SecretError(name, SERVER, "response too large")
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise SecretError(name, SERVER, "response is not JSON") from None
        if not isinstance(obj, dict):
            raise SecretError(name, SERVER, "response is not a JSON object")
        return obj

    @staticmethod
    def _raise_status(name, path, code, detail):
        suffix = f": {detail}" if detail else ""
        is_login = path.endswith("/universal-auth/login")
        if code in (400, 401) and is_login:
            raise SecretError(name, AUTH, f"login refused (HTTP {code}), check INFISICAL_CLIENT_ID and INFISICAL_CLIENT_SECRET{suffix}")
        if code == 401:
            raise SecretError(name, AUTH, f"token refused (HTTP 401){suffix}")
        if code == 403:
            raise SecretError(name, DENIED, f"identity may not read this secret (HTTP 403){suffix}")
        if code == 404:
            raise SecretError(name, MISSING, f"not found in Infisical (HTTP 404){suffix}")
        if 300 <= code < 400:
            raise SecretError(name, SERVER, f"unexpected redirect (HTTP {code}), check INFISICAL_URL")
        raise SecretError(name, SERVER, f"HTTP {code}{suffix}")

    def _login(self, name):
        conn = self._conn
        obj = self._call(
            name, "POST", "/api/v1/auth/universal-auth/login",
            body={"clientId": conn.client_id, "clientSecret": conn.client_secret},
        )
        token = obj.get("accessToken")
        if not isinstance(token, str) or not token:
            raise SecretError(name, SERVER, "login answer holds no access token")
        lifetime = obj.get("expiresIn")
        if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)):
            lifetime = 60
        self._token = token
        self._token_until = time.monotonic() + max(float(lifetime) - 30.0, 0.0)
        return token

    def _get_token(self, name):
        if self._token and time.monotonic() < self._token_until:
            return self._token, False
        return self._login(name), True

    def fetch(self, name: str) -> str:
        """Return the value of one secret. Raises SecretError, never returns empty."""
        conn = self._conn
        quoted = urllib.parse.quote(name, safe="")
        if conn.api == "v4":
            path = f"/api/v4/secrets/{quoted}"
            query = {"projectId": conn.project_id}
        else:
            path = f"/api/v3/secrets/raw/{quoted}"
            query = {"workspaceId": conn.project_id}
        query.update({"environment": conn.environment, "secretPath": conn.secret_path})
        token, fresh = self._get_token(name)
        try:
            obj = self._call(name, "GET", path, query=query, token=token)
        except SecretError as exc:
            if exc.kind != AUTH or fresh:
                raise
            # a cached token that the server no longer accepts: log in once more
            self._token = None
            token, _ = self._get_token(name)
            obj = self._call(name, "GET", path, query=query, token=token)
        secret = obj.get("secret")
        value = secret.get("secretValue") if isinstance(secret, dict) else None
        if not isinstance(value, str):
            raise SecretError(name, SERVER, "answer holds no secret value")
        if secret.get("secretValueHidden"):
            raise SecretError(name, DENIED, "the identity may see the secret but not its value")
        if value == "":
            raise SecretError(name, MISSING, "the secret exists in Infisical but its value is empty")
        return value


class SecretStore:
    """Resolve secrets by name: Infisical, then the environment, then .env."""

    def __init__(self, environ=None, dotenv_path=None, connection_file=None):
        self._environ = os.environ if environ is None else environ
        if dotenv_path is None:
            override = self._environ.get("AXIWORKER_ENV_FILE")
            dotenv_path = override if override else REPO_ROOT / ".env"
        self._dotenv_path = Path(dotenv_path)
        self._connection_file = connection_file
        self._client = None
        self._configured = False
        self._dotenv = None

    def _infisical(self):
        """The Infisical client, or None when Infisical is not configured."""
        if not self._configured:
            conn = load_connection(self._environ, self._connection_file)
            self._client = InfisicalClient(conn) if conn else None
            self._configured = True
        return self._client

    def _dotenv_values(self):
        if self._dotenv is None:
            self._dotenv = _read_env_file(self._dotenv_path, ".env", must_be_private=False)
        return self._dotenv

    def infisical_configured(self) -> bool:
        return self._infisical() is not None

    def resolve(self, name: str) -> Resolved:
        """Find a secret. Raises SecretError, with the cause, when it cannot be found."""
        if not name or "=" in name or "\x00" in name or len(name) > 256:
            raise SecretError(name or "(empty)", CONFIG, "not a valid secret name")
        client = self._infisical()
        if client is not None:
            return Resolved(name, "infisical", client.fetch(name))
        value = self._environ.get(name)
        if value:
            return Resolved(name, "environment", value)
        value = self._dotenv_values().get(name)
        if value:
            return Resolved(name, ".env", value)
        raise SecretError(
            name, MISSING,
            "Infisical is not configured and the name is not set in the environment or in .env",
        )

    def get(self, name: str) -> str:
        return self.resolve(name).value

    def child_env(self, names, base=None) -> dict:
        """A copy of base (default: the process environment) for a child process.

        Holds the named secrets and no INFISICAL_* connection setting, so a child
        cannot reuse the machine identity.
        """
        env = {k: v for k, v in (os.environ if base is None else base).items() if not k.startswith("INFISICAL_")}
        for name in names:
            env[name] = self.get(name)
        return env


def get_secret(name: str, **kwargs) -> str:
    """Shortcut: SecretStore(**kwargs).get(name)."""
    return SecretStore(**kwargs).get(name)


def _cmd_status(store: SecretStore, args) -> int:
    environ = store._environ
    path = Path(store._connection_file) if store._connection_file else connection_file_path(environ)
    print(f"connection file: {path} ({'present' if path.exists() else 'absent'})")
    try:
        conn = load_connection(environ, store._connection_file)
    except SecretError as exc:
        print(f"infisical: not usable: {exc.detail}")
        return 1
    if conn is None:
        print("infisical: not configured; secrets come from the environment, then .env")
    else:
        print(f"infisical: configured, {conn.origin}, environment {conn.environment}, path {conn.secret_path}, API {conn.api}")
    print(f".env: {store._dotenv_path} ({'present' if store._dotenv_path.exists() else 'absent'})")
    return 0


def _cmd_check(store: SecretStore, args) -> int:
    failed = 0
    for name in args.names:
        try:
            print(f"{name}: ok ({store.resolve(name).source})")
        except SecretError as exc:
            failed += 1
            print(f"{name}: {exc.kind}: {exc.detail}")
    return 1 if failed else 0


def _cmd_run(store: SecretStore, args) -> int:
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("secrets: no command to run", file=sys.stderr)
        return 2
    try:
        env = store.child_env(args.secret)
    except SecretError as exc:
        print(f"secrets: {exc}", file=sys.stderr)
        return 1
    try:
        return subprocess.run(command, env=env, check=False).returncode
    except OSError as exc:
        print(f"secrets: cannot run {command[0]}: {exc.strerror or type(exc).__name__}", file=sys.stderr)
        return 127


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Resolve named secrets: Infisical, then environment, then .env. Values are never printed.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="show how secrets will be resolved (no values)")
    p_check = sub.add_parser("check", help="resolve names and report where each came from (no values)")
    p_check.add_argument("names", nargs="+", metavar="NAME")
    p_run = sub.add_parser("run", help="run a command with the named secrets in its environment")
    p_run.add_argument("--secret", "-s", action="append", default=[], metavar="NAME", help="secret to pass, repeatable")
    p_run.add_argument("command", nargs=argparse.REMAINDER, help="-- COMMAND [ARGS...]")
    args = parser.parse_args(argv)
    store = SecretStore()
    try:
        return {"status": _cmd_status, "check": _cmd_check, "run": _cmd_run}[args.cmd](store, args)
    except SecretError as exc:
        print(f"secrets: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
