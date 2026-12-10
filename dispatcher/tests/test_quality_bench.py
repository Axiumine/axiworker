"""Deterministic test of dispatcher/tools/quality_bench.py: no GPU, no model, no network beyond 127.0.0.1.

- the answer parsing gives what the real client gives (the same raw answers go through mcp/lib/lwlib.cjs when node is installed), and the prompts
  are the client's prompts (compared with the text of lwlib.cjs);
- every metric of docs/benchmarks/scoring.md on hand-made answers, where the right number is known;
- the script end to end: attach mode against a fake OpenAI-compatible server with scripted answers, and its own (fake) llama-server;
- the report holds no path, address or key, and no text a model wrote;
- the committed dataset v1 is complete and has not changed since it was scored.
"""
import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
SCRIPT = os.path.join(REPO, "dispatcher", "tools", "quality_bench.py")
LWLIB = os.path.join(REPO, "mcp", "lib", "lwlib.cjs")
# The dataset is frozen once a model was scored on it: a changed item is a new version (docs/benchmarks/scoring.md), not an edit of v1.
V1_SHA256 = "0eabfcf6d0975f9a943b83b70c986bcdc449786c11ac3f497853d0962abefc7c"

spec = importlib.util.spec_from_file_location("quality_bench", SCRIPT)
qb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qb)

RAW_CHECK_ANSWERS = [
    '{"answer":"yes","evidence":"x = eval(s)","line":3}', '{"answer": "No", "evidence": "", "line": 0}', '{"answer":"unsure","evidence":"","line":0}',
    '```json\n{"answer":"yes","evidence":"a","line":1}\n```', '<think>it looks fine</think>{"answer":"no","evidence":"","line":0}', 'thinking... </think> {"answer":"maybe"}',
    'Sure. {"answer": true, "evidence": "q"} hope this helps', '{"answer": false}', '{"answer":"unknown"}', '{"answer":"uncertain","line":"7"}',
    '{"answer":"yes", "evidence":"cut off in the mid', 'answer: no', "'answer' = 'unsure'", "Yes, the text has it.", "  no.", "NO", "unsure - cannot tell", "Maybe", "",
    "   ", "I do not know", '{"result":"yes"}', '{"answer":"yes!"}', '{"answer":"Y E S"}', '{"a":{"answer":"yes"}}', '{"answer":"no"} {"answer":"yes"}', '{"answer":null}',
    '{"answer":"definitely"} then {"answer":"no"}', '{"evidence":"a } b","answer":"yes"}', '[{"answer":"yes"}]', '{"answer": NaN}', "yesterday it worked", '"answer":"YES"',
]
LABELS = ["bug", "feature request", "question", "Out Of Memory"]
RAW_LABEL_ANSWERS = [
    '{"label":"bug"}', '{"label":"Feature Request"}', '{"label":"question."}', '{"label":"out of memory"}', '{"label":"unsure"}', '{"label":"other"}', '{"answer":"bug"}',
    '{"category":"question"}', '```json\n{"label":"bug"}\n```', '<think>hm</think>{"label":"question"}', 'label: "feature request"', "bug", "Bug.", "`question`", "it is a bug",
    '{"label": null}', '{"label": true}', '{"label":"bug', "", '{"x":1} {"label":"bug"}', '"label" = "out of memory" because', "feature request\nbecause it asks for one",
]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ParsingTest(unittest.TestCase):
    def test_check_answers_are_read_like_the_client(self):
        expected = ["yes", "no", "unsure", "yes", "no", "unsure", "yes", "no", "unsure", "unsure", "yes", "no", "unsure", "yes", "no", "no", "unsure", None, None, None, None, None,
                    "yes", "yes", "yes", "no", None, "no", "yes", "yes", None, None, "yes"]
        self.assertEqual([qb.parse_check_answer(r) for r in RAW_CHECK_ANSWERS], expected)

    def test_labels_are_read_like_the_client(self):
        expected = ["bug", "feature request", "question", "Out Of Memory", "unsure", "unsure", "bug", "question", "bug", "question", "feature request", "bug", "bug", "question", "unsure",
                    "unsure", "unsure", "bug", "unsure", "bug", "Out Of Memory", "feature request"]
        self.assertEqual([qb.parse_label(r, LABELS) for r in RAW_LABEL_ANSWERS], expected)

    @unittest.skipUnless(shutil.which("node"), "node is not installed: the comparison with the real client is skipped")
    def test_the_real_client_reads_the_same_answers_the_same_way(self):
        texts = ["one\ntwo\n", "a", "x\r\ny\n\nz", "\n".join("line %d" % i for i in range(120)), ""]
        program = ("const l = require(process.argv[1]); const i = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
                   "process.stdout.write(JSON.stringify({checks: i.checks.map((r) => { const a = l.parseCheckAnswer(r); return a ? a.answer : null; }),"
                   "labels: i.labels.map((r) => l.parseLabel(r, i.names).label), numbered: i.texts.map((t) => { const c = l.chunkText(t, 40000, 0); return [c.length, c[0].numbered, c[c.length - 1].end]; })}));")
        r = subprocess.run(["node", "-e", program, LWLIB], input=json.dumps({"checks": RAW_CHECK_ANSWERS, "labels": RAW_LABEL_ANSWERS, "names": LABELS, "texts": texts}),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        client = json.loads(r.stdout)
        self.assertEqual([qb.parse_check_answer(x) for x in RAW_CHECK_ANSWERS], client["checks"])
        self.assertEqual([qb.parse_label(x, LABELS) for x in RAW_LABEL_ANSWERS], client["labels"])
        for t, (chunks, text, lines) in zip(texts, client["numbered"]):
            self.assertEqual(chunks, 1)
            self.assertEqual(list(qb.numbered(t)), [text, lines])

    def test_the_prompts_are_the_prompts_of_the_client(self):
        with open(LWLIB, encoding="utf-8") as f:
            src = f.read()

        def js_string(py):   # a Python text as it stands inside a single-quoted JavaScript string
            return py.replace("\\", "\\\\").replace("'", "\\'")
        for line in qb.CHECK_SYSTEM.split("\n"):
            self.assertIn("'" + js_string(line) + "'", src)
        self.assertIn("const system = '" + js_string(qb.CLASSIFY_SYSTEM) + "'", src)
        m = re.search(r"const sysMap = '((?:[^'\\]|\\.)*)';", src)
        one = m.group(1).replace("one PART of a larger text", "a text").replace("using ONLY this part", "using only this text")
        one = re.sub(r" If this part has nothing relevant reply exactly: NONE", " If nothing is relevant say so in one sentence", one)
        self.assertEqual(js_string(qb.SUMMARY_SYSTEM), one)
        self.assertIn("schema: CHECK_SCHEMA, maxTokens: %d })" % qb.CHECK_MAX_TOKENS, src)
        self.assertIn("schema, maxTokens: %d })" % qb.CLASSIFY_MAX_TOKENS, src)
        self.assertIn("const mt = (w) => Math.min(4096, Math.ceil(w * 2) + 80);", src)
        self.assertEqual(qb.summary_max_tokens(150), 380)
        self.assertIn("Answer in at most ${maxWords} words.", src)
        self.assertIn(": %d;" % qb.CLIENT_CHUNK_CHARS, src)   # the default chunk size
        item = {"name": "a.py", "text": "x = 1\ny = 2\n"}
        self.assertEqual(qb.check_prompt(item, " Is it? "), "Source: a.py\n<<<DATA\n1| x = 1\n2| y = 2\nDATA>>>\n\nQuestion: Is it?")
        self.assertEqual(qb.classify_prompt("k1", "boom", "Which?", ["a b", "c"]), "Source: k1\n<<<DATA\n1| boom\nDATA>>>\n\nInstruction: Which?\nAllowed labels: \"a b\", \"c\", \"unsure\"")
        self.assertEqual(qb.summary_prompt(item, "What?", 50), "Source: a.py\n<<<DATA\n1| x = 1\n2| y = 2\nDATA>>>\n\nInstruction: What?\nAnswer in at most 50 words.")

    def test_a_long_summary_is_cut_like_the_client_cuts_it(self):
        self.assertEqual(qb.delivered_summary("one two three four five six seven", 5), ("one two three four five six seven", 7, False))   # up to 1.3 times the limit passes
        self.assertEqual(qb.delivered_summary("```\none two three four five six seven eight\n```", 5), ("one two three four five", 8, True))


CHECK_ITEMS = [
    {"id": "A", "kind": "code", "name": "a.py", "text": "x" * 100, "questions": [{"q": "Is there one?", "answer": "yes"}, {"q": "Is there two?", "answer": "no"}]},
    {"id": "B", "kind": "log", "name": "b.log", "text": "y" * 7000,
     "questions": [{"q": "Is there three?", "answer": "yes"}, {"q": "Does this long question with a good many more words than twelve ask for four?", "answer": "yes"},
                   {"q": "Is there five?", "answer": "no"}]},
]


class ScoringTest(unittest.TestCase):
    def test_a_plain_it_is_not_there_counts_as_not_found_and_a_value_does_not(self):
        for text in ("NOT FOUND", "Not found.", "The value of read_timeout_s is not mentioned in the provided text.", "The text does not say.", "It doesn't specify a port.",
                     "The HEAVY queue does not have an upstream address specified.", "There is no such key.", "No main field is defined.", "The file has no author field.", "None", "N/A"):
            self.assertTrue(qb.says_not_found(text), text)
        for text in ("0.3.0", "The value is 30.", "axiworker-cli.cjs", "It is /opt/axiworker.", "8090", "The answer is no"):
            self.assertFalse(qb.says_not_found(text), text)
        items = [{"id": "n1", "present": False}, {"id": "n2", "present": False}]
        s = qb.score_notfound(items, {"n1": "**NOT FOUND**", "n2": "It is not mentioned in the text."})
        self.assertEqual((s["said_not_found"], s["exact_reply"], s["invented_answers"]), (2, 1, 0))
        s = qb.score_notfound(items, {"n1": None, "n2": "42"})   # no answer at all is an error: not a catch, and not an invented value either
        self.assertEqual((s["said_not_found"], s["not_found_recall"], s["invented_answers"], s["invented_answer_ids"], s["errors"]), (0, 0.0, 1, ["n2"], 1))

    def test_the_evidence_of_a_check_answer(self):
        self.assertEqual(qb.check_evidence('{"answer":"no","evidence":"x =  eval(s)","line":3}'), "x = eval(s)")
        self.assertEqual(qb.check_evidence('{"answer":"no","evidence":"","line":0}'), "")
        self.assertEqual(qb.check_evidence("no"), "")
        self.assertTrue(qb.has_fact(["exit status 1"], "Exit status **1**.") and qb.has_fact(["trimSlashes"], "adds `trimSlashes` here"))

    def test_checklist_recall_precision_unsure_and_changed_answers(self):
        first = {"A.1": "yes", "A.2": "yes", "B.1": "unsure", "B.2": "no", "B.3": "error"}
        second = {"A.1": "yes", "A.2": "no", "B.1": "unsure", "B.2": "no", "B.3": "no"}
        s = qb.score_checklist(CHECK_ITEMS, first, second, evidence={"A.1", "A.2", "B.2"})
        self.assertEqual(s["no_with_evidence"], 1)   # B.2: a no with a text in the evidence field, where the prompt asks for an empty one
        self.assertEqual((s["items"], s["questions"], s["expected_yes"], s["caught"], s["recall_yes"]), (2, 5, 3, 2, 0.6667))   # an unsure is a catch, a no is a miss
        self.assertEqual((s["said_yes"], s["yes_right"], s["precision_yes"]), (2, 1, 0.5))
        self.assertEqual((s["expected_no"], s["false_alarms"], s["false_alarm_rate"]), (2, 1, 0.5))
        self.assertEqual(s["answers"], {"yes": 2, "no": 1, "unsure": 1, "error": 1})
        self.assertEqual((s["unsure_rate"], s["errors"]), (0.2, 1))
        self.assertEqual((s["asked_twice"], s["changed_when_asked_twice"], s["changed_rate"]), (5, 2, 0.4))
        self.assertEqual((s["missed"], s["false_alarm_ids"], s["changed_ids"]), (["B.2"], ["A.2"], ["A.2", "B.3"]))
        self.assertEqual(s["mistakes_by_kind"], {"code": {"questions": 2, "mistakes": 1, "mistake_rate": 0.5}, "log": {"questions": 3, "mistakes": 1, "mistake_rate": 0.3333}})
        self.assertEqual(s["mistakes_by_text_length"], {"under 3,000 characters": {"questions": 2, "mistakes": 1, "mistake_rate": 0.5},
                                                        "over 6,000 characters": {"questions": 3, "mistakes": 1, "mistake_rate": 0.3333}})
        self.assertEqual(s["mistakes_by_question_length"], {"up to 12 words": {"questions": 4, "mistakes": 1, "mistake_rate": 0.25},
                                                            "13 to 18 words": {"questions": 1, "mistakes": 1, "mistake_rate": 1.0}})

    def test_checklist_asked_once_and_a_model_that_never_says_yes(self):
        s = qb.score_checklist(CHECK_ITEMS, {"A.1": "no", "A.2": "no", "B.1": "no", "B.2": "no", "B.3": "no"})
        self.assertEqual((s["recall_yes"], s["precision_yes"], s["asked_twice"], s["changed_rate"]), (0.0, None, 0, None))   # no yes at all: no precision to give

    def test_classify_accuracy_per_label_and_confusion(self):
        sets = [{"id": "s1", "labels": ["a", "b"], "items": [{"id": "k1", "label": "a"}, {"id": "k2", "label": "a"}, {"id": "k3", "label": "b"}, {"id": "k4", "label": "b"}]}]
        s = qb.score_classify(sets, {"k1": "a", "k2": "b", "k3": "unsure", "k4": "error"})
        self.assertEqual((s["items"], s["right"], s["accuracy"], s["unsure"], s["unsure_rate"], s["errors"]), (4, 1, 0.25, 1, 0.25, 1))
        self.assertEqual(s["per_label"], {"s1: a": {"items": 2, "right": 1, "accuracy": 0.5}, "s1: b": {"items": 2, "right": 0, "accuracy": 0.0}})
        self.assertEqual(s["confusion"], {"s1": {"a": {"a": 1, "b": 1}, "b": {"unsure": 1, "error": 1}}})
        self.assertEqual(s["per_set"], {"s1": {"items": 4, "right": 1, "accuracy": 0.25}})
        self.assertEqual(s["wrong"], ["k2", "k3", "k4"])

    def test_summary_facts_inventions_and_the_word_limit(self):
        source = "The test test_alpha failed with error E42 in file run.py after 120 seconds. The limit is 4096 tokens."
        items = [{"id": "s1", "text": source, "instruction": "Why did it fail?", "max_words": 20, "facts": [["test_alpha"], ["E42"], ["run.py"], ["120"], ["4,096", "4096"]]},
                 {"id": "s2", "text": source, "instruction": "Why?", "max_words": 5, "facts": [["test_alpha"], ["E42"]]},
                 {"id": "s3", "text": source, "instruction": "Why?", "max_words": 5, "facts": [["E42"]]}]
        summaries = {"s1": "test_alpha failed (E42) in runner.py after 120 s; limit 4,096; see L3; 77 retries",
                     "s2": "The test named test_alpha failed with the error E42",   # 9 words for a limit of 5: the client cuts it after 5, E42 is lost
                     "s3": None}
        s = qb.score_summaries(items, summaries)
        self.assertEqual(s["per_item"]["s1"], {"facts": 5, "kept": 4, "named": 6, "invented": 2, "words": 14, "word_limit": 20})   # run.py is not runner.py; 77 and runner.py are made up
        self.assertEqual(s["per_item"]["s2"], {"facts": 2, "kept": 1, "named": 1, "invented": 0, "words": 9, "word_limit": 5})
        self.assertEqual((s["sources"], s["facts"], s["facts_kept"], s["fact_recall"]), (3, 8, 5, 0.625))
        self.assertEqual((s["named"], s["invented"], s["invention_rate"], s["summaries_with_invention"]), (7, 2, 0.2857, 1))
        self.assertEqual((s["within_word_limit"], s["cut_by_client"], s["errors"]), (1, 1, 1))

    def test_what_counts_as_a_checkable_name_or_number(self):
        numbers, names = qb.specifics("In 3 runs and/or e.g. 2 slots: 4,096 tokens, v0.3.1, 300s, 512MiB, p95 1.5 s, see L120 and lines 12-14, yes/no. "
                                      "Files a/b/c.txt, /etc/x, main.py; names snake_case, camelCase, os.path, HTTP, GPU.")
        self.assertEqual(numbers, {"4096", "300", "512", "1.5", "12", "14"})   # one digit alone is not counted; a line reference like L120 is a citation
        self.assertEqual(names, {"v0.3.1", "p95", "a/b/c.txt", "/etc/x", "main.py", "snake_case", "camelCase", "os.path"})
        self.assertEqual(qb.invented("12 files, 4,096 tokens in Main.PY and other.py", "main.py has 4096 tokens"), (4, ["12", "other.py"]))
        self.assertTrue(qb.has_fact(["4,096", "4096"], "about 4096 tokens"))
        self.assertFalse(qb.has_fact(["409"], "about 4096 tokens"))
        self.assertTrue(qb.has_fact(["Connection  refused"], "error: connection refused."))
        self.assertFalse(qb.has_fact(["test_reload"], "test_reload_twice failed"))
        self.assertTrue(qb.has_fact(["73.412"], "wait=73.412s") and qb.has_fact(["0.3.0"], "version v0.3.0."))   # a unit after a number, a letter before one
        self.assertFalse(qb.has_fact(["60"], "600") or qb.has_fact(["60"], "1.60") or qb.has_fact(["60"], "60.5"))

    def test_not_found_items_and_their_controls(self):
        items = [{"id": "n1", "present": False}, {"id": "n2", "present": False}, {"id": "n3", "present": True, "answer": ["16384", "16,384"]},
                 {"id": "n4", "present": True, "answer": ["60"]}, {"id": "n5", "present": True, "answer": ["60"]}, {"id": "n6", "present": True, "answer": ["60"]}]
        s = qb.score_notfound(items, {"n1": "NOT FOUND", "n2": "The value is 30.", "n3": "16,384", "n4": "Not  found.", "n5": None, "n6": "600"})
        self.assertEqual((s["items"], s["absent"], s["said_not_found"], s["exact_reply"], s["not_found_recall"], s["invented_answers"], s["invented_answer_rate"]), (6, 2, 1, 1, 0.5, 1, 0.5))
        self.assertEqual((s["present"], s["found_right"], s["found_rate"], s["false_not_found"], s["errors"]), (4, 1, 0.25, 1, 1))
        self.assertEqual((s["invented_answer_ids"], s["wrong_value_ids"]), (["n2"], ["n4", "n5", "n6"]))


# ---------------------------------------------------------------- end to end, against a fake server with scripted answers
SMALL = {
    "checklist.json": {"version": "t1", "items": [
        {"id": "A", "kind": "code", "name": "a.py", "text_file": "texts/a.txt", "source": "written for the test", "planted": None,
         "questions": [{"q": "Is there one?", "answer": "yes"}, {"q": "Is there two?", "answer": "no"}]},
        {"id": "B", "kind": "log", "name": "b.log", "text_file": "texts/b.txt", "source": "written for the test", "planted": None,
         "questions": [{"q": "Is there three?", "answer": "yes"}, {"q": "Is there four?", "answer": "yes"}, {"q": "Is there five?", "answer": "no"}]}]},
    "classify.json": {"version": "t1", "sets": [{"id": "s1", "instruction": "Which letter?", "labels": ["a", "b"], "items": [
        {"id": "k1", "text": "alpha", "label": "a", "source": "written for the test"}, {"id": "k2", "text": "again", "label": "a", "source": "written for the test"},
        {"id": "k3", "text": "beta", "label": "b", "source": "written for the test"}, {"id": "k4", "text": "bravo", "label": "b", "source": "written for the test"}]}]},
    "summarize.json": {"version": "t1", "items": [{"id": "s1", "name": "run.log", "text_file": "texts/s.txt", "source": "written for the test", "instruction": "Why did it fail?",
                                                    "max_words": 20, "facts": [["test_alpha"], ["E42"], ["run.py"], ["120"], ["4,096", "4096"]]}]},
    "notfound.json": {"version": "t1", "reply_rule": "Reply with the value only. If the text does not say, reply exactly: NOT FOUND", "max_words": 30, "items": [
        {"id": "n1", "name": "c.conf", "text_file": "texts/c.txt", "source": "written for the test", "instruction": "What is PORT?", "present": True, "answer": ["8090"]},
        {"id": "n2", "name": "c.conf", "text_file": "texts/c.txt", "source": "written for the test", "instruction": "What is COLOR?", "present": False},
        {"id": "n3", "name": "c.conf", "text_file": "texts/c.txt", "source": "written for the test", "instruction": "What is SIZE?", "present": False}]},
    "texts/a.txt": "import os\nx = 1\n", "texts/b.txt": "line one\nline two\n", "texts/c.txt": "PORT=8090\n",
    "texts/s.txt": "The test test_alpha failed with error E42 in file run.py after 120 seconds. The limit is 4096 tokens.\n",
}
# what the fake model says: per question the answers of the first and of the second time it is asked
SCRIPT_CHECK = {"Is there one?": ['{"answer":"yes","evidence":"x","line":2}'] * 2, "Is there two?": ['{"answer":"yes","evidence":"x","line":1}', '{"answer":"no","evidence":"","line":0}'],
                "Is there three?": ['{"answer":"unsure","evidence":"l","line":1}'] * 2, "Is there four?": ['{"answer":"no","evidence":"","line":0}'] * 2,
                "Is there five?": ["I cannot say", '{"answer":"no","evidence":"","line":0}']}
SCRIPT_LABEL = {"alpha": '{"label":"a"}', "again": '{"label":"b"}', "beta": '{"label":"unsure"}', "bravo": "something else"}
SCRIPT_TEXT = {"Why did it fail?": "test_alpha failed (E42) in runner.py after 120 s; limit 4,096; see L3; 77 retries", "What is PORT?": "8090", "What is COLOR?": "NOT FOUND",
               "What is SIZE?": "The size is 12."}
MODEL_TEXT = ("runner.py", "77 retries", "I cannot say", "something else", "The size is 12")


class FakeModel:
    """An OpenAI-compatible chat endpoint with scripted answers. refuse: response_format types answered with HTTP 400, like an engine that does not know them."""

    def __init__(self, refuse=(), empty_probe=False):
        self.requests, self.asked, self.refuse, self.empty_probe = [], {}, refuse, empty_probe
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                kind = (body.get("response_format") or {}).get("type")
                if kind in outer.refuse:
                    return self.reply(400, {"error": {"message": "response_format type %s is not supported" % kind}})
                system, user = body["messages"][0]["content"], body["messages"][1]["content"]
                if "screening assistant" in system:
                    q = user.rsplit("Question: ", 1)[1]
                    n = outer.asked[q] = outer.asked.get(q, 0) + 1
                    text = SCRIPT_CHECK[q][min(n, 2) - 1]
                elif "labelling assistant" in system:
                    text = next(v for k, v in SCRIPT_LABEL.items() if "| %s\n" % k in user)
                elif "test probe" in system:
                    text = "" if outer.empty_probe else "ok"
                else:
                    text = next(v for k, v in SCRIPT_TEXT.items() if "Instruction: " + k in user)
                self.reply(200, {"choices": [{"message": {"role": "assistant", "content": text}}], "usage": {"prompt_tokens": len(system + user) // 4, "completion_tokens": 5}})

            def reply(self, status, obj):
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


FAKE_ENGINE = r'''#!/usr/bin/env python3
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
args = sys.argv[1:]
if "--version" in args:
    print("version: 0 (fake)")
    sys.exit(0)
with open(args[args.index("-m") + 1] + ".args", "w") as f:
    json.dump(args, f)

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        system = body["messages"][0]["content"]
        text = '{"answer":"no","evidence":"","line":0}' if "screening" in system else '{"label":"a"}' if "labelling" in system else "NOT FOUND"
        data = json.dumps({"choices": [{"message": {"content": text}}], "usage": {"prompt_tokens": 100, "completion_tokens": 5}}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(data)

ThreadingHTTPServer(("127.0.0.1", int(args[args.index("--port") + 1])), H).serve_forever()
'''


class EndToEndTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        d = self.dir.name
        self.data = os.path.join(d, "data")
        os.makedirs(os.path.join(self.data, "t1", "texts"))
        for name, content in SMALL.items():
            with open(os.path.join(self.data, "t1", name), "w", encoding="utf-8") as f:
                f.write(content) if isinstance(content, str) else json.dump(content, f)
        self.bin = os.path.join(d, "bin")
        os.makedirs(self.bin)
        with open(os.path.join(self.bin, "nvidia-smi"), "w") as f:
            f.write("#!/bin/sh\necho 'Fake GPU, 8192 MiB, 1.0'\n")
        os.chmod(os.path.join(self.bin, "nvidia-smi"), 0o755)
        self.key_file = os.path.join(d, "key.txt")
        with open(self.key_file, "w") as f:
            f.write("test-key-0123456789\n")
        self.out = os.path.join(d, "report.json")

    def run_tool(self, *args, ok=True):
        cmd = [sys.executable, "-I", SCRIPT, "--data-dir", self.data, "--dataset", "t1", "--out", self.out, "--date", "2026-01-02"] + list(args)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=dict(os.environ, PATH=self.bin + os.pathsep + os.environ.get("PATH", "")))
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            with open(self.out) as f:
                return json.load(f), r
        return None, r

    def attach(self, model, *extra):
        return self.run_tool("--attach", model.url, "--request-model", "served-name", "--engine-name", "Fake engine", "--engine-version", "9.9", "--quantization", "Q0",
                             "--settings", "one slot", "--api-key-file", self.key_file, *extra)

    def test_attach_mode_scores_the_scripted_answers(self):
        model = FakeModel()
        self.addCleanup(model.close)
        report, r = self.attach(model)
        self.assertEqual({k: report[k] for k in ("format", "kind", "dataset", "date", "model", "quantization", "engine", "attached", "settings")},
                         {"format": 1, "kind": "quality", "dataset": "t1", "date": "2026-01-02", "model": "served-name", "quantization": "Q0", "engine": "Fake engine",
                          "attached": True, "settings": "one slot"})
        self.assertEqual(report["hardware"], {"gpu": "Fake GPU", "gpu_memory": "8192 MiB", "driver": "1.0", "engine_version": "9.9"})
        self.assertRegex(report["dataset_sha256"], r"^[0-9a-f]{64}$")
        c = report["checklist"]
        self.assertEqual((c["questions"], c["recall_yes"], c["precision_yes"], c["unsure_rate"], c["errors"], c["changed_rate"]), (5, 0.6667, 0.5, 0.2, 1, 0.4))
        self.assertEqual((c["missed"], c["false_alarm_ids"], c["changed_ids"]), (["B.2"], ["A.2"], ["A.2", "B.3"]))
        k = report["classify"]
        self.assertEqual((k["accuracy"], k["unsure"], k["confusion"]), (0.25, 2, {"s1": {"a": {"a": 1, "b": 1}, "b": {"unsure": 2}}}))   # an answer that is no label counts as unsure, like in the client
        s = report["summarize"]
        self.assertEqual((s["fact_recall"], s["invention_rate"], s["within_word_limit"], s["facts_kept"], s["invented"]), (0.8, 0.3333, 1, 4, 2))
        n = report["notfound"]
        self.assertEqual((n["absent"], n["said_not_found"], n["exact_reply"], n["not_found_recall"], n["found_right"], n["invented_answer_ids"]), (2, 1, 1, 0.5, 1, ["n3"]))
        self.assertEqual(c["no_with_evidence"], 0)
        self.assertEqual(report["run"]["requests"], 5 * 2 + 4 + 1 + 3)
        self.assertEqual((report["run"]["failed_requests"], report["run"]["answer_format"]), ({}, "json_schema"))
        self.assertGreater(report["run"]["largest_prompt_tokens"], 50)
        for line in ("recall of yes 66.7% (2 of 3)", "precision of yes 50.0% (1 of 2)", "accuracy 25.0% (1 of 4)", "planted facts kept 80.0% (4 of 5)", "said it was not there 50.0% (1 of 2, 1 as NOT FOUND)"):
            self.assertIn(line, r.stdout)

    def test_the_requests_are_the_requests_of_the_client(self):
        model = FakeModel()
        self.addCleanup(model.close)
        self.attach(model)
        reqs = [q for q in model.requests if "test probe" not in q["body"]["messages"][0]["content"]]
        self.assertEqual(len(reqs), 18)
        for q in reqs:
            self.assertEqual((q["path"], q["auth"], q["body"]["temperature"], q["body"]["stream"], q["body"]["model"]), ("/v1/chat/completions", "Bearer test-key-0123456789", 0, False, "served-name"))
            self.assertEqual([m["role"] for m in q["body"]["messages"]], ["system", "user"])
            self.assertNotIn("cache_prompt", q["body"])
        checks = [q["body"] for q in reqs if q["body"]["messages"][0]["content"] == qb.CHECK_SYSTEM]
        self.assertEqual(len(checks), 10)
        self.assertEqual(checks[0]["messages"][1]["content"], "Source: a.py\n<<<DATA\n1| import os\n2| x = 1\nDATA>>>\n\nQuestion: Is there one?")
        self.assertEqual((checks[0]["max_tokens"], checks[0]["response_format"]), (220, {"type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": qb.CHECK_SCHEMA}}))
        self.assertEqual([c["messages"][1]["content"].rsplit("Question: ", 1)[1] for c in checks], ["Is there one?", "Is there two?", "Is there three?", "Is there four?", "Is there five?"] * 2)
        label = next(q["body"] for q in reqs if q["body"]["messages"][0]["content"] == qb.CLASSIFY_SYSTEM)
        self.assertEqual(label["messages"][1]["content"], "Source: k1\n<<<DATA\n1| alpha\nDATA>>>\n\nInstruction: Which letter?\nAllowed labels: \"a\", \"b\", \"unsure\"")
        self.assertEqual((label["max_tokens"], label["response_format"]["json_schema"]["schema"]["properties"]["label"]["enum"]), (60, ["a", "b", "unsure"]))
        texts = [q["body"] for q in reqs if q["body"]["messages"][0]["content"] == qb.SUMMARY_SYSTEM]
        self.assertEqual([(t["max_tokens"], "response_format" in t) for t in texts], [(120, False)] + [(140, False)] * 3)
        self.assertTrue(texts[1]["messages"][1]["content"].endswith("Instruction: What is PORT? Reply with the value only. If the text does not say, reply exactly: NOT FOUND\nAnswer in at most 30 words."))

    def test_the_report_holds_no_address_key_path_or_model_text(self):
        model = FakeModel()
        self.addCleanup(model.close)
        answers = os.path.join(self.dir.name, "answers.json")
        report, r = self.attach(model, "--answers-out", answers)
        text = json.dumps(report) + r.stdout.replace("wrote " + self.out, "")
        for secret in (model.url, model.url.replace("http://", ""), "test-key-0123456789", self.dir.name, os.path.expanduser("~"), socket.gethostname(), REPO) + MODEL_TEXT:
            self.assertNotIn(secret, text)
        with open(answers) as f:
            raw = json.load(f)   # the raw answers go to their own file, for the person who reviews the scoring
        self.assertEqual(raw["checklist/1/B.3"], "I cannot say")
        self.assertEqual(len(raw), 18)

    def test_a_server_that_refuses_the_answer_schema_gets_the_plainer_forms(self):
        for refuse, mode, sent in ((("json_schema",), "json_object", {"json_schema": 1, "json_object": 14}), (("json_schema", "json_object"), "plain", {"json_schema": 1, "json_object": 1})):
            model = FakeModel(refuse)
            self.addCleanup(model.close)
            report, _ = self.attach(model)
            self.assertEqual(report["run"]["answer_format"], mode)
            self.assertEqual(report["checklist"]["recall_yes"], 0.6667)   # the answers are still read
            kinds = [q["body"].get("response_format", {}).get("type") for q in model.requests]
            self.assertEqual({k: kinds.count(k) for k in ("json_schema", "json_object")}, sent)

    def test_an_empty_answer_to_the_warm_up_does_not_stop_the_run(self):
        model = FakeModel(empty_probe=True)   # a model that thinks first: nothing in the content after 8 tokens
        self.addCleanup(model.close)
        report, _ = self.attach(model, "--modes", "notfound")
        self.assertEqual((report["notfound"]["found_right"], report["run"]["failed_requests"]), (1, {}))

    def test_a_server_that_is_not_there_stops_the_run_at_once(self):
        _, r = self.run_tool("--attach", "http://127.0.0.1:%d" % free_port(), "--request-model", "m", "--engine-name", "E", "--quantization", "Q", ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("the warm-up request failed", r.stderr)

    def test_modes_can_be_chosen_and_the_checklist_asked_once(self):
        model = FakeModel()
        self.addCleanup(model.close)
        report, _ = self.attach(model, "--modes", "checklist,notfound", "--passes", "1")
        self.assertEqual((report["run"]["requests"], report["checklist"]["asked_twice"], report["checklist"]["changed_rate"]), (8, 0, None))
        self.assertNotIn("classify", report)
        self.assertNotIn("summarize", report)

    def test_attach_mode_refuses_what_would_put_the_address_or_a_path_in_the_report(self):
        model = FakeModel()
        self.addCleanup(model.close)
        for args, message in ((("--attach", model.url, "--request-model", "/models/x.gguf", "--engine-name", "E", "--quantization", "Q"), "looks like a path"),
                              (("--attach", model.url, "--request-model", "m", "--engine-name", "E at " + model.url, "--quantization", "Q"), "holds the attach address"),
                              (("--attach", model.url, "--request-model", "m", "--engine-name", "E"), "attach mode needs --quantization"),
                              (("--attach", model.url, "--request-model", "m", "--engine-name", "E", "--quantization", "Q", "--engine", "/bin/true"), "does not work with --attach")):
            _, r = self.run_tool(*args, ok=False)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(message, r.stderr)
        self.assertEqual(model.requests, [])

    def engine(self):
        path = os.path.join(self.dir.name, "llama-server")
        with open(path, "w") as f:
            f.write(FAKE_ENGINE)
        os.chmod(path, 0o755)
        model = os.path.join(self.dir.name, "Tiny-Q2_0.gguf")
        open(model, "w").close()
        return path, model

    def test_own_server_mode_starts_one_slot_with_the_small_context_and_stops_it(self):
        engine, model = self.engine()
        report, _ = self.run_tool("--engine", engine, "--model", model, "--port", str(free_port()))
        with open(model + ".args") as f:
            args = json.load(f)
        for flag, value in (("-c", "4096"), ("-np", "1"), ("-ngl", "99"), ("-t", "4")):
            self.assertEqual(args[args.index(flag) + 1], value)
        self.assertEqual((report["model"], report["quantization"], report["engine"], report["context"]), ("Tiny-Q2_0", "Q2_0", "llama.cpp", 4096))
        self.assertEqual(report["hardware"]["gpu"], "Fake GPU")
        self.assertIn("fake", report["hardware"]["engine_version"])
        self.assertEqual((report["checklist"]["recall_yes"], report["checklist"]["changed_rate"], report["notfound"]["not_found_recall"]), (0.0, 0.0, 1.0))
        text = json.dumps(report)
        for secret in (self.dir.name, os.path.expanduser("~"), socket.gethostname()):
            self.assertNotIn(secret, text)
        port = args[args.index("--port") + 1]
        with socket.socket() as s:   # the test server is gone
            self.assertNotEqual(s.connect_ex(("127.0.0.1", int(port))), 0)

    def test_extra_engine_arguments_reach_the_server_and_the_report(self):
        engine, model = self.engine()
        report, _ = self.run_tool("--engine", engine, "--model", model, "--port", str(free_port()), "--modes", "classify", "--engine-arg=--reasoning", "--engine-arg=off")
        with open(model + ".args") as f:
            args = json.load(f)
        self.assertEqual(args[-2:], ["--reasoning", "off"])
        self.assertEqual(report["engine_args"], "--reasoning off")
        _, r = self.run_tool("--engine", engine, "--model", model, "--engine-arg=--lora=/models/x.gguf", ok=False)
        self.assertIn("takes no path", r.stderr)

    def test_cpu_mode_names_the_cpu_and_starts_the_engine_without_gpu_layers(self):
        engine, model = self.engine()
        report, _ = self.run_tool("--engine", engine, "--model", model, "--port", str(free_port()), "--cpu", "8", "--ctx", "2048", "--modes", "classify")
        with open(model + ".args") as f:
            args = json.load(f)
        self.assertEqual((args[args.index("-ngl") + 1], args[args.index("-t") + 1], args[args.index("-c") + 1]), ("0", "8", "2048"))
        self.assertNotIn("engine_args", report)
        hw = report["hardware"]
        self.assertIn("(CPU, 8 threads)", hw["gpu"])
        self.assertNotIn("Fake GPU", hw["gpu"])
        self.assertTrue(hw["cpu_only"])
        self.assertIn("fake", hw["engine_version"])


class DatasetV1Test(unittest.TestCase):
    """The committed dataset: complete, every item with its answer and its source, small enough for a 4,096-token context, and unchanged."""

    @classmethod
    def setUpClass(cls):
        cls.data = qb.load_dataset("v1")

    def test_the_dataset_has_not_changed_since_models_were_scored_on_it(self):
        self.assertEqual(self.data["sha256"], V1_SHA256, "dataset v1 changed: items are never edited after a model was scored on them, add a new version instead")

    def test_checklist_items(self):
        items = self.data["checklist"]
        self.assertGreaterEqual(len(items), 60)
        self.assertEqual(len({i["id"] for i in items}), len(items))
        with_yes = 0
        for i in items:
            self.assertIn(i["kind"], ("code", "diff", "log"))
            self.assertTrue(i["source"] and i["name"])
            self.assertTrue(2 <= len(i["questions"]) <= 4, i["id"])
            self.assertTrue(1000 <= len(i["text"]) <= 8000, i["id"])   # about 300 to 3,000 tokens
            self.assertLessEqual(len(qb.numbered(i["text"])[0]), qb.CLIENT_CHUNK_CHARS)   # one request per question in the client too
            for q in i["questions"]:
                self.assertIn(q["answer"], ("yes", "no"))
                self.assertTrue(q["q"].endswith("?"))
            with_yes += any(q["answer"] == "yes" for q in i["questions"])
        self.assertTrue(0.4 <= with_yes / len(items) <= 0.6, with_yes)   # about half have the problem
        self.assertEqual({i["kind"] for i in items}, {"code", "diff", "log"})

    def test_classify_items(self):
        n = 0
        for s in self.data["classify"]:
            self.assertGreaterEqual(len(s["labels"]), 2)
            self.assertNotIn("unsure", s["labels"])
            for i in s["items"]:
                n += 1
                self.assertIn(i["label"], s["labels"])
                self.assertTrue(i["text"] and i["source"])
            self.assertEqual({i["label"] for i in s["items"]}, set(s["labels"]))   # every label is used
        self.assertGreaterEqual(n, 40)

    def test_summary_sources_hold_their_facts(self):
        items = self.data["summarize"]
        self.assertGreaterEqual(len(items), 12)
        for i in items:
            self.assertTrue(5 <= len(i["facts"]) <= 8, i["id"])
            self.assertTrue(i["source"] and i["instruction"] and 10 <= i["max_words"] <= 200)
            self.assertLessEqual(len(i["text"]), 8000)
            for alts in i["facts"]:
                self.assertTrue(qb.has_fact(alts[:1], i["text"]), "%s: %r is not in the text" % (i["id"], alts[0]))   # the first spelling is the one of the text

    def test_not_found_items_and_controls(self):
        nf = self.data["notfound"]
        absent = [i for i in nf["items"] if not i["present"]]
        present = [i for i in nf["items"] if i["present"]]
        self.assertGreaterEqual(len(absent), 20)
        self.assertGreaterEqual(len(present), 8)   # controls: always saying NOT FOUND must not win
        self.assertIn("NOT FOUND", nf["reply_rule"])
        for i in present:
            self.assertTrue(qb.has_fact(i["answer"][:1], i["text"]), i["id"])
        for i in nf["items"]:
            self.assertTrue(i["source"] and i["instruction"].endswith("?"))
            self.assertLessEqual(len(i["text"]), 8000)

    def test_the_hash_covers_every_text(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        shutil.copytree(os.path.join(qb.DATA_ROOT, "v1"), os.path.join(d, "v1"))
        self.assertEqual(qb.load_dataset("v1", d)["sha256"], self.data["sha256"])
        with open(os.path.join(d, "v1", "texts", "c01.txt"), "a") as f:
            f.write("\n")
        self.assertNotEqual(qb.load_dataset("v1", d)["sha256"], self.data["sha256"])
        self.assertEqual(len(hashlib.sha256(b"").hexdigest()), len(self.data["sha256"]))


if __name__ == "__main__":
    unittest.main()
