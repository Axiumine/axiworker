# How we score the models, and why with our own tests

The speed tables in this folder say how fast a model answers. They say nothing about whether the answers are good. A fast model that misses half of the real problems is worse than no worker at all, because the agent trusts a quiet `no`. So every model also gets a quality score, from tests we wrote for the jobs the Axiworker really does.

Status: the scoring tool is `dispatcher/tools/quality_bench.py`, its items are in `dispatcher/tools/quality_data/v1/`, and the first scores are in the model pages of this folder and in the [index](README.md#quality-of-the-answers). Anybody can rerun them. The tool, the dataset v1 (items and answers) and the first runs were written by Fable 5.2. The answers of dataset v1 were written before any model saw an item, and still need a review by a person: until then the scores are provisional.

## The jobs

The big model (Claude Code, a CI script) hands the worker three kinds of work:

| Job | What the worker gets | What comes back |
|---|---|---|
| Checklist | one text (a file, a diff, a log chunk) and a few yes/no questions | `yes`, `no` or `unsure` per question |
| Classify | one item and a list of labels | one label |
| Summarize | a long file, log or diff and an instruction | a short summary |

The worker's answers are hints. The big model reads every `yes` and `unsure` itself, and treats `no` as "not flagged". That decides what we measure: a wrong `yes` costs a little reading time, a wrong `no` hides a real problem, and an invented fact in a summary sends the big model the wrong way.

## Why not only the public benchmarks

Public sets are useful and we will run a few of them as a sanity check, so a model can be compared with the numbers its authors publish:

- BoolQ and SST-2 for yes/no and labelling, IFEval for following instructions, MMLU for general knowledge, CNN/DailyMail with ROUGE for summaries.

They cannot be the score, for four reasons:

1. **They test something else.** None asks "does this diff build SQL by string concatenation?" or "which tests fail in this log, and why?". The text is news, reviews and Wikipedia, not code, diffs and logs. A model can be good at one and weak at the other, and small 1-bit and ternary models often are.
2. **They do not weigh errors the way we do.** One accuracy number treats a missed problem and a false alarm alike. For a flagging worker the recall of `yes` matters most, and the share of `unsure` matters too.
3. **ROUGE does not measure a good summary.** It counts shared words, so a summary that drops the one failing test can score well. We need to know whether the facts that matter survived and none was invented.
4. **Public sets leak into training data.** A small model trained on them looks better than it is on new text. Our items are written from this repository and from logs it produced, and new ones can be added at any time.

## What we measure

All with temperature 0, the same prompts for every model, the same items in the same order.

**Checklist (yes/no).** Items are real code, diffs and log chunks with a known answer for each question, with the problem planted in about half of them.
- Recall of `yes`: of the items that really have the problem, how many got `yes` (an `unsure` counts as a catch, a `no` as a miss).
- Precision of `yes`: of the `yes` answers, how many were right.
- `unsure` rate, and how often the same question gets a different answer when asked twice (the whole list is asked a second time after the first).
- Mistakes (a missed `yes`, or a `yes` that was wrong) by question length, by text length and by kind of text (code, diff, log).
- An answer that cannot be read is an error, as in the client: not a catch, not a `yes`, counted on its own.
- A `no` with a text in its evidence field is counted too: the prompt asks for an empty one, and the client drops it. It says how well a model follows the answer format, and a model that describes the problem there and still answers `no` hides it.

**Classify.** Accuracy and the confusion between labels, on labelled issues, commit messages and log lines.

**Summarize.** No judge model, so the score is the same on every rerun:
- Planted-fact recall: N facts (a failing test name, an error code, a file name, a number) are in the source; we count by string match how many are in the summary.
- Invention rate: names, numbers and file names in the summary that are not in the source. A number counts when it has two digits or more (a count such as "3 tests failed" is often right and not written in the source); a name counts when it is not a plain word: a file name, a path, `snake_case`, `camelCase`, a dotted name, a word with digits. A line reference such as `L120` is the citation the prompt asks for and is not counted.
- Length: within the word limit asked for. A summary more than 1.3 times over the limit is cut by the client, and the facts are counted on what is left, as the big model would get it.

**Other jobs the big model may hand over** (extract one field, find the line that says X, say "not found" when it is not there) are scored like the checklist. The "not found" items matter most: a small model that always finds something is dangerous.
- The question asks for one value and for the reply `NOT FOUND` when the text does not hold it. An item whose text does not hold the answer is right when the model says so, and wrong when it gives a value.
- Any plain "the text does not say" counts, not only the exact reply: nothing was invented, and that is what the measure is about. The report also says how often the exact reply came.
- Controls: some items do hold the answer, and are right when the value is in the reply. A model that always says `NOT FOUND` does not win.

## How it is run

`quality_bench.py` sends every item with the prompts of the real client (`mcp/lib/lwlib.cjs`: the same system text, the same data block with line numbers, the same answer format and the same parsing; a test fails when the two drift apart), one request at a time, to its own `llama-server` with one slot and a context of 4,096 tokens, or to a server you started (`--attach`). Never to the live worker.

```
python3 -I dispatcher/tools/quality_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --out quality.json
python3 -I dispatcher/tools/quality_bench.py --attach http://127.0.0.1:8100 --request-model NAME --engine-name vLLM --quantization BF16 --out quality.json
```

A model that thinks before it answers spends the client's answer tokens (220 for a check) on its thoughts and returns an empty answer. The worker would get the same, so the test counts these as failed requests ("empty"), and the scores show it. Such a model is scored a second time with thinking off (`--engine-arg=--reasoning --engine-arg=off` for llama.cpp; the arguments are written to the report), as its own chapter.

The report (`format` 1, `kind` quality) holds the scores, the ids of the items that went wrong, the dataset version with the SHA-256 of its files, the GPU or CPU, the engine version and the names you gave. It holds no host name, path, address or key, and no text a model wrote; `--answers-out FILE` keeps the raw answers for a person who checks the scoring. Copy the report to `docs/benchmarks/<model>/data/<gpu>/<quant>/<engine>-quality.json` and run `bench_page.py`: the scores appear in the model's page, beside the speed tables.

## How to read a score

- A model is good enough for a job when the recall of `yes` is high and the invention rate is low on that job, and not before. We publish the numbers, not a single grade.
- The score belongs to the model and quantization, not to the engine: the same file on vLLM and llama.cpp should score the same. If it does not, one engine has a bug or a different template, and that is worth a report.
- Speed and quality go side by side in each model's page, so the trade-off is visible: a model that is twice as fast and misses twice as much is not a bargain.

## Rules for the items

- Metadata only in the published data: items come from this public repository or are written for the test. No private code, logs, keys or personal text, ever.
- Every item has its answer written down before any model sees it, and the answer is reviewed by a person. Each item names its source (a path of this repository, the command whose output it is, or "written for the test").
- New items are welcome as pull requests, with the answer and where the text comes from. Items are never changed after a model has been scored on them: they are added in a new version of the set, and the version is in every report.
