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

A quality file may carry a "note" (added by hand, like the note of a speed run): it is printed above the scores. A chapter needs the yes/no file or the quality file. With only the quality file it is a chapter with the quality scores alone (a model scored on an
engine build that has no speed run). The index README gets a second table, of the quality scores, between its quality markers when it has them.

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


def pages_of(model_dir):
    """{gpu_slug: {(quant, engine_slug): (yesno or None, summary or None, vram or None, quality or None)}} of one model folder. A chapter has the
    yes/no file, the quality file or both."""
    out = {}
    found = [(f, "yesno") for f in glob.glob(os.path.join(model_dir, "data", "*", "*", "*-yesno.json"))]
    found += [(f, "quality") for f in glob.glob(os.path.join(model_dir, "data", "*", "*", "*-quality.json"))]
    for f, kind in sorted(found):
        quant_dir = os.path.dirname(f)
        gpu, quant = os.path.basename(os.path.dirname(quant_dir)), os.path.basename(quant_dir)
        eng = os.path.basename(f)[:-len("-%s.json" % kind)]
        if (quant, eng) in out.get(gpu, {}):
            continue
        base = os.path.join(quant_dir, eng)
        yes, summ, vram, qual = (load(base + "-%s.json" % k) if os.path.exists(base + "-%s.json" % k) else None for k in ("yesno", "summary", "vram", "quality"))
        out.setdefault(gpu, {})[(quant, eng)] = (yes, summ if yes else None, vram if yes else None, qual)
    return out


def head(yes, qual):
    """The report that names the chapter: the yes/no run, or the quality run of a chapter without speed data."""
    return yes or qual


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


def quality_cells(q):
    """The six numbers of the short quality tables: recall and precision of yes, classify accuracy, facts kept, inventions, not found."""
    c, k, s, n = (q.get(m) for m in ("checklist", "classify", "summarize", "notfound"))
    return [pct(c["recall_yes"]) if c else "-", pct(c["precision_yes"]) if c else "-", pct(k["accuracy"]) if k else "-", pct(s["fact_recall"]) if s else "-",
            pct(s["invention_rate"]) if s else "-", pct(n["not_found_recall"]) if n else "-"]


QUALITY_HEAD = "Recall of yes | Precision of yes | Right label | Facts kept | Invented | Said not found"


def quality_line(q):
    v = quality_cells(q)
    return ("- **Quality (dataset %s):** recall of `yes` %s, precision of `yes` %s, right label %s, planted facts kept %s, invented %s, "
            "said \"not found\" when it was not there %s.\n" % ((cell(q["dataset"]),) + tuple(v)))


def buckets(table, order=None):
    keys = [k for k in (order or sorted(table)) if k in table]
    return ", ".join("%s %s (%s)" % (k, pct(table[k]["mistake_rate"]), of(table[k]["mistakes"], table[k]["questions"])) for k in keys)


def quality_section(q):
    """The quality scores of one model, from a report of quality_bench.py: one row per measure, with the counts behind it."""
    c, k, sm, n = (q.get(m) for m in ("checklist", "classify", "summarize", "notfound"))
    s = "\n### Quality\n\nHow good the answers are, not how fast: dataset %s of `dispatcher/tools/quality_bench.py`, run on %s. " % (cell(q["dataset"]), cell(q.get("date", "")))
    s += "What the measures mean, and why the tests are our own: [scoring.md](../scoring.md). Higher is better unless the row says otherwise.\n\n"
    if q.get("note"):
        s += "**Note:** %s\n\n" % cell(q["note"])
    s += "| Job | Measure | Score |\n|---|---|---|\n"
    if c:
        s += "| Checklist | recall of `yes`: the real problems that were flagged (`unsure` counts as flagged) | %s (%s) |\n" % (pct(c["recall_yes"]), of(c["caught"], c["expected_yes"]))
        s += "| Checklist | precision of `yes`: the flags that were right | %s (%s) |\n" % (pct(c["precision_yes"]), of(c["yes_right"], c["said_yes"]))
        s += "| Checklist | `unsure` answers | %s (%s) |\n" % (pct(c["unsure_rate"]), of(c["answers"]["unsure"], c["questions"]))
        if c["asked_twice"]:
            s += "| Checklist | another answer when asked twice (lower is better) | %s (%s) |\n" % (pct(c["changed_rate"]), of(c["changed_when_asked_twice"], c["asked_twice"]))
    if k:
        s += "| Classify | right label | %s (%s) |\n" % (pct(k["accuracy"]), of(k["right"], k["items"]))
    if sm:
        s += "| Summarize | planted facts kept | %s (%s) |\n" % (pct(sm["fact_recall"]), of(sm["facts_kept"], sm["facts"]))
        s += "| Summarize | names and numbers that are not in the source (lower is better) | %s (%s) |\n" % (pct(sm["invention_rate"]), of(sm["invented"], sm["named"]))
        s += "| Summarize | within the word limit | %s |\n" % of(sm["within_word_limit"], sm["sources"])
    if n:
        s += "| Not found | said so when the text did not hold the answer | %s (%s) |\n" % (pct(n["not_found_recall"]), of(n["said_not_found"], n["absent"]))
        s += "| Not found | right value when the text held it | %s (%s) |\n" % (pct(n["found_rate"]), of(n["found_right"], n["present"]))
    if c:
        s += "\nChecklist mistakes (a missed `yes`, or a `yes` that was wrong) by kind of text: %s; by length of the text: %s.\n" % (
            buckets(c["mistakes_by_kind"]), buckets(c["mistakes_by_text_length"], ("under 3,000 characters", "3,000 to 6,000 characters", "over 6,000 characters")))
        if c.get("no_with_evidence"):
            s += "%s `no` answers came with a text in the evidence field, where the prompt asks for an empty one (the client drops it).\n" % of(c["no_with_evidence"], c["answers"]["no"])
    if k:
        s += "\nRight labels by set: %s.\n" % ", ".join("%s %s (%s)" % (cell(name), pct(v["accuracy"]), of(v["right"], v["items"])) for name, v in sorted(k["per_set"].items()))
    run = q.get("run", {})
    failed = run.get("failed_requests") or {}
    s += "\n%s requests, one at a time, temperature 0, answer format `%s`%s. " % (
        format(run.get("requests", 0), ","), cell(run.get("answer_format", "")), ((", context %d tokens" % q["context"]) if q.get("context") else "") + engine_args(q))
    s += ("Requests that failed: %s.\n" % ", ".join("%s %d" % (cell(kind), failed[kind]) for kind in sorted(failed))) if failed else "No request failed.\n"
    if failed.get("empty"):
        s += ("An empty answer is what a model that thinks first gives: its thoughts use up the answer tokens of the client. The worker would get the same, "
              "so the scores above count it; see the chapter of this model with thinking off, when there is one.\n")
    return s


def chapter(slug, key, yes, summ, vram, qual=None):
    quant, eng = key
    first = head(yes, qual)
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
        s += "\n### In short\n\n" + quality_line(qual) + quality_section(qual)
        s += "\n### Raw data\n\n- [`data/%s/%s/%s-quality.json`](data/%s/%s/%s-quality.json)\n" % (slug, quant, eng, slug, quant, eng)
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
    s += "\n### In short\n\n" + headline(yes, summ) + (quality_line(qual) if qual else "")
    note = ("\nEngine settings as run: %s. Prefix caching and batching are the engine's own.\n" % settings_of(yes)) if att else ""
    s += "\n### Yes/no checks\n\nRequests per second (higher is better):\n\n" + table(yes, "req_per_s", "rps")
    s += "\np95 latency, the slowest 5% of requests (lower is better):\n\n" + table(yes, "p95_s", "p95") + note
    if summ:
        s += "\n### Long answers (summaries)\n\nRequests per second (higher is better):\n\n" + table(summ, "req_per_s", "rps")
        s += "\nAnswer tokens per second, all clients together:\n\n" + table(summ, "answer_tok_per_s_total", "tps")
        s += "\np95 latency, the slowest 5% of requests (lower is better):\n\n" + table(summ, "p95_s", "p95") + note
    if att:
        src = (vram or yes)["runs"][0]
        v = src.get("vram_mib_peak") or src.get("vram_mib_after_warmup")
        s += "\n### GPU memory (VRAM)\n\n"
        if v:
            s += "Measured with `nvidia-smi` for the engine's process (and its child processes), highest value seen during the test:\n\n| Engine | VRAM |\n|---|---|\n| %s | %s MiB |\n" % (engine_name(yes), format(v, ","))
        else:
            s += "Not measured: the run had no `--vram-pid` (or `nvidia-smi` did not list the engine's process).\n"
    elif vram:
        runs = sorted(vram["runs"], key=lambda r: r["slots"])
        s += "\n### GPU memory (VRAM)\n\nMeasured with `nvidia-smi` on the test server after the warm-up request (context %d tokens per slot):\n\n" % runs[0]["context_per_slot"]
        s += "| Slots | VRAM of the engine | Per extra slot |\n|---|---|---|\n"
        prev = None
        for r in runs:
            v = r["vram_mib_after_warmup"]
            s += "| %d | %s MiB | %s |\n" % (r["slots"], format(v, ","), "" if prev is None else "+%s MiB" % format(v - prev, ","))
            prev = v
    if qual:
        s += quality_section(qual)
    s += "\n### Raw data\n\n"
    for kind, rep in (("yesno", yes), ("summary", summ), ("vram", vram), ("quality", qual)):
        if rep:
            s += "- [`data/%s/%s/%s-%s.json`](data/%s/%s/%s-%s.json)\n" % (slug, quant, eng, kind, slug, quant, eng, kind)
    return s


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
    scored = [(gslug, quant, q) for gslug, qs in pages.items() for (quant, eng), (_, _, _, q) in sorted(qs.items()) if q]
    if scored:
        s += "%sQuality of the answers (how the scores are made: [../scoring.md](../scoring.md)):\n\n" % ("\n" if slots else "")
        s += "| GPU | Quantization | Engine | Dataset | " + QUALITY_HEAD + " | Page |\n|---|---|---|---|" + "---|" * 6 + "---|\n"
        for gslug, quant, q in scored:
            s += "| %s | %s | %s | %s | " % (q["hardware"]["gpu"], quant, engine_name(q), cell(q["dataset"])) + " | ".join(quality_cells(q)) + " | [%s](%s.md#%s) |\n" % (
                gslug, gslug, gh_anchor(heading(quant, q)))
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
                                {s: runs[s]["clients_%d" % top]["req_per_s"] for s in runs}, "%s%s/%s.md#%s" % (prefix, model_slug, gslug, gh_anchor(heading(quant, yes)))))
    return out


def quality_rows(model_slug, pages):
    """One row per scored chapter: (model, quant, engine, gpu, dataset, the six cells, link)."""
    out = []
    for gslug, qs in pages.items():
        for (quant, eng), (_, _, _, q) in sorted(qs.items()):
            if q:
                out.append((q["model"], quant, engine_name(q), q["hardware"]["gpu"], cell(q["dataset"]), quality_cells(q), "%s/%s.md#%s" % (model_slug, gslug, gh_anchor(heading(quant, q)))))
    return out


def quality_table(all_rows):
    s = "| Model | Quantization | Engine | GPU or CPU | Dataset | " + QUALITY_HEAD + " | Page |\n|---|---|---|---|---|" + "---|" * 6 + "---|\n"
    for model, quant, eng, gpu, dataset, cells, link in all_rows:
        s += "| %s | %s | %s | %s | %s | " % (model, quant, eng, gpu, dataset) + " | ".join(cells) + " | [page](%s) |\n" % link
    return s


def index_table(all_rows, with_link):
    slots = slot_columns({s for r in all_rows for s in r[7]})
    head = "| Model | Quantization | Engine | GPU (memory) | Test, most clients, requests/s | " + " | ".join(slot_label(s) for s in slots) + (" | Page |" if with_link else " |") + "\n"
    head += "|---|---|---|---|---|" + "---|" * len(slots) + ("---|" if with_link else "") + "\n"
    body = ""
    for model, quant, eng, gpu, mem, label, top, vals, link in all_rows:
        body += "| %s | %s | %s | %s (%s) | %s, %d clients | " % (model, quant, eng, gpu, mem, label, top) + " | ".join("%.2f" % vals[s] if s in vals else "-" for s in slots)
        body += (" | [page](%s) |\n" % link) if with_link else " |\n"
    return head + body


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
        small = [(m, q, e, g, mem, lab, top, v, "docs/benchmarks/" + l) for m, q, e, g, mem, lab, top, v, l in featured_rows]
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
