#!/usr/bin/env python3
"""Write the benchmark pages of docs/benchmarks/ from the JSON files that dispatcher/tools/slot_bench.py wrote.

Layout (one folder per model, one page per GPU, one chapter per quantization, the numbers in data/):

    docs/benchmarks/README.md                         index: the table of every model on every GPU (between the markers), how to send a result
    docs/benchmarks/tests.md                          what the two tests are, how to read them (written by hand)
    docs/benchmarks/featured.txt                      the model folders whose rows go into the short table of the repository README (one per line, # comments); without the file every model is listed
    docs/benchmarks/<model>/README.md                 written here: the GPUs tested with this model
    docs/benchmarks/<model>/<gpu>.md                  written here: the page of one GPU, a chapter for each quantization
    docs/benchmarks/<model>/data/<gpu>/<quant>/<engine>-yesno.json    slot_bench.py --mode yesno --quantization <quant> --engine-name <engine> --out ... (required)
    docs/benchmarks/<model>/data/<gpu>/<quant>/<engine>-summary.json  slot_bench.py --mode summary ... (optional)
    docs/benchmarks/<model>/data/<gpu>/<quant>/<engine>-vram.json     slot_bench.py ... --clients 1 --per 1 (optional: VRAM per slot count)
    docs/benchmarks/<model>/data/<gpu>/<quant>/<engine>-quality.json  quality_bench.py --out ... (optional: how good the answers are, see scoring.md)
    docs/benchmarks/<model>/data/<gpu>/<quant>/<engine>-quality-<label>.json   more quality reports of the same chapter: another dataset version, or
                                                                      another run of one (v2-run1, v2-run2 ...)

A quality file may carry a "note" (added by hand, like the note of a speed run): it is printed above the scores. A chapter needs the yes/no file or the quality file. With only the quality file it is a chapter with the quality scores alone (a model scored on an
engine build that has no speed run). The index README gets a second table, of the quality scores, between its quality markers when it has them.

The quality reports of a chapter are grouped by the dataset version they name ("dataset" in the report): every version is a row of its own in
the tables and a section of its own in the page, so the scores of two versions are never mixed. Several reports of one version are runs of it
(in file-name order): the tables then show the mean of the runs and, after a plus-minus sign, half the distance between the lowest and the highest run.

A result of an engine that was started by the contributor and attached by URL (slot_bench.py --attach: vLLM, SGLang ...) has "slots": null in its
runs: it is shown as ONE column called "engine default" (the engine decides its own concurrency), with its "settings" text under the tables.

<model> and <gpu> are folder names you choose (lower case, for example bonsai-8b and rtx-pro-4000-blackwell); <quant> is the quantization as the
file says, for example Q1_0 or Q2_0, and <engine> the inference engine as a file name, for example llama-cpp. The page shows the names the JSON files carry.

Add a result: copy the files into data/, then

    python3 -I dispatcher/tools/bench_page.py docs/benchmarks            write every page
    python3 -I dispatcher/tools/bench_page.py docs/benchmarks --check    exit 1 when a page differs from its data (used by the tests and CI)

The pages are generated, never edited by hand: change the data or this script. Standard library only; the output is deterministic.
"""
import argparse
import glob
import json
import math
import os
import re
import sys

START, END = "<!-- bench-table:start -->", "<!-- bench-table:end -->"
SHORT_SLOTS = (1, 4)  # the slot counts of the short tables of the repository README: one slot, and the most that the featured models were run with
QSTART, QEND = "<!-- quality-table:start -->", "<!-- quality-table:end -->"


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


DEFAULT = "engine default"


def attached(report):
    """True for a run of slot_bench.py --attach: no slot count (slots is null), the engine's own concurrency."""
    return any(r["slots"] is None for r in report["runs"])


def runs_by_slots(report):
    """{slot count: run}; an attached engine has the one key None."""
    return {r["slots"]: r for r in report["runs"]}


def slot_label(s):
    return DEFAULT if s is None else "%d slot%s" % (s, "" if s == 1 else "s")


def slot_columns(keys):
    """Column keys in order: the slot counts up, then None (engine default) at the end when any."""
    keys = set(keys)
    return sorted(k for k in keys if k is not None) + ([None] if None in keys else [])


def cell(text):
    """Free text of a report made safe for a table row or a line of a page."""
    return " ".join(str(text).replace("|", "/").replace("`", "'").split())


def settings_of(report):
    return cell(report.get("settings") or next((r.get("settings") for r in report["runs"] if r.get("settings")), "") or "not given")


def clients_of(report):
    return sorted({int(k.split("_")[1]) for r in report["runs"] for k in r if k.startswith("clients_")})


def num(v, kind):
    return {"rps": "%.2f", "p95": "%.1f s", "tps": "%d"}[kind] % v


def table(report, metric, kind):
    runs = runs_by_slots(report)
    slots = slot_columns(runs)
    out = "| Clients | " + " | ".join(slot_label(s) for s in slots) + " |\n|---|" + "---|" * len(slots) + "\n"
    for c in clients_of(report):
        out += "| %d | " % c + " | ".join(num(runs[s]["clients_%d" % c][metric], kind) for s in slots) + " |\n"
    return out


def at(report, clients, metric):
    runs = runs_by_slots(report)
    return [runs[s]["clients_%d" % clients][metric] for s in slot_columns(runs)]


def gains(report, min_clients):
    """Percent gain of every slot count above 1 over one slot, for the client counts from min_clients up: (low, high) per slot count."""
    runs = runs_by_slots(report)
    eligible = [c for c in clients_of(report) if c >= min_clients] or clients_of(report)[-1:]
    out = {}
    for s in sorted(runs):
        if s == 1:
            continue
        g = [100.0 * (runs[s]["clients_%d" % c]["req_per_s"] / runs[1]["clients_%d" % c]["req_per_s"] - 1) for c in eligible]
        out[s] = (min(g), max(g))
    return out, eligible[0]


QUALITY_FILE = re.compile(r"^(.+?)-quality(?:-[A-Za-z0-9._-]+)?\.json$")


def natural(name):
    """Sort key that puts v2 before v10."""
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", str(name))]


def quality_of(quant_dir, eng):
    """The quality reports of one chapter, grouped by dataset version: [{"dataset": name, "runs": [report, ...], "files": [file name, ...]}],
    versions in their natural order, the runs of a version in the natural order of their file names (run2 before run10)."""
    groups = {}
    found = glob.glob(os.path.join(quant_dir, glob.escape(eng) + "-quality.json")) + glob.glob(os.path.join(quant_dir, glob.escape(eng) + "-quality-*.json"))
    for f in sorted(found, key=lambda f: natural(os.path.basename(f)[len(eng) + len("-quality"):])):   # ".json" first, then "-v2-run1.json", "-v2-run2.json" ... "-v2-run10.json"
        m = QUALITY_FILE.match(os.path.basename(f))
        if not m or m.group(1) != eng:
            continue
        report = load(f)
        g = groups.setdefault(str(report.get("dataset", "")), {"dataset": str(report.get("dataset", "")), "runs": [], "files": []})
        g["runs"].append(report)
        g["files"].append(os.path.basename(f))
    return [groups[k] for k in sorted(groups, key=natural)]


def pages_of(model_dir):
    """{gpu_slug: {(quant, engine_slug): (yesno or None, summary or None, vram or None, quality groups)}} of one model folder. A chapter has the
    yes/no file, a quality file or both; the quality groups are those of quality_of() (an empty list without a quality file)."""
    out = {}
    found = [(f, os.path.basename(f)[:-len("-yesno.json")]) for f in glob.glob(os.path.join(model_dir, "data", "*", "*", "*-yesno.json"))]
    for f in glob.glob(os.path.join(model_dir, "data", "*", "*", "*-quality*.json")):
        m = QUALITY_FILE.match(os.path.basename(f))
        if m:
            found.append((f, m.group(1)))
    for f, eng in sorted(found):
        quant_dir = os.path.dirname(f)
        gpu, quant = os.path.basename(os.path.dirname(quant_dir)), os.path.basename(quant_dir)
        if (quant, eng) in out.get(gpu, {}):
            continue
        base = os.path.join(quant_dir, eng)
        yes, summ, vram = (load(base + "-%s.json" % k) if os.path.exists(base + "-%s.json" % k) else None for k in ("yesno", "summary", "vram"))
        out.setdefault(gpu, {})[(quant, eng)] = (yes, summ if yes else None, vram if yes else None, quality_of(quant_dir, eng))
    return out


def first_quality(quals):
    """The first quality report of a chapter (its lowest dataset version, first run), or None."""
    return quals[0]["runs"][0] if quals else None


def head(yes, quals):
    """The report that names the chapter: the yes/no run, or the first quality run of a chapter without speed data."""
    return yes or first_quality(quals)


def engine_name(report):
    return report.get("engine") or "llama.cpp"


def gh_anchor(text):
    """The link target GitHub makes of a heading: lower case, only letters, digits, spaces, - and _, spaces become -."""
    return re.sub(r"[^a-z0-9 _-]", "", text.lower()).replace(" ", "-")


def heading(quant, report):
    return "%s, %s" % (quant, engine_name(report))


def attach_line(label, rep, tokens):
    """One "In short" bullet of an attached engine: throughput at the most clients, how it moves with the clients, p95 growth."""
    cs = clients_of(rep)
    run = runs_by_slots(rep)[None]
    lo, hi = run["clients_%d" % cs[0]], run["clients_%d" % cs[-1]]
    s = "- **%s:** %.2f requests/s with %d clients" % (label, hi["req_per_s"], cs[-1])
    if len(cs) > 1:
        s += " (%.2f with %d client%s)" % (lo["req_per_s"], cs[0], "" if cs[0] == 1 else "s")
    if tokens:
        s += ", %d answer tokens/s in all" % hi["answer_tok_per_s_total"]
    s += ".\n"
    if len(cs) > 1:
        s += "  The slowest 5%% (p95) go from %.1f s with %d client%s to %.1f s with %d clients.\n" % (lo["p95_s"], cs[0], "" if cs[0] == 1 else "s", hi["p95_s"], cs[-1])
    else:
        s += "  The slowest 5%% (p95) take %.1f s.\n" % hi["p95_s"]
    return s


def headline(yes, summ):
    if attached(yes):
        return attach_line("Yes/no checks", yes, False) + (attach_line("Long answers (summaries)", summ, True) if summ else "") + (
            "- The engine decides its own concurrency (settings: %s), so there is no slot comparison.\n" % settings_of(yes))
    lines = []
    top = max(clients_of(yes))
    ys = at(yes, top, "req_per_s")
    lines.append("- **Yes/no checks:** %s requests/s with %d clients on 1 to %d slots (%s)." % (
        ", ".join("%.2f" % v for v in ys), top, max(runs_by_slots(yes)),
        "the same within noise: more slots do not serve more checks" if max(ys) / min(ys) < 1.1 else "differs by more than 10%"))
    p = at(yes, top, "p95_s")
    lines.append("  The slowest 5%% (p95) go from %.1f s on 1 slot to %.1f s on %d slots." % (p[0], p[-1], max(runs_by_slots(yes))))
    if summ:
        g, from_c = gains(summ, 3)
        top_s = max(g)
        lines.append("- **Long answers (summaries):** from %d client%s up, %d slots serve %.0f to %.0f%% more requests/s than 1 slot%s." % (
            from_c, "" if from_c == 1 else "s", top_s, g[top_s][0], g[top_s][1], "; " + "; ".join("%d slots %.0f to %.0f%%" % (s, g[s][0], g[s][1]) for s in sorted(g) if s != top_s) if len(g) > 1 else ""))
    return "\n".join(lines) + "\n"


def pct(v):
    return "n/a" if v is None else "%.1f%%" % (100 * v)


def of(a, b):
    return "%d of %d" % (a, b)


def ratio(a, b):
    return round(a / b, 4) if b else None


def spread(values):
    """(mean, half the distance between the lowest and the highest) of the values of several runs; (the value, None) of one run; (None, None)
    when a run has no value."""
    if not values or any(v is None for v in values):
        return None, None
    if len(values) == 1:
        return values[0], None
    return sum(values) / len(values), (max(values) - min(values)) / 2


def pct_spread(values):
    mean, half = spread(values)
    return pct(mean) if half is None else "%s \u00b1%.1f" % (pct(mean), 100 * half)


def wilson(p, n):
    """The 95% interval of a share p measured on n items (Wilson score interval), as text."""
    if p is None or not n:
        return "n/a"
    z = 1.96
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return "%.1f%% to %.1f%%" % (100 * max(0.0, centre - half), 100 * min(1.0, centre + half))


SHORT = (("checklist", "recall_yes"), ("checklist", "precision_yes"), ("classify", "accuracy"), ("summarize", "fact_recall"), ("summarize", "invention_rate"), ("notfound", "not_found_recall"))


def quality_cells(group):
    """The six numbers of the short quality tables: recall and precision of yes, classify accuracy, facts kept, inventions, not found. With
    several runs: the mean, and after the plus-minus sign half the distance between the runs."""
    runs = group["runs"]
    return [pct_spread([r[job][field] for r in runs]) if all(r.get(job) for r in runs) else "-" for job, field in SHORT]


QUALITY_HEAD = "Recall of yes | Precision of yes | Right label | Facts kept | Invented | Said not found"


def dataset_label(group):
    n = len(group["runs"])
    return cell(group["dataset"]) + (" (mean of %d runs)" % n if n > 1 else "")


def quality_line(group):
    v = quality_cells(group)
    return ("- **Quality (dataset %s):** recall of `yes` %s, precision of `yes` %s, right label %s, planted facts kept %s, invented %s, "
            "said \"not found\" when it was not there %s.\n" % ((dataset_label(group),) + tuple(v)))


def buckets(table, order=None):
    keys = [k for k in (order or sorted(table)) if k in table]
    return ", ".join("%s %s (%s)" % (k, pct(table[k]["mistake_rate"]), of(table[k]["mistakes"], table[k]["questions"])) for k in keys)


# job, measure, the two counts behind the share (hits, out of), True when the row is a share with an interval
MEASURES = (
    ("checklist", "Checklist", "recall of `yes`: the real problems that were flagged (`unsure` counts as flagged)", lambda c: (c["caught"], c["expected_yes"]), True),
    ("checklist", "Checklist", "precision of `yes`: the flags that were right", lambda c: (c["yes_right"], c["said_yes"]), True),
    ("checklist", "Checklist", "`unsure` answers", lambda c: (c["answers"]["unsure"], c["questions"]), True),
    ("checklist", "Checklist", "another answer when asked twice (lower is better)", lambda c: (c["changed_when_asked_twice"], c["asked_twice"]) if c["asked_twice"] else None, True),
    ("classify", "Classify", "right label", lambda k: (k["right"], k["items"]), True),
    ("summarize", "Summarize", "planted facts kept", lambda m: (m["facts_kept"], m["facts"]), True),
    ("summarize", "Summarize", "names and numbers that are not in the source (lower is better)", lambda m: (m["invented"], m["named"]), True),
    ("summarize", "Summarize", "within the word limit", lambda m: (m["within_word_limit"], m["sources"]), False),
    ("notfound", "Not found", "said so when the text did not hold the answer", lambda n: (n["said_not_found"], n["absent"]), True),
    ("notfound", "Not found", "right value when the text held it", lambda n: (n["found_right"], n["present"]), True),
)


def run_order(q):
    return {"reversed": "the items in the reverse order", "shuffled": "the items shuffled with seed %s" % q.get("seed", "")}.get(q.get("order"), "the items in the order of the dataset")


def quality_section(group):
    """The quality scores of one model on one dataset version, from the reports of quality_bench.py: one row per measure, with the counts behind
    it and the 95% interval that the number of items allows; with several runs a column for each and their mean."""
    runs = group["runs"]
    q, many = runs[0], len(runs) > 1
    dates = sorted({cell(r.get("date", "")) for r in runs})
    s = "\n### Quality (dataset %s)\n\nHow good the answers are, not how fast: dataset %s of `dispatcher/tools/quality_bench.py`, " % (cell(q["dataset"]), cell(q["dataset"]))
    if many:
        s += "%d runs (%s), run on %s. " % (len(runs), "; ".join("run %d: %s" % (i + 1, run_order(r)) for i, r in enumerate(runs)), " and ".join(dates))
    else:
        s += "run on %s. " % dates[0]
    s += "What the measures mean, and why the tests are our own: [scoring.md](../scoring.md). Higher is better unless the row says otherwise.\n\n"
    for note in dict.fromkeys(r["note"] for r in runs if r.get("note")):
        s += "**Note:** %s\n\n" % cell(note)
    s += "| Job | Measure | " + (" | ".join("Run %d" % (i + 1) for i in range(len(runs))) + " | Mean" if many else "Score") + " | 95% interval |\n|---|---|" + "---|" * (len(runs) + 1 if many else 1) + "---|\n"
    for job, name, measure, counts, share in MEASURES:
        if not all(r.get(job) for r in runs):
            continue
        got = [counts(r[job]) for r in runs]
        if any(g is None for g in got):
            continue
        if not share:
            s += "| %s | %s | %s |%s - |\n" % (name, measure, " | ".join(of(a, b) for a, b in got), " - |" if many else "")
            continue
        values = [ratio(a, b) for a, b in got]
        mean, _ = spread(values)
        s += "| %s | %s | %s |%s %s |\n" % (name, measure, " | ".join("%s (%s)" % (pct(v), of(a, b)) for v, (a, b) in zip(values, got)),
                                           " %s |" % pct_spread(values) if many else "", wilson(mean, round(sum(b for _, b in got) / len(got))))
    s += ("\nThe 95% interval is how far a score could move on another set of items of the same size (a Wilson interval on the number of items; the questions "
          "about one text are not independent, so the true range is somewhat wider). Two models whose intervals overlap widely are not told apart by this dataset.\n")
    if many:
        s += ("The mean is the mean of the runs; the number after \u00b1 is half the distance between the lowest and the highest run, which is what the order "
              "of the items alone changes.\n")
    c, k = q.get("checklist"), q.get("classify")
    first = " (run 1)" if many else ""
    if c:
        s += "\nChecklist mistakes%s (a missed `yes`, or a `yes` that was wrong) by kind of text: %s; by length of the text: %s.\n" % (
            first, buckets(c["mistakes_by_kind"]), buckets(c["mistakes_by_text_length"], ("under 3,000 characters", "3,000 to 6,000 characters", "over 6,000 characters")))
        if c.get("no_with_evidence"):
            s += "%s `no` answers%s came with a text in the evidence field, where the prompt asks for an empty one (the client drops it).\n" % (of(c["no_with_evidence"], c["answers"]["no"]), first)
    if k:
        s += "\nRight labels by set%s: %s.\n" % (first, ", ".join("%s %s (%s)" % (cell(name), pct(v["accuracy"]), of(v["right"], v["items"])) for name, v in sorted(k["per_set"].items())))
    s += "\n"
    empty = False
    for i, r in enumerate(runs):
        run = r.get("run", {})
        failed = run.get("failed_requests") or {}
        empty = empty or bool(failed.get("empty"))
        s += "%s%s requests, one at a time, temperature 0, answer format `%s`%s. " % (
            "Run %d: " % (i + 1) if many else "", format(run.get("requests", 0), ","), cell(run.get("answer_format", "")), ((", context %d tokens" % r["context"]) if r.get("context") else "") + engine_args(r))
        s += ("Requests that failed: %s.\n" % ", ".join("%s %d" % (cell(kind), failed[kind]) for kind in sorted(failed))) if failed else "No request failed.\n"
    if empty:
        s += ("An empty answer is what a model that thinks first gives: its thoughts use up the answer tokens of the client. The worker would get the same, "
              "so the scores above count it; see the chapter of this model with thinking off, when there is one.\n")
    return s


def quality_files(slug, quant, quals):
    return "".join("- [`data/%s/%s/%s`](data/%s/%s/%s)\n" % (slug, quant, f, slug, quant, f) for g in quals for f in g["files"])


def vram_runs(rep):
    """The runs of a report by slot count when every one has the VRAM measured after the warm-up (the speed runs of llama.cpp have it, with or
    without a separate vram report; an attach run has no slot count; a CPU run has no VRAM), else an empty list."""
    runs = rep["runs"]
    return sorted(runs, key=lambda r: r["slots"]) if all(r.get("slots") and r.get("vram_mib_after_warmup") for r in runs) else []


def has_ram(runs):
    return bool(runs) and all(r.get("ram_mib_after_warmup") for r in runs)


MEMORY_NOTE = ("\nRAM is the system memory the engine itself uses: the resident memory (`VmRSS`) of the engine process and its child processes, read from `/proc` after the warm-up request "
               "(\"not file cache\" is the part that is not backed by a file, `RssAnon`). Child processes that share pages (the workers of vLLM and SGLang) can count a shared page twice. "
               "It is not the RAM of the machine, which is in the table at the top of a CPU chapter. File pages come and go, so a GPU run's RAM can move by a few hundred MiB between "
               "two runs: read it as a size, not as the cost of one slot.\n")


def memory_section(src, att, cpu, load=None):
    """The memory chapter of a result: the GPU memory (VRAM) and the system memory (RAM) of the engine, by slot count for llama.cpp and in one
    row for an attached engine. ``src`` is the memory report when there is one, else the yes/no report (the speed runs measure it too).
    ``load`` is the yes/no report: an attached engine's VRAM is the highest value seen under its load, so it comes from there when it has one.
    Empty when nothing was measured and the engine runs on a GPU, "Not measured" for an attached engine without any number."""
    runs = src["runs"]
    if att:
        r = runs[0]
        rl = (load or src)["runs"][0]
        vram_v = rl.get("vram_mib_peak") or rl.get("vram_mib_after_warmup") or r.get("vram_mib_peak") or r.get("vram_mib_after_warmup")
        ram_v, anon_v = r.get("ram_mib_peak") or r.get("ram_mib_after_warmup"), r.get("ram_anon_mib_peak") or r.get("ram_anon_mib_after_warmup")
        if not (vram_v or ram_v) and cpu:
            return ""
        title = "GPU memory (VRAM) and system memory (RAM)" if ram_v else "GPU memory (VRAM)"
        out = "\n### %s\n\n" % title
        if not (vram_v or ram_v):
            return out + "Not measured: the run had no `--engine-pid` (or `nvidia-smi` did not list the engine's process).\n"
        head, row = ["Engine"], [engine_name(src)]
        for name, v in (("VRAM", vram_v), ("RAM", ram_v), ("RAM, not file cache", anon_v)):
            if v:
                head.append(name)
                row.append("%s MiB" % format(v, ","))
        how = "Measured with `nvidia-smi` for the engine's process (and its child processes), highest value seen during the test" + ("; RAM from `/proc`" + (" in a separate run with one request" if load is not None and src is not load else "") if ram_v else "")
        out += "%s:\n\n| %s |\n|%s\n| %s |\n" % (how, " | ".join(head), "---|" * len(head), " | ".join(row))
        return out + (MEMORY_NOTE if ram_v else "")
    vrams, rams = vram_runs(src), (sorted(runs, key=lambda r: r["slots"]) if has_ram(runs) and all(r.get("slots") for r in runs) else [])
    if not (vrams or rams):
        return ""
    both = bool(vrams and rams)
    title = "GPU memory (VRAM) and system memory (RAM)" if both else ("System memory (RAM)" if rams else "GPU memory (VRAM)")
    ctx = runs[0]["context_per_slot"]
    if rams:
        how = "Measured on the test server after the warm-up request (context %d tokens per slot)%s; RAM from `/proc`" % (ctx, "; VRAM with `nvidia-smi`" if vrams else "")
    else:
        how = "Measured with `nvidia-smi` on the test server after the warm-up request (context %d tokens per slot)" % ctx
    out = "\n### %s\n\n%s:\n\n" % (title, how)
    cols = ["Slots"] + (["VRAM of the engine", "Per extra slot"] if vrams else []) + (["RAM of the engine", "Per extra slot", "RAM, not file cache"] if rams else [])
    out += "| %s |\n|%s\n" % (" | ".join(cols), "---|" * len(cols))
    prev_v = prev_r = None
    for r in sorted(runs, key=lambda x: x["slots"]):
        cells = [str(r["slots"])]
        if vrams:
            v = r["vram_mib_after_warmup"]
            cells += ["%s MiB" % format(v, ","), "" if prev_v is None else "+%s MiB" % format(v - prev_v, ",")]
            prev_v = v
        if rams:
            m = r["ram_mib_after_warmup"]
            cells += ["%s MiB" % format(m, ","), "" if prev_r is None else "%+d MiB" % (m - prev_r), "%s MiB" % format(r.get("ram_anon_mib_after_warmup") or 0, ",")]
            prev_r = m
        out += "| %s |\n" % " | ".join(cells)
    return out + (MEMORY_NOTE if rams else "")


def chapter(slug, key, yes, summ, vram, quals=()):
    quant, eng = key
    qual = first_quality(quals)
    first = head(yes, quals)
    hw = first["hardware"]
    att = attached(yes) if yes else bool(qual.get("attached"))
    cpu = bool(hw.get("cpu_only"))
    device = "CPU | %s, %s" % (hw["gpu"], hw.get("gpu_memory", "")) if cpu else "GPU | %s, %s, driver %s" % (hw["gpu"], hw.get("gpu_memory", ""), hw.get("driver", ""))
    s = "## %s\n\n| | |\n|---|---|\n| Date | %s |\n| %s |\n| Inference engine | %s (%s) |\n| Model | %s, quantization %s |\n" % (
        heading(quant, first), first.get("date", ""), device, engine_name(first), hw["engine_version"], first["model"], quant)
    if yes is None:
        if att:
            s += "| Test server | an engine the contributor started and attached by URL (the script did not start it) |\n| Engine settings | %s |\n" % settings_of_quality(qual)
        else:
            s += "| Test server | a second `llama-server` on a spare port, one slot, context %d tokens%s |\n" % (qual.get("context", 4096), engine_args(qual))
        s += "| Speed | not measured with this engine build: this chapter has the quality scores only |\n"
        s += "\n### In short\n\n" + "".join(quality_line(g) for g in quals) + "".join(quality_section(g) for g in quals)
        s += "\n### Raw data\n\n" + quality_files(slug, quant, quals)
        return s
    ctx = yes["runs"][0].get("context_per_slot", 8192)
    if att:
        s += "| Test server | an engine the contributor started and attached by URL (the script did not start it); no slot count: the engine decides its own concurrency |\n"
        s += "| Engine settings | %s |\n| Prompt cache | %s |\n" % (settings_of(yes), cell(yes.get("prompt_cache", DEFAULT)))
    else:
        where = "no layers on the GPU (`-ngl 0`, CPU only)" if cpu else "all layers on the GPU"
        s += "| Test server | a second `llama-server` on a spare port, context %d tokens per slot, %s |\n" % (ctx, where)
    s += "| Yes/no run | %s |\n" % yes.get("note", "")
    if summ:
        s += "| Summary run | %s |\n" % summ.get("note", "")
    s += "\n### In short\n\n" + headline(yes, summ) + "".join(quality_line(g) for g in quals)
    note = ("\nEngine settings as run: %s. Prefix caching and batching are the engine's own.\n" % settings_of(yes)) if att else ""
    s += "\n### Yes/no checks\n\nRequests per second (higher is better):\n\n" + table(yes, "req_per_s", "rps")
    s += "\np95 latency, the slowest 5% of requests (lower is better):\n\n" + table(yes, "p95_s", "p95") + note
    if summ:
        s += "\n### Long answers (summaries)\n\nRequests per second (higher is better):\n\n" + table(summ, "req_per_s", "rps")
        s += "\nAnswer tokens per second, all clients together:\n\n" + table(summ, "answer_tok_per_s_total", "tps")
        s += "\np95 latency, the slowest 5% of requests (lower is better):\n\n" + table(summ, "p95_s", "p95") + note
    s += memory_section(vram or yes, att, cpu, yes)
    s += "".join(quality_section(g) for g in quals)
    s += "\n### Raw data\n\n"
    for kind, rep in (("yesno", yes), ("summary", summ), ("vram", vram)):
        if rep:
            s += "- [`data/%s/%s/%s-%s.json`](data/%s/%s/%s-%s.json)\n" % (slug, quant, eng, kind, slug, quant, eng, kind)
    return s + quality_files(slug, quant, quals)


def engine_args(q):
    return (", started with `%s`" % cell(q["engine_args"])) if q.get("engine_args") else ""


def settings_of_quality(q):
    return cell(q.get("settings") or "not given")


def gpu_page(slug, quants):
    first = head(*[next(iter(quants.values()))[i] for i in (0, 3)])
    hw, model = first["hardware"], first["model"]
    names = {k: heading(k[0], head(quants[k][0], quants[k][3])) for k in quants}
    s = "# %s on %s\n\n<!-- generated by dispatcher/tools/bench_page.py from data/%s/: do not edit by hand -->\n\n" % (model, hw["gpu"], slug)
    s += "Quantizations and inference engines tested on this GPU: %s. What the tests are and how to read the tables: [tests.md](../tests.md).\n\n" % ", ".join(
        "[%s](#%s)" % (names[k], gh_anchor(names[k])) for k in sorted(quants))
    s += "\n".join(chapter(slug, k, *quants[k]) for k in sorted(quants))
    s += "\nOne run per setting: differences of a few percent are noise. [Send your result](../README.md#send-your-result) to add a GPU or a quantization.\n"
    return s


def model_page(model_dir, pages):
    first = head(*[next(iter(next(iter(pages.values())).values()))[i] for i in (0, 3)])
    s = "# %s\n\n<!-- generated by dispatcher/tools/bench_page.py: do not edit by hand -->\n\n" % first["model"]
    s += "Slot benchmarks of this model, one page per GPU with a chapter for each quantization and inference engine. The tests are described in [../tests.md](../tests.md).\n\n"
    slots = slot_columns({sl for qs in pages.values() for y, _, _, _ in qs.values() if y for sl in runs_by_slots(y)})
    if slots:
        s += "| GPU | Memory | Quantization | Engine | Test (requests/s, most clients) | " + " | ".join(slot_label(x) for x in slots) + " | Page |\n|---|---|---|---|---|" + "---|" * len(slots) + "---|\n"
    for gslug, qs in pages.items():
        for (quant, eng), (yes, summ, _, _) in sorted(qs.items()):
            for label, rep in (("yes/no checks", yes), ("summaries", summ)):
                if rep:
                    top = max(clients_of(rep))
                    runs = runs_by_slots(rep)
                    s += "| %s | %s | %s | %s | %s, %d clients | " % (yes["hardware"]["gpu"], yes["hardware"]["gpu_memory"], quant, engine_name(yes), label, top) + " | ".join(
                        "%.2f" % runs[x]["clients_%d" % top]["req_per_s"] if x in runs else "-" for x in slots) + " | [%s](%s.md#%s) |\n" % (gslug, gslug, gh_anchor(heading(quant, yes)))
    scored = [(gslug, quant, head(yes, quals), g) for gslug, qs in pages.items() for (quant, eng), (yes, _, _, quals) in sorted(qs.items()) for g in quals]   # head: the report that names the chapter
    if scored:
        s += "%sQuality of the answers (how the scores are made: [../scoring.md](../scoring.md)). A row is one dataset version: the scores of two versions are not comparable.\n\n" % ("\n" if slots else "")
        s += "| GPU | Quantization | Engine | Dataset | " + QUALITY_HEAD + " | Page |\n|---|---|---|---|" + "---|" * 6 + "---|\n"
        for gslug, quant, first, g in scored:
            q = g["runs"][0]
            s += "| %s | %s | %s | %s | " % (q["hardware"]["gpu"], quant, engine_name(q), dataset_label(g)) + " | ".join(quality_cells(g)) + " | [%s](%s.md#%s) |\n" % (
                gslug, gslug, gh_anchor(heading(quant, first)))
        if any(len(g["runs"]) > 1 for _, _, _, g in scored):
            s += "\nA row with several runs shows their mean and, after \u00b1, half the distance between the lowest and the highest run.\n"
    return s


def rows(model_slug, pages, prefix):
    out = []
    for gslug, qs in pages.items():
        for (quant, eng), (yes, summ, _, _) in sorted(qs.items()):
            for label, rep in (("yes/no checks", yes), ("summaries", summ)):
                if rep:
                    top = max(clients_of(rep))
                    runs = runs_by_slots(rep)
                    out.append((yes["model"], quant, engine_name(yes), yes["hardware"]["gpu"], yes["hardware"]["gpu_memory"], label, top,
                                {s: runs[s]["clients_%d" % top]["req_per_s"] for s in runs}, "%s%s/%s.md#%s" % (prefix, model_slug, gslug, gh_anchor(heading(quant, yes))),
                                bool(yes["hardware"].get("cpu_only"))))
    return out


def quality_rows(model_slug, pages):
    """One row per scored chapter and dataset version: (model, quant, engine, gpu, dataset as shown, the six cells, link, dataset version, CPU only)."""
    out = []
    for gslug, qs in pages.items():
        for (quant, eng), (yes, _, _, quals) in sorted(qs.items()):
            for g in quals:
                q = g["runs"][0]
                out.append((q["model"], quant, engine_name(q), q["hardware"]["gpu"], dataset_label(g), quality_cells(g),
                            "%s/%s.md#%s" % (model_slug, gslug, gh_anchor(heading(quant, head(yes, quals)))), g["dataset"], bool(q["hardware"].get("cpu_only"))))
    return out


def by_device(all_rows, cpu_index):
    """[(caption, rows)]: the rows on a GPU, then the rows on a CPU (a result with ``cpu_only``), so that a CPU number is never read next to a GPU number.
    One kind of device is one group with no caption."""
    groups = [(name, [r for r in all_rows if r[cpu_index] == is_cpu]) for name, is_cpu in (("GPU", False), ("CPU", True))]
    groups = [(name, got) for name, got in groups if got]
    return groups if len(groups) > 1 else [("", got) for _, got in groups]


def quality_table(all_rows):
    """The quality tables of the index: one table for each dataset version, the newest first, so that scores of two versions are never read as one
    ranking, and for each version one for the GPUs and one for the CPUs when both were measured."""
    versions = sorted({r[7] for r in all_rows}, key=natural, reverse=True)
    split = len(by_device(all_rows, 8)) > 1
    s = ""
    for version in versions:
        for name, got in by_device([r for r in all_rows if r[7] == version], 8):
            caption = ", ".join((["Dataset %s" % cell(version)] if len(versions) > 1 else []) + ([name] if split else []))
            if caption:
                s += "%s%s:\n\n" % ("\n" if s else "", caption)
            kind = "CPU" if name == "CPU" or (not name and got[0][8]) else "GPU"
            s += "| Model | Quantization | Engine | %s | Dataset | " % kind + QUALITY_HEAD + " | Page |\n|---|---|---|---|---|" + "---|" * 6 + "---|\n"
            for model, quant, eng, gpu, dataset, cells, link, _, _ in got:
                s += "| %s | %s | %s | %s | %s | " % (model, quant, eng, gpu, dataset) + " | ".join(cells) + " | [page](%s) |\n" % link
    return s


def index_table(all_rows, with_link):
    """The speed tables of the index: the rows on a GPU, then the rows on a CPU, each with the slot counts that were measured on that kind of device."""
    out = ""
    for name, got in by_device(all_rows, 9):
        slots = slot_columns({s for r in got for s in r[7]})
        kind = "CPU (RAM)" if got[0][9] else "GPU (memory)"
        head = "| Model | Quantization | Engine | %s | Test, most clients, requests/s | " % kind + " | ".join(slot_label(s) for s in slots) + (" | Page |" if with_link else " |") + "\n"
        head += "|---|---|---|---|---|" + "---|" * len(slots) + ("---|" if with_link else "") + "\n"
        body = ""
        for model, quant, eng, gpu, mem, label, top, vals, link, _ in got:
            body += "| %s | %s | %s | %s (%s) | %s, %d clients | " % (model, quant, eng, gpu, mem, label, top) + " | ".join("%.2f" % vals[s] if s in vals else "-" for s in slots)
            body += (" | [page](%s) |\n" % link) if with_link else " |\n"
        out += "%s%s%s%s" % ("\n" if out else "", "%s:\n\n" % name if name else "", head, body)
    return out


def engine_note(models_by_engine):
    """What the short tables say about the engine instead of a column.

    One engine is named as it is. Builds of one base ("llama.cpp (PrismML build N)") are named once, the builds follow, and the group with
    the most models is "the other models": ``llama.cpp (PrismML builds: 12303 for Bonsai-8B, 12335 for the other models)``.
    """
    engines = sorted(models_by_engine, key=lambda e: (-len(models_by_engine[e]), e))
    if len(engines) == 1:
        return engines[0]
    parts = [re.fullmatch(r"(.*) \(PrismML build (\d+)\)", e) for e in engines]
    if all(parts) and len({m.group(1) for m in parts}) == 1:
        named = ["%s for %s" % (m.group(2), " and ".join(models_by_engine[e])) for e, m in zip(engines[1:], parts[1:])]
        named.append("%s for the other models" % parts[0].group(2))
        return "%s (PrismML builds: %s)" % (parts[0].group(1), ", ".join(named))
    named = ["%s for %s" % (e, " and ".join(models_by_engine[e])) for e in engines[1:]]
    return "; ".join(named + ["%s for the other models" % engines[0]])


def short_tables(rows):
    """The block of the repository README: a note for what every row shares (the GPU, the engine builds, the clients), then one table of
    requests per second for the yes/no checks and one for the summaries, with the ``SHORT_SLOTS`` columns that were measured.

    A fact that differs between rows is a column of the tables instead of a part of the note (a second GPU, a model run on two engines, rows
    with other client counts), so nothing is lost when the featured models come from several machines.
    """
    if not rows:
        return "No featured model has a measured result yet.\n"
    gpus = sorted({"%s (%s)" % (r[3], r[4]) for r in rows})
    by_model = {}
    for r in rows:
        by_model.setdefault(r[0], set()).add(r[2])
    engine_column = any(len(e) > 1 for e in by_model.values())
    models_by_engine = {}
    for r in rows:
        models_by_engine.setdefault(r[2], [])
        if r[0] not in models_by_engine[r[2]]:
            models_by_engine[r[2]].append(r[0])
    tops = {r[6] for r in rows}
    note = "Measured on %s with %s%s. Requests per second, higher is better; a dash is a slot count that was not run." % (
        " and ".join(gpus) if len(gpus) > 1 else gpus[0],
        engine_note(models_by_engine) if not engine_column else "the engines named in the tables",
        ", %d clients at once" % next(iter(tops)) if len(tops) == 1 else "")
    slots = [x for x in slot_columns({k for r in rows for k in r[7]}) if x is None or x in SHORT_SLOTS]
    out = note + "\n"
    for label, title in (("yes/no checks", "Yes/no checks"), ("summaries", "Summaries")):
        chosen = [r for r in rows if r[5] == label]
        if not chosen:
            continue
        head = ["Model", "Quantization"] + (["GPU"] if len(gpus) > 1 else []) + (["Engine"] if engine_column else []) + (["Clients"] if len(tops) > 1 else [])
        head += [slot_label(x) for x in slots]
        out += "\n**%s**\n\n| %s |\n|%s\n" % (title, " | ".join(head), "---|" * len(head))
        for model, quant, eng, gpu, mem, _, top, vals, _ in chosen:
            cells = [model, quant] + (["%s (%s)" % (gpu, mem)] if len(gpus) > 1 else []) + ([eng] if engine_column else []) + ([str(top)] if len(tops) > 1 else [])
            cells += ["%.2f" % vals[x] if x in vals else "-" for x in slots]
            out += "| %s |\n" % " | ".join(cells)
    return out


def replace_text(text, block, start, end):
    a, b = text.index(start) + len(start), text.index(end)
    return text[:a] + "\n" + block + text[b:]


def replace_block(path, block, quality=None):
    """The file with its table block rewritten; and its quality block too, when the file has the quality markers and there are scores."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    if START not in text or END not in text:
        raise SystemExit("%s has no %s ... %s block" % (path, START, END))
    text = replace_text(text, block, START, END)
    if quality is not None and QSTART in text and QEND in text:
        text = replace_text(text, quality, QSTART, QEND)
    return text


def read_featured(root):
    """The model folders listed in <root>/featured.txt, or None when there is no such file (then every model is listed)."""
    path = os.path.join(root, "featured.txt")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return {l.strip() for l in f if l.strip() and not l.lstrip().startswith("#")}


def build(root, readme):
    """{path: new content} of every generated file."""
    files, all_rows, featured_rows, scores = {}, [], [], []
    featured = read_featured(root)
    for model_dir in sorted(d for d in glob.glob(os.path.join(root, "*")) if os.path.isdir(d)):
        pages = pages_of(model_dir)
        if not pages:
            continue
        slug = os.path.basename(model_dir)
        files[os.path.join(model_dir, "README.md")] = model_page(model_dir, pages)
        for gslug, quants in pages.items():
            files[os.path.join(model_dir, gslug + ".md")] = gpu_page(gslug, quants)
        got = rows(slug, pages, "")
        scores += quality_rows(slug, pages)
        all_rows += got
        if featured is None or slug in featured:
            featured_rows += got
    files[os.path.join(root, "README.md")] = replace_block(os.path.join(root, "README.md"), index_table(all_rows, True), quality_table(scores) if scores else None)
    if readme:
        small = [(m, q, e, g, mem, lab, top, v, "docs/benchmarks/" + l) for m, q, e, g, mem, lab, top, v, l, _ in featured_rows]
        files[readme] = replace_block(readme, short_tables(small))
    return files


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("root", help="docs/benchmarks")
    ap.add_argument("--readme", default="", help="repository README.md whose block between the markers is rewritten too")
    ap.add_argument("--check", action="store_true", help="write nothing; exit 1 when a generated file differs")
    a = ap.parse_args()
    files = build(a.root, a.readme)
    stale = []
    for path, content in sorted(files.items()):
        old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
        if old != content:
            stale.append(path)
            if not a.check:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
    if a.check and stale:
        sys.stderr.write("out of date (run bench_page.py without --check): %s\n" % ", ".join(stale))
        return 1
    print("%d of %d generated file(s) are out of date" % (len(stale), len(files)) if a.check else "wrote %d changed file(s) of %d" % (len(stale), len(files)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
