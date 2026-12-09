"""Tests for scripts/secrets.py against a fake Infisical server on 127.0.0.1."""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import traceback
import unittest
from pathlib import Path

import fake_infisical as fake
from support import SCRIPTS_DIR, load_script

sec = load_script("axiworker_secrets", "secrets.py")

VALUE = "qodana-token-VALUE-7f3a91"  # made-up test value
OTHER_VALUE = "from-the-environment-VALUE-11"
DOTENV_VALUE = "from-dotenv-VALUE-22"
ALL_HIDDEN = (VALUE, OTHER_VALUE, DOTENV_VALUE, fake.CLIENT_SECRET, fake.ACCESS_TOKEN)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.dotenv = self.tmp / ".env"
        self.conn_file = self.tmp / "infisical.env"
        self.servers = []

    def server(self, secrets=None, **kw):
        srv = fake.FakeInfisical(secrets if secrets is not None else {"QODANA_TOKEN": VALUE}, **kw).start()
        self.addCleanup(srv.stop)
        self.servers.append(srv)
        return srv

    def environ(self, **extra):
        env = {"HOME": str(self.tmp), "PATH": os.environ.get("PATH", "")}
        env.update(extra)
        return env

    def store(self, environ=None, **kw):
        kw.setdefault("dotenv_path", self.dotenv)
        kw.setdefault("connection_file", self.conn_file)
        return sec.SecretStore(environ=self.environ() if environ is None else environ, **kw)

    def write_private(self, path, text, mode=0o600):
        path.write_text(text, encoding="utf-8")
        os.chmod(path, mode)

    def assertNoSecret(self, text, hidden=ALL_HIDDEN):
        for item in hidden:
            self.assertNotIn(item, text)

    def assertRaisesKind(self, kind, func, *args):
        with self.assertRaises(sec.SecretError) as ctx:
            func(*args)
        self.assertEqual(ctx.exception.kind, kind, str(ctx.exception))
        text = "".join(traceback.format_exception(ctx.exception)) + repr(ctx.exception) + str(ctx.exception)
        self.assertNoSecret(text)
        return ctx.exception


class InfisicalFetch(Base):
    def test_login_and_fetch_v4(self):
        srv = self.server()
        got = self.store(self.environ(**srv.settings())).resolve("QODANA_TOKEN")
        self.assertEqual((got.value, got.source), (VALUE, "infisical"))
        login, read = srv.requests
        self.assertEqual(login[:2], ("POST", "/api/v1/auth/universal-auth/login"))
        self.assertEqual(login[3], {"clientId": fake.CLIENT_ID, "clientSecret": fake.CLIENT_SECRET})
        self.assertIsNone(login[4])
        self.assertEqual(read[:2], ("GET", "/api/v4/secrets/QODANA_TOKEN"))
        self.assertEqual(read[2], {"projectId": fake.PROJECT_ID, "environment": fake.ENVIRONMENT, "secretPath": "/"})
        self.assertEqual(read[4], "Bearer " + fake.ACCESS_TOKEN)

    def test_fetch_v3_and_secret_path(self):
        srv = self.server(secret_path="/ci/quality")
        env = self.environ(**srv.settings(INFISICAL_API_VERSION="v3"))
        self.assertEqual(self.store(env).get("QODANA_TOKEN"), VALUE)
        read = srv.requests[1]
        self.assertEqual(read[1], "/api/v3/secrets/raw/QODANA_TOKEN")
        self.assertEqual(read[2]["workspaceId"], fake.PROJECT_ID)
        self.assertEqual(read[2]["secretPath"], "/ci/quality")

    def test_name_is_quoted_in_the_path(self):
        srv = self.server({"A/B C": "x-value"})
        self.assertEqual(self.store(self.environ(**srv.settings())).get("A/B C"), "x-value")
        self.assertEqual(srv.requests[1][1], "/api/v4/secrets/A%2FB%20C")

    def test_wrong_identity(self):
        srv = self.server()
        bad = "wrong-client-secret-9d1"
        exc = self.assertRaisesKind(
            sec.AUTH, self.store(self.environ(**srv.settings(INFISICAL_CLIENT_SECRET=bad))).get, "QODANA_TOKEN")
        self.assertNotIn(bad, str(exc))  # the server echoed it; the client must not
        self.assertEqual(len(srv.requests), 1)  # no secret read after a failed login

    def test_unreachable_does_not_fall_back(self):
        env = self.environ(**self.server().settings(INFISICAL_URL=fake.closed_port_url()), QODANA_TOKEN=OTHER_VALUE)
        self.write_private(self.dotenv, f"QODANA_TOKEN={DOTENV_VALUE}\n")
        self.assertRaisesKind(sec.UNREACHABLE, self.store(env).get, "QODANA_TOKEN")

    def test_timeout_is_unreachable(self):
        srv = self.server(mode="hang")
        env = self.environ(**srv.settings(INFISICAL_TIMEOUT="0.3"))
        exc = self.assertRaisesKind(sec.UNREACHABLE, self.store(env).get, "QODANA_TOKEN")
        self.assertIn("timed out", str(exc))

    def test_https_to_a_plain_server_is_unreachable(self):
        srv = self.server()
        env = self.environ(**srv.settings(INFISICAL_URL=srv.url.replace("http://", "https://")))
        self.assertRaisesKind(sec.UNREACHABLE, self.store(env).get, "QODANA_TOKEN")

    def test_missing_secret_does_not_fall_back(self):
        srv = self.server({"OTHER": "x-value"})
        env = self.environ(**srv.settings(), QODANA_TOKEN=OTHER_VALUE)
        self.write_private(self.dotenv, f"QODANA_TOKEN={DOTENV_VALUE}\n")
        exc = self.assertRaisesKind(sec.MISSING, self.store(env).get, "QODANA_TOKEN")
        self.assertIn("not found in Infisical", str(exc))

    def test_wrong_environment_slug_is_missing(self):
        srv = self.server()
        self.assertRaisesKind(sec.MISSING, self.store(self.environ(**srv.settings(INFISICAL_ENV="dev"))).get, "QODANA_TOKEN")

    def test_denied(self):
        srv = self.server(mode="denied")
        self.assertRaisesKind(sec.DENIED, self.store(self.environ(**srv.settings())).get, "QODANA_TOKEN")

    def test_empty_value_in_infisical_is_an_error(self):
        srv = self.server({"QODANA_TOKEN": ""})
        env = self.environ(**srv.settings(), QODANA_TOKEN=OTHER_VALUE)
        self.assertRaisesKind(sec.MISSING, self.store(env).get, "QODANA_TOKEN")

    def test_server_error_text_is_scrubbed(self):
        srv = self.server(mode="server_error")
        exc = self.assertRaisesKind(sec.SERVER, self.store(self.environ(**srv.settings())).get, "QODANA_TOKEN")
        self.assertIn("HTTP 500", str(exc))
        self.assertIn("[redacted]", str(exc))

    def test_answer_that_is_not_json(self):
        srv = self.server(mode="not_json")
        self.assertRaisesKind(sec.SERVER, self.store(self.environ(**srv.settings())).get, "QODANA_TOKEN")

    def test_redirect_is_refused(self):
        srv = self.server(mode="redirect")
        exc = self.assertRaisesKind(sec.SERVER, self.store(self.environ(**srv.settings())).get, "QODANA_TOKEN")
        self.assertIn("redirect", str(exc))

    def test_one_login_serves_several_secrets(self):
        srv = self.server({"A_KEY": "a-value", "B_KEY": "b-value"})
        store = self.store(self.environ(**srv.settings()))
        self.assertEqual((store.get("A_KEY"), store.get("B_KEY")), ("a-value", "b-value"))
        self.assertEqual(srv.logins, 1)

    def test_expired_token_logs_in_again(self):
        srv = self.server({"A_KEY": "a-value", "B_KEY": "b-value"}, expires_in=0)
        store = self.store(self.environ(**srv.settings()))
        store.get("A_KEY")
        store.get("B_KEY")
        self.assertEqual(srv.logins, 2)

    def test_token_revoked_on_the_server_logs_in_once_more(self):
        srv = self.server({"A_KEY": "a-value", "B_KEY": "b-value"})
        store = self.store(self.environ(**srv.settings()))
        store.get("A_KEY")
        srv.valid_tokens.clear()
        self.assertEqual(store.get("B_KEY"), "b-value")
        self.assertEqual(srv.logins, 2)


class Precedence(Base):
    def test_infisical_beats_environment_and_dotenv(self):
        srv = self.server()
        env = self.environ(**srv.settings(), QODANA_TOKEN=OTHER_VALUE)
        self.write_private(self.dotenv, f"QODANA_TOKEN={DOTENV_VALUE}\n")
        got = self.store(env).resolve("QODANA_TOKEN")
        self.assertEqual((got.value, got.source), (VALUE, "infisical"))

    def test_environment_beats_dotenv(self):
        self.write_private(self.dotenv, f"QODANA_TOKEN={DOTENV_VALUE}\n")
        got = self.store(self.environ(QODANA_TOKEN=OTHER_VALUE)).resolve("QODANA_TOKEN")
        self.assertEqual((got.value, got.source), (OTHER_VALUE, "environment"))

    def test_dotenv_when_nothing_else(self):
        self.write_private(self.dotenv, f"# comment\nexport QODANA_TOKEN='{DOTENV_VALUE}'\n")
        got = self.store().resolve("QODANA_TOKEN")
        self.assertEqual((got.value, got.source), (DOTENV_VALUE, ".env"))

    def test_nothing_found_names_the_places_searched(self):
        exc = self.assertRaisesKind(sec.MISSING, self.store().get, "QODANA_TOKEN")
        self.assertIn("Infisical is not configured", str(exc))

    def test_empty_environment_value_counts_as_unset(self):
        self.write_private(self.dotenv, f"QODANA_TOKEN={DOTENV_VALUE}\n")
        self.assertEqual(self.store(self.environ(QODANA_TOKEN="")).get("QODANA_TOKEN"), DOTENV_VALUE)

    def test_invalid_names(self):
        for name in ("", "A=B", "A\x00B"):
            self.assertRaisesKind(sec.CONFIG, self.store().get, name)


class Configuration(Base):
    def test_partial_settings_are_an_error_not_unconfigured(self):
        env = self.environ(INFISICAL_URL="https://infisical.example.com", QODANA_TOKEN=OTHER_VALUE)
        exc = self.assertRaisesKind(sec.CONFIG, self.store(env).get, "QODANA_TOKEN")
        for key in ("INFISICAL_CLIENT_ID", "INFISICAL_CLIENT_SECRET", "INFISICAL_PROJECT_ID", "INFISICAL_ENV"):
            self.assertIn(key, str(exc))

    def test_optional_keys_alone_do_not_configure_infisical(self):
        env = self.environ(INFISICAL_SECRET_PATH="/x", QODANA_TOKEN=OTHER_VALUE)
        self.assertEqual(self.store(env).resolve("QODANA_TOKEN").source, "environment")

    def test_connection_file(self):
        srv = self.server()
        lines = "".join(f"{k}={v}\n" for k, v in srv.settings().items())
        self.write_private(self.conn_file, "# once per machine\n" + lines)
        self.assertEqual(self.store().resolve("QODANA_TOKEN").source, "infisical")

    def test_connection_file_must_be_private(self):
        srv = self.server()
        lines = "".join(f"{k}={v}\n" for k, v in srv.settings().items())
        self.write_private(self.conn_file, lines, mode=0o644)
        exc = self.assertRaisesKind(sec.CONFIG, self.store(self.environ(QODANA_TOKEN=OTHER_VALUE)).get, "QODANA_TOKEN")
        self.assertIn("chmod 600", str(exc))
        self.assertEqual(srv.requests, [])  # nothing was sent with a loose file

    def test_environment_overrides_connection_file(self):
        srv = self.server()
        good = srv.settings()
        broken = dict(good, INFISICAL_ENV="staging")
        self.write_private(self.conn_file, "".join(f"{k}={v}\n" for k, v in broken.items()))
        env = self.environ(INFISICAL_ENV=fake.ENVIRONMENT)
        self.assertEqual(self.store(env).get("QODANA_TOKEN"), VALUE)

    def test_default_connection_file_location(self):
        env = {"HOME": "/h"}
        self.assertEqual(sec.connection_file_path(env), Path("/h/.config/axiworker/infisical.env"))
        self.assertEqual(sec.connection_file_path({"HOME": "/h", "XDG_CONFIG_HOME": "/x"}), Path("/x/axiworker/infisical.env"))
        self.assertEqual(sec.connection_file_path({"AXIWORKER_INFISICAL_FILE": "/y/f.env"}), Path("/y/f.env"))

    def test_http_only_on_loopback(self):
        base = self.environ(INFISICAL_CLIENT_ID="a", INFISICAL_CLIENT_SECRET="b", INFISICAL_PROJECT_ID="c", INFISICAL_ENV="d")
        for url in ("http://infisical.example.com", "http://192.0.2.10:8080"):
            self.assertRaisesKind(sec.CONFIG, self.store(dict(base, INFISICAL_URL=url)).get, "X")
        for url in ("ftp://infisical.example.com", "https://", "https://user:pw@infisical.example.com", "https://h/?q=1", "not a url"):
            self.assertRaisesKind(sec.CONFIG, self.store(dict(base, INFISICAL_URL=url)).get, "X")
        conn = sec.load_connection(dict(base, INFISICAL_URL="https://infisical.example.com/"), self.conn_file)
        self.assertEqual(conn.url, "https://infisical.example.com")
        self.assertIsNotNone(sec.load_connection(dict(base, INFISICAL_URL="http://localhost:8080"), self.conn_file))
        self.assertIsNotNone(sec.load_connection(dict(base, INFISICAL_URL="http://[::1]:8080"), self.conn_file))

    def test_bad_option_values(self):
        srv = self.server()
        for key, value in (("INFISICAL_API_VERSION", "v9"), ("INFISICAL_TIMEOUT", "soon"), ("INFISICAL_TIMEOUT", "0"),
                           ("INFISICAL_SECRET_PATH", "no-slash"), ("INFISICAL_CA_FILE", str(self.tmp / "absent.pem"))):
            env = self.environ(**srv.settings(**{key: value}))
            self.assertRaisesKind(sec.CONFIG, self.store(env).get, "QODANA_TOKEN")

    def test_dotenv_that_is_a_directory(self):
        self.dotenv.mkdir()
        self.assertRaisesKind(sec.CONFIG, self.store().get, "QODANA_TOKEN")

    def test_parse_env_text(self):
        text = "\n".join([
            "# comment", "", "A=1", "export B=two words", "C = spaced", 'D="quoted # not a comment"',
            "E='single'", "F=value # trailing comment", "G=", "H=\"unterminated", "bad line", "=novalue", "A=last",
            "URL=https://example.com/a?x=1#frag",
        ])
        got = sec.parse_env_text(text)
        self.assertEqual(got, {
            "A": "last", "B": "two words", "C": "spaced", "D": "quoted # not a comment", "E": "single",
            "F": "value", "G": "", "URL": "https://example.com/a?x=1#frag",
        })


class NoLeaks(Base):
    def test_repr_hides_values(self):
        srv = self.server()
        store = self.store(self.environ(**srv.settings()))
        resolved = store.resolve("QODANA_TOKEN")
        self.assertNoSecret(repr(resolved) + str(resolved))
        conn = sec.load_connection(self.environ(**srv.settings()), self.conn_file)
        self.assertNoSecret(repr(conn) + str(conn))

    def test_child_env(self):
        srv = self.server()
        base = {"KEEP": "1", "INFISICAL_CLIENT_ID": "x", "INFISICAL_CLIENT_SECRET": fake.CLIENT_SECRET}
        env = self.store(self.environ(**srv.settings())).child_env(["QODANA_TOKEN"], base=base)
        self.assertEqual(env, {"KEEP": "1", "QODANA_TOKEN": VALUE})

    def run_cli(self, *args, extra_env=None):
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.tmp), "AXIWORKER_ENV_FILE": str(self.dotenv)}
        env.update(extra_env or {})
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPTS_DIR / "secrets.py"), *args],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )

    def test_cli_check_and_status_print_no_values(self):
        srv = self.server()
        self.write_private(self.dotenv, f"DOT_ONLY={DOTENV_VALUE}\n")
        done = self.run_cli("check", "QODANA_TOKEN", "NOT_THERE", extra_env=srv.settings())
        out = done.stdout + done.stderr
        self.assertEqual(done.returncode, 1)
        self.assertIn("QODANA_TOKEN: ok (infisical)", out)
        self.assertIn("NOT_THERE: missing", out)
        self.assertNoSecret(out)
        done = self.run_cli("status", extra_env=srv.settings())
        self.assertEqual(done.returncode, 0)
        self.assertIn("infisical: configured", done.stdout)
        self.assertNoSecret(done.stdout + done.stderr)

    def test_cli_errors_print_no_values(self):
        srv = self.server()
        cases = [
            srv.settings(INFISICAL_CLIENT_SECRET="wrong-client-secret-9d1"),
            srv.settings(INFISICAL_URL=fake.closed_port_url()),
            dict(srv.settings(), INFISICAL_PROJECT_ID="other"),
        ]
        for settings in cases:
            done = self.run_cli("run", "-s", "QODANA_TOKEN", "--", sys.executable, "-c", "pass",
                                extra_env=dict(settings, QODANA_TOKEN=OTHER_VALUE))
            self.assertEqual(done.returncode, 1, done.stderr)
            self.assertNoSecret(done.stdout + done.stderr, ALL_HIDDEN + ("wrong-client-secret-9d1",))
            self.assertIn("secrets: QODANA_TOKEN:", done.stderr)

    def test_cli_run_gives_the_value_to_the_child_environment_only(self):
        srv = self.server()
        digest = hashlib.sha256(VALUE.encode()).hexdigest()
        child = (
            "import hashlib, os, sys\n"
            f"ok = hashlib.sha256(os.environ.get('QODANA_TOKEN', '').encode()).hexdigest() == {digest!r}\n"
            "clean = not any(k.startswith('INFISICAL_') for k in os.environ)\n"
            "sys.exit(0 if ok and clean else 7)\n"
        )
        command = [sys.executable, "-c", child]
        self.assertNotIn(VALUE, " ".join(command))
        done = self.run_cli("run", "-s", "QODANA_TOKEN", "--", *command, extra_env=srv.settings())
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))

    def test_cli_run_passes_the_child_exit_code(self):
        done = self.run_cli("run", "--", sys.executable, "-c", "raise SystemExit(5)")
        self.assertEqual(done.returncode, 5)
        done = self.run_cli("run", "--", "definitely-not-a-program-xyz")
        self.assertEqual(done.returncode, 127)


if __name__ == "__main__":
    unittest.main()
