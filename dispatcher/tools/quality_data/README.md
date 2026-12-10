# Quality test data

The items of `dispatcher/tools/quality_bench.py`, one folder per version. How the scores are made and why the tests are our own: [docs/benchmarks/scoring.md](../../../docs/benchmarks/scoring.md). Dataset v1 was written by Fable 5.2.

| File | Job | What an item is |
|---|---|---|
| `checklist.json` | checklist | a text (`text_file`), its `kind` (code, diff or log), and 2 to 4 `questions`, each with its `answer` (`yes` or `no`) |
| `classify.json` | classify | sets of short items; a set has one `instruction` and its `labels`, an item has its `text` and its `label` |
| `summarize.json` | summarize | a text, an `instruction`, a word limit (`max_words`) and 5 to 8 `facts` the summary must keep |
| `notfound.json` | not found | a text and a question about one value; `present` false means the text does not hold it and the right reply is NOT FOUND |
| `texts/*.txt` | | the texts, one file each, so a person can read and review them |

Every item has a `source`: a path of this repository with its lines and commit, the command whose output it is, or "written for the test". A `planted` field of a checklist item says which lines were added for the test and why. A fact of a summary is a list of spellings; the first is the one in the text, and any of them in the summary counts.

## Version v1

- 68 checklist items with 203 questions (42 code, 12 diff, 14 log; 37 items hold at least one `yes`, 47 questions are `yes`), 40 classify items in 3 sets (commit types, log lines, issues), 12 summary sources with 74 facts, 32 not-found items (20 without the answer, 12 controls with it).
- Texts are 300 to 2,900 tokens; the largest request with its answer stays under 4,096 tokens, so a model with a short context can take the test.
- Code and diffs are from this repository (commit `79953f8` and its history); logs are the output of this repository's tests or written in the format of its programs; the problems (an SQL string built by joining, a swallowed exception, a failed test ...) are planted in about half of the items. Nothing private: no real host, address, key or person.
- The answers were written before any model saw an item. **They still need a review by a person**: until then the published scores are provisional.

## Rules

- Items are never changed after a model was scored on them. A correction or a new item is a new version (`v2/`), and every report names the version and the SHA-256 of its files. `dispatcher/tests/test_quality_bench.py` fails when `v1` changes.
- New items are welcome as pull requests: the text, the answer, the source. Only public text: this repository or text written for the test.
