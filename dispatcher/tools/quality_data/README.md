# Quality test data

The items of `dispatcher/tools/quality_bench.py`, one folder per version. How the scores are made and why the tests are our own: [docs/benchmarks/scoring.md](../../../docs/benchmarks/scoring.md). Both versions were written by Fable 5.2. Use **v2** to compare models: v1 is too small for that (one question is two points of its scores) and is kept because scores were published on it.

| File | Job | What an item is |
|---|---|---|
| `checklist.json` | checklist | a text (`text_file`), its `kind` (code, diff or log; v2 also config), and 2 to 4 `questions`, each with its `answer` (`yes` or `no`) |
| `classify.json` | classify | sets of short items; a set has one `instruction` and its `labels`, an item has its `text` and its `label` |
| `summarize.json` | summarize | a text, an `instruction`, a word limit (`max_words`) and 5 to 8 `facts` the summary must keep |
| `notfound.json` | not found | a text and a question about one value; `present` false means the text does not hold it and the right reply is NOT FOUND |
| `texts/*.txt` | | the texts, one file each, so a person can read and review them |
| `families.json` | checklist (v2) | the question families: the exact wording of each question, what counts as `yes`, what looks like it and is `no`, and the borderline cases that are kept out of the texts |

Every item has a `source`: a path of this repository with its lines and commit, the command whose output it is, or "written for the test". A `planted` field of a checklist item says which lines were added for the test and why. A fact of a summary is a list of spellings; the first is the one in the text, and any of them in the summary counts.

## Version v1

- 68 checklist items with 203 questions (42 code, 12 diff, 14 log; 37 items hold at least one `yes`, 47 questions are `yes`), 40 classify items in 3 sets (commit types, log lines, issues), 12 summary sources with 74 facts, 32 not-found items (20 without the answer, 12 controls with it).
- Texts are 300 to 2,900 tokens; the largest request with its answer stays under 4,096 tokens, so a model with a short context can take the test.
- Code and diffs are from this repository (commit `79953f8` and its history); logs are the output of this repository's tests or written in the format of its programs; the problems (an SQL string built by joining, a swallowed exception, a failed test ...) are planted in about half of the items. Nothing private: no real host, address, key or person.
- The answers were written before any model saw an item. **They still need a review by a person**: until then the published scores are provisional.

## Version v2

Made to rank models: about four times the size of v1, with look-alikes that a model which reads carelessly gets wrong.

| Part | Size | What is new against v1 |
|---|---|---|
| Checklist | 196 texts, 645 questions: 221 `yes`, 424 `no` | 85 code texts in 13 languages (Python, JavaScript, TypeScript, Go, Rust, C, Java, Kotlin, C#, Ruby, PHP, shell, SQL), 38 configuration files (nginx, systemd, Dockerfile, Kubernetes, compose, Terraform, GitHub Actions, sshd, PostgreSQL ...), 33 diffs, 40 logs of 12 formats. 379 of the `no` are hard negatives |
| Classify | 10 sets, 672 items, 16 items for every label | commit types, causes in log lines, kinds of issue, kinds of file, semantic-version steps, programming languages, classes of HTTP status, review comments, scanner findings, replies of users. 181 items are marked ambiguous, with a note |
| Summarize | 32 texts, 231 facts, 177 traps | 16 machine outputs (test runs, CI and build logs, journals, deploy and backup logs, reports) and 16 texts by people (diffs, changelogs, incident reports, advisories, runbooks) |
| Not found | 125 questions on 28 texts: 79 without the answer, 46 controls with it | every one of the 79 has a near miss: a similar value for another thing |

- **Where the texts are from.** 40 checklist texts and 4 commit subjects are real text of this repository (commit `f8d631d`: code, workflows, unit templates, diffs of commits, output of its tests), about half of them with a few lines planted for the test; their `source` names the file, the lines and the commit. Everything else is written for the test. Nothing private: no real host, address, key or person; the private-reference scan of the repository passes on every file.
- **Checklist questions are families.** One wording per family (`families.json`), asked with both answers across the set, so the wording never gives an answer away: answering `no` to everything is right for 65.7% of the questions and catches nothing, and knowing the more frequent answer of each family adds 0.2 points. A `yes` has `why`, `lines` and `quote` (the lines of the text that show it). A `no` with `near` is a hard negative: the text holds something that looks like the problem and is not (the safe form of the same call, the word in a comment or in the name of a test that passed, the number in another field, the line a diff removes instead of adds), and `near_lines` says where.
- **Balance.** 142 texts hold at least one `yes` and 54 hold none, and the two groups have the same median length (3,258 and 3,234 characters). The `yes` is the first, second or third question of its text about equally often (69, 67, 71; 14 times the fourth).
- **Classify.** `difficulty` is `ambiguous` when two labels can be argued (or a careless reader picks another one); the `note` says why the label is the more defensible. No label is told by one word or by the length of its items.
- **Summaries.** `facts` as in v1. `traps` are in the text, look like a fact and are not one (the test with almost the same name that passed, the old value beside the new one, the plan beside the measurement): they are for the reviewer and are not scored.
- **Not found.** `absent_terms` are strings that are nowhere in the text (the name of the thing asked for), `why_absent` says what the text holds instead, `near` quotes the similar value. Every text has questions of both kinds, and the same question forms are used for both.
- **Size of the requests.** Texts are about 300 to 2,700 tokens. The largest request with its answer is 3,713 tokens on the tokenizer that makes the most of it (counted with the tokenizer of each of the seven models of `docs/benchmarks` before the first run), so the whole set fits a context of 4,096.
- **How the answers were checked.** Every answer was written with its item, before any model saw it; a validator held every part to the rules above. Then a second reader who did not see the answers went through **every** item (not a sample): 644 of the 645 checklist answers were the same and 1 was called unclear; 668 of the 672 labels were the same; all 125 not-found answers were the same; summaries written without the fact lists kept 230 of the 231 facts. Those 6 items were fixed without changing an answer (5 texts made unambiguous, more spellings for 1 fact), 13 more labels were marked ambiguous, and a few inconsistent details of texts were corrected, all before the first run. The second reader was another session of the same model family as the author, not a person.
- **A person reviewed the answers of v2 on 2026-12-11** (the maintainer of the repository). No item was changed by that review: the dataset hash is the same. The scores of v1 stay provisional. The items a later reviewer should read first are the hard negatives (`near`), the ambiguous labels (`note`), and the summaries' facts.

## Rules

- Items are never changed after a model was scored on them. A correction or a new item is a new version (`v2/`), and every report names the version and the SHA-256 of its files. `dispatcher/tests/test_quality_bench.py` fails when `v1` or `v2` changes.
- New items are welcome as pull requests: the text, the answer, the source. Only public text: this repository or text written for the test.
