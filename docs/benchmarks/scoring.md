# How we score the models, and why with our own tests

The speed tables in this folder say how fast a model answers. They say nothing about whether the answers are good. A fast model that misses half of the real problems is worse than no worker at all, because the agent trusts a quiet `no`. So every model also gets a quality score, from tests we wrote for the jobs the Axiworker really does.

Status: the scoring tool is `dispatcher/tools/quality_bench.py`, its items are in `dispatcher/tools/quality_data/` (one folder per version), and the scores are in the model pages of this folder and in the [index](README.md#quality-of-the-answers). Anybody can rerun them. The tool, the datasets (items and answers) and the runs were written by Fable 5.2. The answers were written before any model saw an item. A person (the maintainer of the repository) reviewed the answers of v2 on 2026-12-11. The answers of v1 still need a review by a person: until then the v1 scores are provisional.

There are two versions of the dataset. **v1** is small (47 questions whose answer is `yes`, 40 items to label, 74 planted facts, 20 "not found" items): one question is two points of a score, and gaps of five points or more between two models can be chance. **v2** is about four times as large, has harder look-alikes, and is run twice for every model; it is the one to rank models with. The scores of the two versions are not comparable, so the tables never mix them: every row names its dataset.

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

All with temperature 0, the same prompts for every model, the same items in the same order (and, from dataset v2 on, a second run with the items in the reverse order).

**Checklist (yes/no).** Items are code, diffs, log chunks and (from v2 on) configuration files with a known answer for each question; about a third of the questions have the answer `yes`. Many of the others are look-alikes: the safe form of the same thing, the word in a comment or in the name of a test, the number in another field, the line that a diff removes. In v2 every question is one of a list of families (`quality_data/v2/families.json` says what counts as `yes` for each), and every family is asked with both answers, so the wording of a question does not give its answer away.
- Recall of `yes`: of the items that really have the problem, how many got `yes` (an `unsure` counts as a catch, a `no` as a miss).
- Precision of `yes`: of the `yes` answers, how many were right.
- `unsure` rate, and how often the same question gets a different answer when asked twice (the whole list is asked a second time after the first).
- Mistakes (a missed `yes`, or a `yes` that was wrong) by question length, by text length and by kind of text (code, diff, log).
- An answer that cannot be read is an error, as in the client: not a catch, not a `yes`, counted on its own.
- A `no` with a text in its evidence field is counted too: the prompt asks for an empty one, and the client drops it. It says how well a model follows the answer format, and a model that describes the problem there and still answers `no` hides it.

**Classify.** Accuracy and the confusion between labels, on labelled issues, commit messages and log lines; v2 adds file paths, version changes, code snippets, access-log lines, review comments, scanner findings and replies of users. About a quarter of the items of v2 are marked ambiguous: two labels can be argued, and a note says why one is the more defensible.

**Summarize.** No judge model, so the score is the same on every rerun:
- Planted-fact recall: N facts (a failing test name, an error code, a file name, a number) are in the source; we count by string match how many are in the summary.
- Invention rate: names, numbers and file names in the summary that are not in the source. A number counts when it has two digits or more (a count such as "3 tests failed" is often right and not written in the source); a name counts when it is not a plain word: a file name, a path, `snake_case`, `camelCase`, a dotted name, a word with digits. A line reference such as `L120` is the citation the prompt asks for and is not counted.
- Length: within the word limit asked for. A summary more than 1.3 times over the limit is cut by the client, and the facts are counted on what is left, as the big model would get it.
- The texts of v2 hold traps beside the facts: the test with almost the same name that passed, the limit beside the measured value, the old version beside the new one. They are listed with each item for the reviewer; they are not scored on their own, but a model that mixes them up loses the fact.

**Other jobs the big model may hand over** (extract one field, find the line that says X, say "not found" when it is not there) are scored like the checklist. The "not found" items matter most: a small model that always finds something is dangerous.
- The question asks for one value and for the reply `NOT FOUND` when the text does not hold it. An item whose text does not hold the answer is right when the model says so, and wrong when it gives a value.
- Any plain "the text does not say" counts, not only the exact reply: nothing was invented, and that is what the measure is about. The report also says how often the exact reply came.
- Controls: some items do hold the answer, and are right when the value is in the reply. A model that always says `NOT FOUND` does not win.
- In v2 most of the items without the answer have a near miss: the text gives a similar value for another thing (the timeout of another phase, the port of another service).

## How it is run

`quality_bench.py` (`--dataset v1` or `v2`) sends every item with the prompts of the real client (`mcp/lib/lwlib.cjs`: the same system text, the same data block with line numbers, the same answer format and the same parsing; a test fails when the two drift apart), one request at a time, to its own `llama-server` with one slot and a context of 4,096 tokens, or to a server you started (`--attach`). Never to the live worker.

```
python3 -I dispatcher/tools/quality_bench.py --engine /path/to/llama-server --model /path/to/model.gguf --out quality.json
python3 -I dispatcher/tools/quality_bench.py --attach http://127.0.0.1:8100 --request-model NAME --engine-name vLLM --quantization BF16 --out quality.json
```

A model that thinks before it answers spends the client's answer tokens (220 for a check) on its thoughts and returns an empty answer. The worker would get the same, so the test counts these as failed requests ("empty"), and the scores show it. Such a model is scored a second time with thinking off (`--engine-arg=--reasoning --engine-arg=off` for llama.cpp; the arguments are written to the report), as its own chapter.

The report (`format` 1, `kind` quality) holds the scores, the ids of the items that went wrong, the dataset version with the SHA-256 of its files, the GPU or CPU, the engine version and the names you gave. It holds no host name, path, address or key, and no text a model wrote; `--answers-out FILE` keeps the raw answers for a person who checks the scoring. Copy the report to `docs/benchmarks/<model>/data/<gpu>/<quant>/<engine>-quality.json` (dataset v1) or `<engine>-quality-v2-run1.json` and `<engine>-quality-v2-run2.json` (the two runs of dataset v2) and run `bench_page.py`: the scores appear in the model's page, beside the speed tables, one section and one table row per dataset version.

## How much of a difference is chance

Two things move a score without the model being better or worse.

- **The run.** With temperature 0 a model gives the same answer to the same request, but the order of the requests changes what the server has in its cache, and a few answers flip. So every model is scored twice on v2: once with the items in the order of the dataset, once reversed (`--order reversed`; `--order shuffled --seed N` is there too). The tables show the mean of the two runs and, after a plus-minus sign, half the distance between them. This part is small.
- **The number of items.** A score is a share of a limited number of items, and another set of the same size would give another share. The model pages give a 95% interval beside every score (a Wilson interval on the number of items). With the 47 `yes` questions of v1 a recall of 80% means "between 66% and 89%"; a score on 200 questions is known to about plus or minus 5 or 6 points, one on 600 items to about 3. Two models whose intervals overlap widely are not told apart, however the means are ordered. The questions about one text are not independent, so the true range is somewhat wider than the interval.

Read a ranking with both in mind: a gap that is several times the run-to-run difference and larger than the interval is real; a gap of two points on 200 questions is not.

## How to read a score

- A model is good enough for a job when the recall of `yes` is high and the invention rate is low on that job, and not before. We publish the numbers, not a single grade.
- The score belongs to the model and quantization, not to the engine: the same file on vLLM and llama.cpp should score the same. If it does not, one engine has a bug or a different template, and that is worth a report.
- Speed and quality go side by side in each model's page, so the trade-off is visible: a model that is twice as fast and misses twice as much is not a bargain.

## Rules for the items

- Metadata only in the published data: items come from this public repository or are written for the test. No private code, logs, keys or personal text, ever.
- Every item has its answer written down before any model sees it, and the answer is reviewed by a person. Each item names its source (a path of this repository, the command whose output it is, or "written for the test").
- New items are welcome as pull requests, with the answer and where the text comes from. Items are never changed after a model has been scored on them: they are added in a new version of the set, and the version is in every report.
