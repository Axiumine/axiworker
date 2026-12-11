#!/usr/bin/python3 -I
"""Tests of deploy/axiworker-config.py: the parser, the checks, the defaults and the template rendering.

Run: python3 -I deploy/test_axiworker_config.py
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("axiworker_config", os.path.join(HERE, "axiworker-config.py"))
cfg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cfg)

REQUIRED = "MODEL_FILE=/m/model.gguf\nENGINE_BIN=/m/llama-server\nENGINE_KEY_FILE=/m/engine.key\n"


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def conf(self, text):
        path = os.path.join(self.dir.name, "axiworker.conf")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def load(self, text):
        return cfg.load(self.conf(text))

    def test_defaults_are_filled_in(self):
        v = self.load(REQUIRED)
        self.assertEqual(v["MODEL_PORT"], "8091")
        self.assertEqual(v["QUEUE_PORT"], "8090")
        self.assertEqual(v["DISPATCHER_DIR"], "/opt/axiworker/dispatcher")
        self.assertEqual((v["SERVICE_USER"], v["STATE_NAME"], v["AUDIT"], v["AUDIT_REQUEST_LOG"]), ("llmdisp", "axiworker/dispatcher", "no", "no"))
        self.assertEqual(v["CLIENT_KEY_FILE"], "/etc/axiworker/key")
        self.assertEqual(v["ENGINE_LIB_PATH"], "/m:/usr/local/cuda/lib64")
        self.assertEqual(v["CLIENT_USER"], "")
        self.assertEqual(list(v), cfg.NAMES)

    def test_values_override_defaults_and_quotes_are_removed(self):
        v = self.load(REQUIRED + 'MODEL_PORT=9000\nMODEL_ALIAS="my-model"\nGPU_DEVICE=\'1\'\n# a comment\n\nMODEL_THREADS = 8\n')
        self.assertEqual((v["MODEL_PORT"], v["MODEL_ALIAS"], v["GPU_DEVICE"], v["MODEL_THREADS"]), ("9000", "my-model", "1", "8"))

    def test_required_keys(self):
        for missing in ("MODEL_FILE", "ENGINE_BIN", "ENGINE_KEY_FILE"):
            text = "".join(line + "\n" for line in REQUIRED.splitlines() if not line.startswith(missing))
            with self.assertRaisesRegex(cfg.ConfigError, missing + " is required"):
                self.load(text)

    def test_unknown_and_duplicate_keys_and_bad_lines(self):
        with self.assertRaisesRegex(cfg.ConfigError, "unknown key MODEL_PROT"):
            self.load(REQUIRED + "MODEL_PROT=1\n")
        with self.assertRaisesRegex(cfg.ConfigError, "set twice"):
            self.load(REQUIRED + "MODEL_PORT=1\nMODEL_PORT=2\n")
        with self.assertRaisesRegex(cfg.ConfigError, "expected KEY=VALUE"):
            self.load(REQUIRED + "just words\n")

    def test_nothing_is_expanded(self):
        for bad in ("$HOME/model.gguf", "`id`/m", "/m/model gguf", "/m/$(id)", "/m/a;b", "/m/a'b", 'relative/path', "/m/../etc", "/m//x", "/m/@X@"):
            with self.assertRaises(cfg.ConfigError, msg=bad):
                self.load(REQUIRED.replace("/m/model.gguf", bad))

    def test_model_reasoning_key_adds_the_flag_only_when_it_is_not_auto(self):
        self.assertEqual(self.load(REQUIRED)["MODEL_REASONING"], "auto")
        self.assertEqual(cfg.derived(self.load(REQUIRED))["MODEL_REASONING_ARG"], "")   # an older llama-server may not know --reasoning
        self.assertEqual(cfg.derived(self.load(REQUIRED + "MODEL_REASONING=off\n"))["MODEL_REASONING_ARG"], " --reasoning off")
        self.assertEqual(cfg.derived(self.load(REQUIRED + "MODEL_REASONING=on\n"))["MODEL_REASONING_ARG"], " --reasoning on")
        for bad in ("no", "OFF", "off --x", "1"):
            with self.assertRaises(cfg.ConfigError, msg=bad):
                self.load(REQUIRED + "MODEL_REASONING=%s\n" % bad)
        tpl = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "axiworker-llm.service.in"), encoding="utf-8").read()
        v = cfg.derived(self.load(REQUIRED + "MODEL_REASONING=off\n"))
        self.assertIn("--metrics --reasoning off \\\n", cfg.render(tpl, v))
        self.assertIn("--metrics \\\n", cfg.render(tpl, cfg.derived(self.load(REQUIRED))))

    def test_value_checks(self):
        for line in ("MODEL_PORT=0", "MODEL_PORT=70000", "MODEL_PORT=http", "QUEUE_PORT=-1", "MODEL_CONTEXT=10", "MODEL_THREADS=0",
                     "MIN_DECODE_TPS=fast", "MODEL_USER=Bad User", "SERVICE_USER=root;x", "CLIENT_USER=a b", "GPU_DEVICE=0 1",
                     "GPU_GROUPS=video;render", "MODEL_ALIAS=-x", "AUDIT=true", "AUDIT=yes", "AUDIT=yes\nAUDIT_HOST=db.example.com", "AUDIT_HOST=300.1.1.1",
                     "AUDIT_REQUEST_LOG=yes", "STATE_NAME=a/b/c", "STATE_NAME=/abs", "STATE_NAME=a/../b", "MODEL_ALIAS=a b", "STATE_NAME=../x", "ENGINE_LIB_PATH=/a:relative"):
            with self.assertRaises(cfg.ConfigError, msg=line):
                self.load(REQUIRED + line + "\n")

    def test_empty_value_means_default_except_where_empty_is_meaningful(self):
        v = self.load(REQUIRED + "MODEL_PORT=\nCLIENT_USER=\n")
        self.assertEqual((v["MODEL_PORT"], v["CLIENT_USER"]), ("8091", ""))

    def test_audit_keys(self):
        v = self.load(REQUIRED + "AUDIT=yes\nAUDIT_HOST=192.0.2.10\nAUDIT_REQUEST_LOG=yes\nSTATE_NAME=llm-dispatcher\n")
        self.assertEqual((v["AUDIT"], v["AUDIT_HOST"], v["AUDIT_REQUEST_LOG"], v["STATE_NAME"]), ("yes", "192.0.2.10", "yes", "llm-dispatcher"))
        self.assertEqual(self.load(REQUIRED + "AUDIT=yes\nAUDIT_HOST=2001:db8::10\n")["AUDIT_HOST"], "2001:db8::10")

    def test_audit_credential_files(self):
        v = self.load(REQUIRED + "DISPATCHER_CONF_DIR=/etc/old\n")
        self.assertEqual((v["AUDIT_PASS_FILE"], v["AUDIT_CA_FILE"]), ("/etc/old/dispatcher-pg.pass", "/etc/old/db-ca.crt"))
        v = self.load(REQUIRED + "AUDIT=yes\nAUDIT_HOST=192.0.2.10\nAUDIT_CA_FILE=/etc/old/server-ca.crt\nAUDIT_PASS_FILE=/etc/other/w.pass\n")
        d = cfg.derived(v)
        self.assertEqual((d["AUDIT_CA_NAME"], d["AUDIT_PASS_NAME"]), ("server-ca.crt", "w.pass"))
        self.assertNotIn("AUDIT_CA_NAME", v)   # load() holds the keys only
        for bad in ("AUDIT_CA_FILE=/etc/x/", "AUDIT_CA_FILE=/etc/x/.hidden", "AUDIT_PASS_FILE=/etc/x/a b",
                    "AUDIT=yes\nAUDIT_HOST=192.0.2.10\nAUDIT_CA_FILE=/a/same\nAUDIT_PASS_FILE=/b/same"):
            with self.assertRaises(cfg.ConfigError, msg=bad):
                self.load(REQUIRED + bad + "\n")

    def test_conditional_blocks(self):
        v = self.load(REQUIRED)
        text = "a\n@@IF AUDIT@@\nyes-line @AUDIT_PORT@\n@@ELSE@@\nno-line\n@@END@@\nz\n"
        self.assertEqual(cfg.render(text, v), "a\nno-line\nz\n")
        v = self.load(REQUIRED + "AUDIT=yes\nAUDIT_HOST=192.0.2.10\n")
        self.assertEqual(cfg.render(text, v), "a\nyes-line 5432\nz\n")
        nested = "@@IF AUDIT@@\nx\n@@IF AUDIT_REQUEST_LOG@@\ny\n@@END@@\n@@END@@\n"
        self.assertEqual(cfg.render(nested, v), "x\n")
        for bad in ("@@IF AUDIT@@\nx\n", "@@END@@\n", "@@ELSE@@\n", "@@IF MODEL_PORT@@\n@@END@@\n", "@@IF NOPE@@\n@@END@@\n", "@@IF AUDIT@@\n@@ELSE@@\n@@ELSE@@\n@@END@@\n"):
            with self.assertRaises(cfg.ConfigError, msg=bad):
                cfg.render(bad, v)

    def test_audit_variant_renders_consistent_unit_and_config(self):
        tdir = os.path.join(HERE, "templates")
        unit = read(os.path.join(tdir, "dispatcher.service.in"))
        conf = read(os.path.join(tdir, "dispatcher.config.json.in"))
        off = self.load(REQUIRED)
        on = self.load(REQUIRED + "AUDIT=yes\nAUDIT_HOST=192.0.2.10\nAUDIT_REQUEST_LOG=yes\n")
        off, on = cfg.derived(off), cfg.derived(on)
        self.assertNotIn("dispatcher-pg.pass", cfg.render(unit, off))
        self.assertNotIn("IPAddressAllow=192.0.2.10", cfg.render(unit, off))
        self.assertFalse(json.loads(cfg.render(conf, off))["audit"]["enabled"])
        u = cfg.render(unit, on)
        for line in ("LoadCredential=dispatcher-pg.pass:/etc/axiworker/dispatcher/dispatcher-pg.pass", "LoadCredential=db-ca.crt:/etc/axiworker/dispatcher/db-ca.crt", "IPAddressAllow=192.0.2.10"):
            self.assertIn(line, u)
        a = json.loads(cfg.render(conf, on))["audit"]
        self.assertEqual((a["enabled"], a["host"], a["request_log"], a["password_file"]), (True, "192.0.2.10", True, "${CREDENTIALS_DIRECTORY}/dispatcher-pg.pass"))
        self.assertFalse(json.loads(cfg.render(conf, cfg.derived(self.load(REQUIRED + "AUDIT=yes\nAUDIT_HOST=192.0.2.10\n"))))["audit"]["request_log"])

    def test_audit_files_with_other_names_reach_unit_and_config(self):
        """An older layout names its credentials differently; the unit and a freshly rendered config must agree on the names."""
        tdir = os.path.join(HERE, "templates")
        v = cfg.derived(self.load(REQUIRED + "AUDIT=yes\nAUDIT_HOST=192.0.2.10\nAUDIT_CA_FILE=/etc/old/server-ca.crt\n"
                                  "AUDIT_PASS_FILE=/etc/old/writer.pass\n"))
        u = cfg.render(read(os.path.join(tdir, "dispatcher.service.in")), v)
        self.assertIn("LoadCredential=server-ca.crt:/etc/old/server-ca.crt", u)
        self.assertIn("LoadCredential=writer.pass:/etc/old/writer.pass", u)
        a = json.loads(cfg.render(read(os.path.join(tdir, "dispatcher.config.json.in")), v))["audit"]
        self.assertEqual((a["password_file"], a["sslrootcert"]), ("${CREDENTIALS_DIRECTORY}/writer.pass", "${CREDENTIALS_DIRECTORY}/server-ca.crt"))

    def test_missing_file(self):
        with self.assertRaisesRegex(cfg.ConfigError, "cannot read"):
            cfg.load(os.path.join(self.dir.name, "nope.conf"))

    def test_render(self):
        v = self.load(REQUIRED)
        self.assertEqual(cfg.render("p=@MODEL_PORT@ q=@QUEUE_PORT@ @system-service @MODEL_PORT@", v), "p=8091 q=8090 @system-service 8091")
        with self.assertRaisesRegex(cfg.ConfigError, "unknown placeholder @NOPE@"):
            cfg.render("x @NOPE@", v)

    def test_limits_have_the_old_defaults_and_reach_the_rendered_config(self):
        v = self.load(REQUIRED)
        self.assertEqual([v[k] for k in ("MAX_QUEUE", "CLIENT_MAX_QUEUE", "KEY_MAX_QUEUE", "CLASS3_MAX_QUEUE", "MAX_TOKENS", "MAX_CONNECTIONS", "MAX_CONNECTIONS_PER_KEY")],
                         ["200", "32", "150", "100", "4096", "1024", "96"])
        v = self.load(REQUIRED + "CLIENT_MAX_QUEUE=8\nMAX_CONNECTIONS_PER_KEY=40\nCLASS3_MAX_QUEUE=7\n")
        c = json.loads(cfg.render(read(os.path.join(HERE, "templates", "dispatcher.config.json.in")), cfg.derived(v)))
        self.assertEqual(c["queues"]["LIGHT"]["client_max_queue"], 8)
        self.assertEqual(c["queues"]["LIGHT"]["class_max_queue"]["3"], 7)
        self.assertEqual(c["limits"]["max_connections_per_key"], 40)
        self.assertEqual(c["queues"]["LIGHT"]["max_queue"], 200)

    def test_model_parallel_key_and_context_per_slot(self):
        v = self.load(REQUIRED)
        self.assertEqual((v["MODEL_PARALLEL"], v["MODEL_CONTEXT"]), ("1", "16384"))
        self.assertEqual(cfg.derived(v)["MODEL_CONTEXT_TOTAL"], "16384")
        v = self.load(REQUIRED + "MODEL_PARALLEL=4\nMODEL_CONTEXT=8192\n")
        self.assertEqual(cfg.derived(v)["MODEL_CONTEXT_TOTAL"], "32768")
        for bad in ("0", "17", "-1", "two", "1.5"):
            with self.assertRaises(cfg.ConfigError, msg=bad):
                self.load(REQUIRED + "MODEL_PARALLEL=%s\n" % bad)
        self.assertEqual(self.load(REQUIRED + "MODEL_PARALLEL=16\n")["MODEL_PARALLEL"], "16")
        self.assertEqual(self.load(REQUIRED + "MODEL_PARALLEL=\n")["MODEL_PARALLEL"], "1")      # empty = default, like the other keys

    def test_unit_and_dispatcher_config_follow_model_parallel(self):
        tdir = os.path.join(HERE, "templates")
        unit, conf = read(os.path.join(tdir, "axiworker-llm.service.in")), read(os.path.join(tdir, "dispatcher.config.json.in"))
        default = cfg.derived(self.load(REQUIRED))
        self.assertIn("-c 16384 -np 1 -ngl 99", cfg.render(unit, default))                       # the default is the old single slot
        self.assertEqual(json.loads(cfg.render(conf, default))["queues"]["LIGHT"]["parallel"], 1)
        four = cfg.derived(self.load(REQUIRED + "MODEL_PARALLEL=4\nMODEL_CONTEXT=8192\n"))
        self.assertIn("-c 32768 -np 4 -ngl 99", cfg.render(unit, four))
        self.assertEqual(json.loads(cfg.render(conf, four))["queues"]["LIGHT"]["parallel"], 4)

    def test_apply_limits_sets_parallel_and_leaves_a_missing_one_at_one(self):
        config = {"queues": {"LIGHT": {"parallel": 1}}}
        changed = cfg.apply_limits(config, self.load(REQUIRED + "MODEL_PARALLEL=3\n"))
        self.assertEqual(config["queues"]["LIGHT"]["parallel"], 3)
        self.assertIn("queues.LIGHT.parallel: 1 -> 3", changed)
        self.assertEqual(cfg.apply_limits(config, self.load(REQUIRED + "MODEL_PARALLEL=3\n")), [])
        cfg.apply_limits(config, self.load(REQUIRED))                                           # back to the default: written, not dropped
        self.assertEqual(config["queues"]["LIGHT"]["parallel"], 1)
        fresh = {"queues": {"LIGHT": {"max_queue": 200}}}
        cfg.apply_limits(fresh, self.load(REQUIRED))
        self.assertNotIn("parallel", fresh["queues"]["LIGHT"])                                  # missing key = 1: nothing to write
        cfg.apply_limits(fresh, self.load(REQUIRED + "MODEL_PARALLEL=2\n"))
        self.assertEqual(fresh["queues"]["LIGHT"]["parallel"], 2)

    def test_limit_values_are_checked(self):
        for bad in ("0", "-1", "abc", "100001", ""):
            if bad == "":
                continue
            with self.assertRaises(cfg.ConfigError, msg=bad):
                self.load(REQUIRED + "MAX_QUEUE=%s\n" % bad)
        with self.assertRaises(cfg.ConfigError):
            self.load(REQUIRED + "MAX_CONNECTIONS=10001\n")

    def test_apply_limits_changes_only_the_limits(self):
        v = self.load(REQUIRED + "KEY_MAX_QUEUE=60\nMAX_CONNECTIONS=512\n")
        config = {"audit": {"enabled": True, "host": "x"}, "queues": {"LIGHT": {"max_queue": 200, "client_max_queue": 32, "key_max_queue": 150,
                  "class_max_queue": {"3": 100}, "upstream": "http://u", "max_tokens": 4096}}, "limits": {"max_connections": 1024, "max_body_bytes": 5}}
        changed = cfg.apply_limits(config, v)
        self.assertEqual(config["queues"]["LIGHT"]["key_max_queue"], 60)
        self.assertEqual(config["limits"]["max_connections"], 512)
        self.assertEqual(config["limits"]["max_body_bytes"], 5)
        self.assertEqual(config["queues"]["LIGHT"]["upstream"], "http://u")
        self.assertEqual(config["audit"], {"enabled": True, "host": "x"})
        self.assertEqual(len(changed), 3)   # two set in the file, and max_connections_per_key was missing: written with its default
        self.assertEqual(cfg.apply_limits(config, v), [])   # a second run changes nothing

    def test_apply_limits_command_line(self):
        conf = self.conf(REQUIRED + "MAX_QUEUE=50\n")
        src, out = os.path.join(self.dir.name, "in.json"), os.path.join(self.dir.name, "out.json")
        with open(src, "w") as f:
            json.dump({"audit": {"enabled": False}, "queues": {"LIGHT": {"max_queue": 200}}}, f)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(cfg.main([conf, "--apply-limits", src, out]), 0)
        self.assertEqual(json.load(open(out))["queues"]["LIGHT"]["max_queue"], 50)
        self.assertEqual(json.load(open(out))["audit"], {"enabled": False})
        self.assertIn("max_queue: 200 -> 50", err.getvalue())

    def test_engine_kind_and_url(self):
        v = self.load(REQUIRED)
        self.assertEqual((v["ENGINE_KIND"], v["ENGINE_URL"]), ("llamacpp", "http://127.0.0.1:8091"))
        v = self.load(REQUIRED + "MODEL_PORT=8000\nENGINE_KIND=vllm\n")
        self.assertEqual((v["ENGINE_KIND"], v["ENGINE_URL"]), ("vllm", "http://127.0.0.1:8000"))
        v = self.load(REQUIRED + "ENGINE_KIND=sglang\nENGINE_URL=http://localhost:30000\n")
        self.assertEqual(v["ENGINE_URL"], "http://localhost:30000")
        for kind in ("llamacpp", "vllm", "sglang", "trtllm", "generic"):
            self.assertEqual(self.load(REQUIRED + "ENGINE_KIND=%s\n" % kind)["ENGINE_KIND"], kind)
        for line in ("ENGINE_KIND=tgi", "ENGINE_KIND=VLLM", "ENGINE_KIND=llama.cpp", "ENGINE_URL=http://example.org:8000",
                     "ENGINE_URL=http://127.0.0.1", "ENGINE_URL=http://127.0.0.1:8000/metrics", "ENGINE_URL=ftp://127.0.0.1:8000",
                     "ENGINE_URL=http://127.0.0.1:99999", "ENGINE_URL=http://127.0.0.1.evil.org:80", "ENGINE_URL=127.0.0.1:8000"):
            with self.subTest(line):
                with self.assertRaises(cfg.ConfigError):
                    self.load(REQUIRED + line + "\n")

    def test_model_file_and_engine_bin_are_llama_cpp_only(self):
        only_key = "ENGINE_KEY_FILE=/m/engine.key\n"
        with self.assertRaises(cfg.ConfigError):
            self.load(only_key)                              # llamacpp (the default) still needs both
        with self.assertRaises(cfg.ConfigError):
            self.load(only_key + "ENGINE_KIND=llamacpp\n")
        for kind in ("vllm", "sglang", "trtllm", "generic"):
            v = self.load(only_key + "ENGINE_KIND=%s\n" % kind)
            self.assertEqual((v["MODEL_FILE"], v["ENGINE_BIN"]), (cfg.NOT_USED, cfg.NOT_USED))
        v = self.load(only_key + "ENGINE_KIND=vllm\nMODEL_FILE=/m/x.gguf\n")   # a given value is kept
        self.assertEqual(v["MODEL_FILE"], "/m/x.gguf")
        with self.assertRaises(cfg.ConfigError):
            self.load("ENGINE_KIND=vllm\n")                  # the key file stays required

    def test_metrics_unit_gets_the_engine(self):
        text = read(os.path.join(HERE, "templates", "axiworker-metrics.service.in"))
        out = cfg.render(text, cfg.derived(self.load(REQUIRED + "ENGINE_KIND=vllm\nMODEL_PORT=8000\n")))
        self.assertIn("--engine vllm \\\n  --engine-url http://127.0.0.1:8000 \\\n  --engine-key-file ${CREDENTIALS_DIRECTORY}/engine.key", out)
        out = cfg.render(text, cfg.derived(self.load(REQUIRED)))
        self.assertIn("--engine llamacpp", out)
        self.assertIn("--engine-url http://127.0.0.1:8091", out)

    def test_example_documents_every_key_and_is_valid(self):
        text = read(os.path.join(HERE, "axiworker.conf.example"))
        for name in cfg.NAMES:
            self.assertRegex(text, r"(?m)^#?%s=" % name, name + " is not documented in axiworker.conf.example")
        v = cfg.load(os.path.join(HERE, "axiworker.conf.example"))
        self.assertEqual(v["MODEL_PORT"], "8091")

    def test_templates_use_only_known_placeholders_and_render_valid_files(self):
        values = {"off": self.load(REQUIRED), "on": self.load(REQUIRED + "AUDIT=yes\nAUDIT_HOST=192.0.2.10\nAUDIT_REQUEST_LOG=yes\n")}
        tdir = os.path.join(HERE, "templates")
        names = sorted(os.listdir(tdir))
        self.assertTrue(names)
        for name in names:
            text = read(os.path.join(tdir, name))
            for ph in PLACEHOLDER.findall(MARKERS.sub("", text)):
                self.assertIn(ph, cfg.derived(values["off"]), "%s uses @%s@, which is not a config key" % (name, ph))
            for mode, v in values.items():
                out = cfg.render(text, cfg.derived(v))
                self.assertNotRegex(out, PLACEHOLDER, name)
                self.assertNotIn("@@", out, name)
                if name.endswith(".json.in"):
                    json.loads(out)

    def test_command_line(self):
        path = self.conf(REQUIRED)
        out = os.path.join(self.dir.name, "unit")
        self.assertEqual(cfg.main([path, "--render", os.path.join(HERE, "templates", "axiworker-llm.service.in"), out]), 0)
        self.assertTrue(os.path.getsize(out) > 100)
        self.assertEqual(cfg.main([path, "--render", os.path.join(HERE, "templates", "dispatcher.config.json.in"), out]), 0)
        json.loads(read(out))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cfg.main([os.path.join(self.dir.name, "nope"), "--env"]), 1)
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            self.assertEqual(cfg.main(["--keys"]), 0)
        self.assertIn("MODEL_FILE", shown.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cfg.main([path]), 2)


PLACEHOLDER = re.compile(r"@([A-Z][A-Z0-9_]*)@")
MARKERS = re.compile(r"(?m)^@@.*@@\s*$")


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


if __name__ == "__main__":
    unittest.main(verbosity=1)
