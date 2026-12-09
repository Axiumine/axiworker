"""A fake Infisical server on 127.0.0.1 for the tests. Test data only: the values
below are made up and are not credentials of anything."""
from __future__ import annotations

import json
import socket
import threading
from urllib.parse import unquote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret-VALUE-0001"
PROJECT_ID = "test-project"
ENVIRONMENT = "prod"
ACCESS_TOKEN = "test-access-token-VALUE-0002"


class FakeInfisical:
    """Serves universal-auth login and secret read (API v4 and v3)."""

    def __init__(self, secrets=None, *, expires_in=7200, mode="ok", secret_path="/"):
        self.secrets = dict(secrets or {})
        self.expires_in = expires_in
        self.mode = mode  # ok | hang | redirect | server_error | not_json | echo_secret
        self.secret_path = secret_path
        self.requests = []  # (method, path, query dict, body dict or None, auth header)
        self.logins = 0
        self.valid_tokens = {ACCESS_TOKEN}
        self._lock = threading.Lock()
        self.release = threading.Event()  # ends a "hang" answer
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep test output quiet
                pass

            def _send(self, code, obj=None, headers=None):
                data = json.dumps(obj if obj is not None else {}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            def _record(self, body=None):
                from urllib.parse import parse_qsl, urlsplit
                parts = urlsplit(self.path)
                query = dict(parse_qsl(parts.query))
                with fake._lock:
                    fake.requests.append((self.command, parts.path, query, body, self.headers.get("Authorization")))
                return parts.path, query

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                path, _ = self._record(body)
                if fake.mode == "hang":
                    fake.release.wait(5)
                    return
                if fake.mode == "redirect":
                    self._send(302, headers={"Location": "http://127.0.0.1:1/elsewhere"})
                    return
                if fake.mode == "server_error":
                    self._send(500, {"message": "boom " + CLIENT_SECRET})
                    return
                if fake.mode == "not_json":
                    self.send_response(200)
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"nope")
                    return
                if path != "/api/v1/auth/universal-auth/login":
                    self._send(404, {"message": "no such route"})
                    return
                if body.get("clientId") == CLIENT_ID and body.get("clientSecret") == CLIENT_SECRET:
                    with fake._lock:
                        fake.logins += 1
                        fake.valid_tokens.add(ACCESS_TOKEN)
                    self._send(200, {
                        "accessToken": ACCESS_TOKEN, "expiresIn": fake.expires_in,
                        "accessTokenMaxTTL": 43200, "tokenType": "Bearer",
                    })
                else:
                    # a server may echo what it was sent; the client must not pass that on
                    self._send(401, {"message": "Invalid credentials for " + str(body.get("clientSecret"))})

            def do_GET(self):
                path, query = self._record()
                auth = self.headers.get("Authorization") or ""
                if auth != "Bearer " + ACCESS_TOKEN or ACCESS_TOKEN not in fake.valid_tokens:
                    self._send(401, {"message": "bad token " + auth})
                    return
                if path.startswith("/api/v4/secrets/"):
                    name = unquote(path[len("/api/v4/secrets/"):])
                    project = query.get("projectId")
                elif path.startswith("/api/v3/secrets/raw/"):
                    name = unquote(path[len("/api/v3/secrets/raw/"):])
                    project = query.get("workspaceId")
                else:
                    self._send(404, {"message": "no such route"})
                    return
                if fake.mode == "denied":
                    self._send(403, {"message": "forbidden"})
                    return
                if (project != PROJECT_ID or query.get("environment") != ENVIRONMENT
                        or query.get("secretPath") != fake.secret_path or name not in fake.secrets):
                    self._send(404, {"message": f"Secret with name '{name}' not found"})
                    return
                value = fake.secrets[name]
                self._send(200, {"secret": {
                    "id": "x", "secretKey": name, "secretValue": value,
                    "secretValueHidden": False, "environment": ENVIRONMENT, "secretPath": fake.secret_path,
                }})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def settings(self, **override):
        """Connection settings that match this server."""
        values = {
            "INFISICAL_URL": self.url,
            "INFISICAL_CLIENT_ID": CLIENT_ID,
            "INFISICAL_CLIENT_SECRET": CLIENT_SECRET,
            "INFISICAL_PROJECT_ID": PROJECT_ID,
            "INFISICAL_ENV": ENVIRONMENT,
            "INFISICAL_SECRET_PATH": self.secret_path,
        }
        values.update(override)
        return values


def closed_port_url():
    """A loopback URL where nothing listens."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"
