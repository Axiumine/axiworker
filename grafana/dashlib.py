"""Shared by the two dashboard generators: command line options, datasource references, and the --library wrapper.

Default mode writes a dashboard for provisioning: datasource references carry a fixed uid that you give with --prom-uid or
--pg-uid (defaults `axiworker-prometheus` and `axiworker-pg`), so the datasource file in grafana/provisioning and the
dashboard agree. --library mode writes the file that grafana.com and the Grafana import page expect: the datasource is an
input (`__inputs`, referenced as `${DS_...}`), `__requires` lists what the file needs, and nothing points at a site (no
dashboard links to a fixed uid).
"""
import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
GRAFANA_MIN = "12.0.0"  # schemaVersion 41
UID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
PANEL_NAMES = {"stat": "Stat", "timeseries": "Time series", "heatmap": "Heatmap", "bargauge": "Bar gauge",
               "text": "Text", "table": "Table", "barchart": "Bar chart"}


class Opts:
    """What the command line said. `ds` is the datasource reference to put in every panel and variable."""

    def __init__(self, library, uid, out, ds, ds_input, gpu=True, engine="llamacpp"):
        self.library, self.uid, self.out, self.ds, self.ds_input, self.gpu = library, uid, out, ds, ds_input, gpu
        self.engine = engine


def uid_arg(value):
    if not UID_RE.match(value):
        raise argparse.ArgumentTypeError("a Grafana uid is 1 to 40 letters, digits, '-' or '_'")
    return value


def options(doc, file_name, uid_flag, uid_default, ds_type, ds_input, with_gpu=False, argv=None, engine_file=None):
    """Parse the command line. `file_name` is the dashboard file (without .json); `ds_input` the library input name.
    `engine_file`: the generator has a second form for engines other than llama.cpp (--engine normalized) and writes it to this file."""
    ap = argparse.ArgumentParser(description=(doc or "").strip().splitlines()[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="Default output: dashboards/%s.json; with --library: dashboards/library/%s.json." % (file_name, file_name))
    ap.add_argument(uid_flag, dest="uid", type=uid_arg, default=uid_default, metavar="UID",
                    help="uid of the datasource in your Grafana (default %(default)s); ignored with --library")
    ap.add_argument("--library", action="store_true",
                    help="write the grafana.com / import-page form: __inputs, __requires, ${%s} references, no links to fixed uids" % ds_input)
    ap.add_argument("--out", metavar="FILE", help="write here instead of the default path")
    if with_gpu:
        ap.add_argument("--no-gpu", action="store_true",
                        help="leave out the panels that need the NVIDIA DCGM exporter (GPU memory, utilisation, power, temperature)")
    if engine_file:
        ap.add_argument("--engine", choices=("llamacpp", "normalized"), default="llamacpp",
                        help="llamacpp (default): the dashboard for llama.cpp, from the localworker_llamacpp_* series, written to %s.json; "
                             "normalized: the dashboard for other engines (vLLM, SGLang, ...), from the engine-independent "
                             "localworker_engine_* series, written to %s.json" % (file_name, engine_file))
    a = ap.parse_args(argv)
    engine = getattr(a, "engine", "llamacpp")
    if engine == "normalized":
        file_name = engine_file
    out = a.out or os.path.join(HERE, "dashboards", *(("library",) if a.library else ()), file_name + ".json")
    ds = {"type": ds_type, "uid": "${%s}" % ds_input if a.library else a.uid}
    return Opts(a.library, a.uid, out, ds, ds_input, gpu=not getattr(a, "no_gpu", False), engine=engine)


def finish(d, opts, panels, plugin_name):
    """Write the dashboard `d` (its `panels` already filled). In library mode wrap it as an export for sharing."""
    if opts.library:
        d["id"] = None
        d["links"] = []  # a link to another dashboard needs that dashboard's uid on the importing site
        d["editable"] = True  # imported by hand: the owner may want to change it
        types = sorted({p["type"] for p in panels if p["type"] != "row"})
        requires = [{"type": "grafana", "id": "grafana", "name": "Grafana", "version": GRAFANA_MIN},
                    {"type": "datasource", "id": opts.ds["type"], "name": plugin_name, "version": "1.0.0"}]
        requires += [{"type": "panel", "id": t, "name": PANEL_NAMES[t], "version": ""} for t in types]
        requires.sort(key=lambda r: ({"grafana": 0, "datasource": 1, "panel": 2}[r["type"]], r["id"]))
        d = {"__inputs": [{"name": opts.ds_input, "label": plugin_name, "description": "", "type": "datasource",
                           "pluginId": opts.ds["type"], "pluginName": plugin_name}],
             "__elements": {}, "__requires": requires, **d}
    os.makedirs(os.path.dirname(opts.out), exist_ok=True)
    with open(opts.out, "w") as f:
        json.dump(d, f, indent=1)
        f.write("\n")
    n = len(panels)
    shown = os.path.relpath(opts.out)
    shown = opts.out if shown.startswith("..") else shown
    print(f"{shown}: {n} panels ({sum(1 for p in panels if p['type'] != 'row')} without rows)"
          + (" [library]" if opts.library else ""), file=sys.stderr)
