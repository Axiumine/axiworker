#!/usr/bin/env python3
"""Generate dashboards/localworker-requests.json: every request of the local LLM worker, one row each (dashboard "Local worker: every request").

The dispatcher (the queue in front of the model) writes ONE PostgreSQL row per request into dispatcher.request_log (table of
dispatcher/schema.sql, part 4). This dashboard reads that table, so it shows what the Prometheus dashboard `Local worker` cannot:
the exact wait, delivery time and speed of each single request. Sources:
- a PostgreSQL datasource (default uid `axiworker-pg`, provisioning/datasource-localworker-pg.yaml), a role that can only SELECT
  (deploy/grafana-reader.sql);
- table columns used: ts (finish time), client_id (agent session), queue, outcome, http_status, waited_ms (time in the queue),
  ran_ms (time at the model = delivery), total_ms, prompt_tokens (processed, cached ones not counted), prompt_cached_tokens,
  completion_tokens, prefill_tps, decode_tps. Speeds and token counts are NULL when llama.cpp sent no timings.
SQL rules: every query filters on `ts` with $__timeFilter (index request_log_ts) and on the variables `client` and `queue` with
`= ANY(ARRAY[$client]::text[])`: Grafana quotes each value of a multi-value variable ('a','b'), and ARRAY[] still parses when the
list is empty (a plain IN () would be a syntax error on a quiet range). Everything tolerates NULLs.
Run:  python3 make-localworker-requests-dashboard.py [--pg-uid UID]    provisioning form (default uid axiworker-pg)
      python3 make-localworker-requests-dashboard.py --library         grafana.com / import form (dashboards/library/)
Check the statements against a PostgreSQL with the schema: tools/validate_dashboards.py.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dashlib  # noqa: E402

O = dashlib.options(__doc__, "localworker-requests", "--pg-uid", "axiworker-pg", "grafana-postgresql-datasource", "DS_POSTGRESQL")
PG = O.ds
TABLE = "dispatcher.request_log"
FILTER = "$__timeFilter(ts)\n  AND client_id = ANY(ARRAY[$client]::text[])\n  AND queue = ANY(ARRAY[$queue]::text[])"
NOVALUE = "no requests in this range"
MAXPOINTS = 20000  # most recent points drawn by the one-point-per-request panels (a month of traffic would be heavy)
OUTCOME_COLORS = (("served", "green"), ("error", "red"), ("dropped", "purple"))
panels = []


def nid():
    return len(panels) + 1


def q(sql, fmt="time_series", ref="A"):
    return {"datasource": PG, "refId": ref, "format": fmt, "rawQuery": True, "editorMode": "code", "rawSql": sql}


def row(title, y):
    panels.append({"type": "row", "title": title, "id": nid(), "collapsed": False, "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": []})


def steps(*pairs):
    return {"mode": "absolute", "steps": [{"color": c, "value": v} for v, c in pairs]}


def fixed(color):
    return {"mode": "fixed", "fixedColor": color}


def colors(*pairs):
    return [{"matcher": {"id": "byName", "options": n}, "properties": [{"id": "color", "value": fixed(c)}]} for n, c in pairs]


def over(name, **props):
    """Field override by column name: over("Wait", unit="s", decimals=1, **{"custom.width": 90})."""
    return {"matcher": {"id": "byName", "options": name}, "properties": [{"id": k, "value": v} for k, v in props.items()]}


NULL_DASH = {"type": "special", "options": {"match": "null", "result": {"text": "-", "color": "text", "index": 0}}}


def stat(title, sql, x, y, w=4, h=4, unit="none", th=None, desc="", decimals=None, color="background"):
    d = {"unit": unit, "mappings": [], "thresholds": th or steps((None, "green")), "noValue": NOVALUE}
    if decimals is not None:
        d["decimals"] = decimals
    panels.append({"type": "stat", "title": title, "id": nid(), "datasource": PG, "description": desc,
                   "gridPos": {"h": h, "w": w, "x": x, "y": y}, "targets": [q(sql, "table")],
                   "options": {"colorMode": color, "graphMode": "none", "textMode": "value", "justifyMode": "center",
                               "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}},
                   "fieldConfig": {"defaults": d, "overrides": []}})


def points(title, sql, x, y, w=12, h=8, unit="short", desc="", overrides=None, color="blue", th=None, decimals=None):
    """Time series drawn as points only: one dot per request, no line."""
    custom = {"drawStyle": "points", "pointSize": 5, "showPoints": "always", "lineWidth": 0, "fillOpacity": 0, "spanNulls": False}
    d = {"unit": unit, "custom": custom, "noValue": NOVALUE, "min": 0, "color": fixed(color)}
    if decimals is not None:
        d["decimals"] = decimals
    if th:
        d["thresholds"] = th
        custom["thresholdsStyle"] = {"mode": "line"}
    panels.append({"type": "timeseries", "title": title, "id": nid(), "datasource": PG, "description": desc,
                   "gridPos": {"h": h, "w": w, "x": x, "y": y}, "targets": [q(sql)],
                   "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                               "tooltip": {"mode": "single", "sort": "none"}},
                   "fieldConfig": {"defaults": d, "overrides": overrides or []}})


def lines(title, sql, x, y, w=12, h=8, unit="short", desc="", overrides=None, bars=False, stack=False, th=None, decimals=None,
          interval="1m"):
    """Time series per interval. `interval` is the smallest bucket (Grafana makes it longer when the range is long)."""
    custom = {"lineWidth": 2, "fillOpacity": 10, "showPoints": "never", "spanNulls": True}
    if bars:
        custom.update({"drawStyle": "bars", "fillOpacity": 60, "lineWidth": 1})
    if stack:
        custom["stacking"] = {"mode": "normal", "group": "A"}
    d = {"unit": unit, "custom": custom, "noValue": NOVALUE, "min": 0}
    if decimals is not None:
        d["decimals"] = decimals
    if th:
        d["thresholds"] = th
        custom["thresholdsStyle"] = {"mode": "line"}
    panels.append({"type": "timeseries", "title": title, "id": nid(), "datasource": PG, "description": desc, "interval": interval,
                   "gridPos": {"h": h, "w": w, "x": x, "y": y}, "targets": [q(sql)],
                   "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                               "tooltip": {"mode": "multi", "sort": "desc"}},
                   "fieldConfig": {"defaults": d, "overrides": overrides or []}})


def table(title, sql, x, y, w=24, h=12, desc="", overrides=None, sort="Time"):
    panels.append({"type": "table", "title": title, "id": nid(), "datasource": PG, "description": desc,
                   "gridPos": {"h": h, "w": w, "x": x, "y": y}, "targets": [q(sql, "table")],
                   "options": {"showHeader": True, "cellHeight": "sm", "sortBy": [{"displayName": sort, "desc": True}],
                               "footer": {"show": False, "reducer": ["sum"], "fields": ""}},
                   "fieldConfig": {"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}, "filterable": True, "inspect": False},
                                                "mappings": [NULL_DASH], "noValue": NOVALUE, "color": {"mode": "thresholds"},
                                                "thresholds": steps((None, "text"))},
                                   "overrides": overrides or []}})


def barchart(title, sql, x, y, w=12, h=8, desc="", xfield="Wait"):
    panels.append({"type": "barchart", "title": title, "id": nid(), "datasource": PG, "description": desc,
                   "gridPos": {"h": h, "w": w, "x": x, "y": y}, "targets": [q(sql, "table")],
                   "options": {"orientation": "vertical", "xField": xfield, "showValue": "auto", "stacking": "none", "groupWidth": 0.9,
                               "barWidth": 0.97, "xTickLabelRotation": 0, "fullHighlight": False,
                               "legend": {"showLegend": False, "displayMode": "list", "placement": "bottom"},
                               "tooltip": {"mode": "single", "sort": "none"}},
                   "fieldConfig": {"defaults": {"unit": "short", "decimals": 0, "noValue": NOVALUE, "color": fixed("blue"),
                                                "custom": {"fillOpacity": 80, "lineWidth": 1, "axisLabel": "requests", "axisPlacement": "auto"}},
                                   "overrides": []}})


def secs(col):
    """Milliseconds column as seconds (double precision, NULL stays NULL)."""
    return f"({col} / 1000.0)::float8"


def pct(p, col):
    """percentile_cont ignores NULLs; the result is NULL when a group has none."""
    return f"percentile_cont({p}) WITHIN GROUP (ORDER BY {col})"


def one_point(value_sql, alias, where_extra="", metric=True):
    """One point per request: the most recent MAXPOINTS rows of the range, oldest first (time_series wants ascending time)."""
    m = ", outcome AS metric" if metric else ""
    mo = ", metric" if metric else ""
    return (f'SELECT time{mo}, "{alias}"\nFROM (\n  SELECT ts AS time{m}, {value_sql} AS "{alias}"\n  FROM {TABLE}\n  WHERE {FILTER}{where_extra}\n'
            f'  ORDER BY ts DESC\n  LIMIT {MAXPOINTS}\n) r\nORDER BY time')


def per_interval(cols, where_extra=""):
    """p50 / p95 / max per interval of one measure. cols = (column, divisor or "" for none)."""
    col, scale = cols
    s = f" / {scale}" if scale else ""
    return (f'SELECT\n  $__timeGroupAlias(ts,$__interval),\n  ({pct(0.5, col)}{s})::float8 AS "p50",\n  ({pct(0.95, col)}{s})::float8 AS "p95",\n'
            f'  (max({col}){s})::float8 AS "max"\nFROM {TABLE}\nWHERE {FILTER}{where_extra}\nGROUP BY 1\nORDER BY 1')


WAIT_TH = steps((None, "green"), (15, "orange"), (60, "red"))
NOT_NULL_WAIT = "\n  AND waited_ms IS NOT NULL"
SERVED_RAN = "\n  AND outcome = 'served'\n  AND ran_ms IS NOT NULL"
HAS_PREFILL = "\n  AND prefill_tps IS NOT NULL"
HAS_DECODE = "\n  AND decode_tps IS NOT NULL"
FILT_NOTE = "Follows the Session and Queue filters at the top and the time range (a request counts at the moment it finished). "

# ---------------------------------------------------------------- g. the range in six numbers
row("The selected time range", 0)
stat("Requests", f"SELECT count(*) AS \"requests\"\nFROM {TABLE}\nWHERE {FILTER}", 0, 1, color="none", decimals=0,
     desc=FILT_NOTE + "Every request the dispatcher finished in the range, answered or not (served, error, dropped).")
stat("Not served", f"SELECT count(*) FILTER (WHERE outcome <> 'served') AS \"not served\"\nFROM {TABLE}\nWHERE {FILTER}", 4, 1, decimals=0,
     th=steps((None, "green"), (1, "orange"), (10, "red")),
     desc=FILT_NOTE + "Requests that ended as error (the model or the dispatcher failed) or dropped (deadline, the caller hung up, cancelled). 0 is the goal.")
stat("Wait p95", f"SELECT ({pct(0.95, 'waited_ms')} / 1000.0)::float8 AS \"wait p95\"\nFROM {TABLE}\nWHERE {FILTER}", 8, 1, unit="s", decimals=1,
     th=WAIT_TH,
     desc=FILT_NOTE + "19 requests in 20 waited less than this in the queue (exact value of the rows, not a bucket estimate). Orange from 15 s, red from 60 s "
          "(alert LocalWorkerQueueWaitHigh uses 60 s). Dropped requests count with the time they waited before they were dropped.")
stat("Delivery p95", f"SELECT ({pct(0.95, 'ran_ms')} / 1000.0)::float8 AS \"delivery p95\"\nFROM {TABLE}\nWHERE {FILTER}\n  AND outcome = 'served'", 12, 1,
     unit="s", decimals=1, th=steps((None, "green"), (20, "orange"), (60, "red")),
     desc=FILT_NOTE + "Time at the model, from the moment the request got the slot to the last token (ran_ms), served requests only. 19 in 20 were delivered "
          "faster than this. It grows with the length of the prompt and of the answer; one check costs about 1 s at the model.")
stat("Prefill, median", f"SELECT ({pct(0.5, 'prefill_tps')})::float8 AS \"prefill tok/s\"\nFROM {TABLE}\nWHERE {FILTER}", 16, 1, unit="suffix:tok/s", decimals=0,
     color="none",
     desc=FILT_NOTE + "Median speed at which the model read the prompt, tokens per second (cached tokens not counted), over requests that reported timings. "
          "About 4,700 to 5,100 tok/s is normal on the GPU; far lower means it runs on the CPU or the card is shared.")
stat("Decode, median", f"SELECT ({pct(0.5, 'decode_tps')})::float8 AS \"decode tok/s\"\nFROM {TABLE}\nWHERE {FILTER}", 20, 1, unit="suffix:tok/s", decimals=0,
     th=steps((None, "red"), (80, "orange"), (120, "green")),
     desc=FILT_NOTE + "Median speed at which the model generated the answer, tokens per second, over requests that reported timings. Red below 80, orange below 120, "
          "green from 120 (the GPU does 300+, the CPU about 41; alert LocalWorkerSlowDecode uses 80).")

# ---------------------------------------------------------------- a. latest requests
row("Latest requests", 5)
latest = f"""SELECT
  ts AS "Time",
  client_id AS "Session",
  {secs('waited_ms')} AS "Wait",
  {secs('ran_ms')} AS "Delivery",
  {secs('total_ms')} AS "Total",
  prompt_tokens AS "Prompt tokens",
  prompt_cached_tokens AS "Cached tokens",
  prefill_tps AS "Prefill tok/s",
  completion_tokens AS "Completion tokens",
  decode_tps AS "Decode tok/s",
  outcome AS "Outcome",
  http_status AS "HTTP"
FROM {TABLE}
WHERE {FILTER}
ORDER BY ts DESC
LIMIT 200"""
table("Latest 200 requests", latest, 0, 6, h=12,
      desc="One line per request, newest first, 200 at most within the time range and the Session and Queue filters. Click a column header to sort (sorting only "
           "reorders these 200). Wait: time in the queue, coloured green under 15 s, orange from 15 s, red from 60 s. Delivery: time at the model until the last token. "
           "Total: wait + delivery, what the caller saw. Prompt tokens are the ones the model had to read, Cached tokens the ones it already had from the previous "
           "request of the session (prompt cache); Prefill and Decode are speeds in tokens per second. '-' means unknown: dropped requests have no delivery, and "
           "The engine does not always report timings. Outcome: served, error, or dropped (deadline, hung up, cancelled).",
      overrides=[
          over("Time", **{"custom.width": 170}),
          over("Session", **{"custom.width": 230}),
          over("Wait", unit="s", decimals=1, **{"custom.width": 90, "custom.cellOptions": {"type": "color-background", "mode": "basic"}, "thresholds": WAIT_TH}),
          over("Delivery", unit="s", decimals=1, **{"custom.width": 90}),
          over("Total", unit="s", decimals=1, **{"custom.width": 90}),
          over("Prompt tokens", unit="short", decimals=0, **{"custom.width": 165}),
          over("Cached tokens", unit="short", decimals=0, **{"custom.width": 165}),
          over("Prefill tok/s", unit="suffix:tok/s", decimals=0, **{"custom.width": 150}),
          over("Completion tokens", unit="short", decimals=0, **{"custom.width": 190}),
          over("Decode tok/s", unit="suffix:tok/s", decimals=0, **{"custom.width": 150}),
          over("Outcome", mappings=[{"type": "value", "options": {
              "served": {"text": "served", "color": "green", "index": 0}, "error": {"text": "error", "color": "red", "index": 1},
              "dropped": {"text": "dropped", "color": "purple", "index": 2}}}],
               **{"custom.width": 90, "custom.cellOptions": {"type": "color-text"}}),
          over("HTTP", decimals=0, **{"custom.width": 70}),
      ])

# ---------------------------------------------------------------- b. one point per request
row("Every request over time (one point per request)", 18)
points("Wait in the queue, per request", one_point(secs("waited_ms"), "wait", NOT_NULL_WAIT), 0, 19, unit="s", overrides=colors(*OUTCOME_COLORS), th=WAIT_TH,
       desc=FILT_NOTE + f"One dot per request at the time it finished, height = time spent in the queue (the {MAXPOINTS} most recent when the range holds more). "
            "Colour: green served, red error, purple dropped. The orange and red lines are 15 s and 60 s. A cloud near the bottom is a quiet queue; "
            "a column of dots going up is a burst of sessions waiting for the single model slot.")
points("Delivery time, per request", one_point(secs("ran_ms"), "delivery", "\n  AND ran_ms IS NOT NULL"), 12, 19, unit="s", overrides=colors(*OUTCOME_COLORS),
       desc=FILT_NOTE + "One dot per request, height = time at the model until the last token (ran_ms). Dropped requests that never reached the model have no dot. "
            "Long prompts and long answers sit higher; a dot far above its neighbours is a slow or stuck request (error dots in red).")
points("Prefill speed, per request", one_point("prefill_tps", "prefill tok/s", HAS_PREFILL, metric=False), 0, 27, unit="suffix:tok/s", decimals=0, color="blue",
       desc=FILT_NOTE + "One dot per request, height = how fast the model read the prompt, tokens per second (cached tokens not counted). "
            "Requests without timings (no dot) are those for which the engine reported none. Short prompts read slower per token because of fixed costs.")
points("Decode speed, per request", one_point("decode_tps", "decode tok/s", HAS_DECODE, metric=False), 12, 27, unit="suffix:tok/s", decimals=0, color="orange",
       desc=FILT_NOTE + "One dot per request, height = how fast the model generated the answer, tokens per second. About 300+ is normal on the GPU, about 41 on the CPU; "
            "a band that drops means the model lost the GPU. Answers of a few tokens are noisy.")

# ---------------------------------------------------------------- c. percentiles per interval
row("Per interval: p50, p95 and max", 35)
PCT_COLORS = colors(("p50", "green"), ("p95", "orange"), ("max", "red"))
INTERVAL_NOTE = ("Each point is one interval: the dashboard picks it from the time range (1 minute at least), so zoom in for finer points. "
                 "Exact values of the rows (percentile_cont), not bucket estimates; an interval without requests has no point. ")
lines("Wait in the queue, per interval", per_interval(("waited_ms", "1000.0"), NOT_NULL_WAIT), 0, 36, unit="s",
      overrides=PCT_COLORS, th=WAIT_TH,
      desc=FILT_NOTE + INTERVAL_NOTE + "Time in the queue: median, 95th percentile and the longest wait of each interval. "
           "p95 above the red line (60 s) for ten minutes fires the alert LocalWorkerQueueWaitHigh.")
lines("Delivery time, per interval", per_interval(("ran_ms", "1000.0"), SERVED_RAN), 12, 36, unit="s", overrides=PCT_COLORS,
      desc=FILT_NOTE + INTERVAL_NOTE + "Time at the model, served requests only: median, 95th percentile and the longest of each interval.")
lines("Prefill speed, per interval", per_interval(("prefill_tps", ""), HAS_PREFILL), 0, 44, unit="suffix:tok/s", decimals=0, overrides=PCT_COLORS,
      desc=FILT_NOTE + INTERVAL_NOTE + "Prompt reading speed in tokens per second (cached tokens not counted), over requests that reported timings. "
           "p50 is the typical request, max the best one; p95 is the 95th percentile of the speeds, so most requests are slower than it.")
lines("Decode speed, per interval", per_interval(("decode_tps", ""), HAS_DECODE), 12, 44, unit="suffix:tok/s", decimals=0, overrides=PCT_COLORS,
      desc=FILT_NOTE + INTERVAL_NOTE + "Answer generation speed in tokens per second, over requests that reported timings. "
           "p50 is the typical request. A median under 80 tok/s for 15 minutes fires the alert LocalWorkerSlowDecode.")

# ---------------------------------------------------------------- d. outcomes, f. histogram
row("Outcomes and the shape of the wait", 52)
lines("Requests per interval, by outcome",
      f'SELECT\n  $__timeGroupAlias(ts,$__interval),\n  outcome AS metric,\n  count(*) AS "requests"\nFROM {TABLE}\nWHERE {FILTER}\nGROUP BY 1, 2\nORDER BY 1, 2',
      0, 53, bars=True, stack=True, unit="short", decimals=0, overrides=colors(*OUTCOME_COLORS),
      desc=FILT_NOTE + INTERVAL_NOTE.replace("Exact values of the rows (percentile_cont), not bucket estimates; ", "") +
           "Requests finished in each interval, stacked by outcome: served (green), error (red, the model or the dispatcher failed), "
           "dropped (purple, deadline, the caller hung up or cancelled). The total is the throughput of the queue.")
HISTOGRAM = f"""WITH b(i, label) AS (
  VALUES (0, '< 1 s'), (1, '1-2 s'), (2, '2-5 s'), (3, '5-10 s'), (4, '10-30 s'), (5, '30-60 s'), (6, '1-2 min'), (7, '2-5 min'), (8, '5 min or more')
), h AS (
  SELECT width_bucket(waited_ms / 1000.0, ARRAY[1, 2, 5, 10, 30, 60, 120, 300]::numeric[]) AS i, count(*) AS n
  FROM {TABLE}
  WHERE {FILTER}
    AND waited_ms IS NOT NULL
  GROUP BY 1
)
SELECT b.label AS "Wait", COALESCE(h.n, 0) AS "Requests"
FROM b
LEFT JOIN h USING (i)
ORDER BY b.i"""
barchart("Wait in the queue, histogram", HISTOGRAM, 12, 53,
         desc=FILT_NOTE + "How many requests waited in each time band, over the whole range (empty bands show as 0). Most should sit in the first two bands; "
              "a tail to the right is what the sessions feel as a stall, and the last two bands are close to the 300 s deadline after which a class 1 request is dropped.")

# ---------------------------------------------------------------- e. per session
row("Sessions", 61)
SESSIONS = f"""SELECT
  client_id AS "Session",
  count(*) AS "Requests",
  count(*) FILTER (WHERE outcome <> 'served') AS "Not served",
  (avg(waited_ms) / 1000.0)::float8 AS "Mean wait",
  (max(waited_ms) / 1000.0)::float8 AS "Max wait",
  (avg(ran_ms) FILTER (WHERE outcome = 'served') / 1000.0)::float8 AS "Mean delivery",
  COALESCE(sum(prompt_tokens), 0) AS "Tokens in",
  COALESCE(sum(prompt_cached_tokens), 0) AS "Tokens in (cached)",
  COALESCE(sum(completion_tokens), 0) AS "Tokens out",
  max(ts) AS "Last request"
FROM {TABLE}
WHERE {FILTER}
GROUP BY client_id
ORDER BY count(*) DESC, client_id
LIMIT 200"""
table("Per session, selected range", SESSIONS, 0, 62, h=10, sort="Requests",
      desc=FILT_NOTE + "One line per agent session (200 busiest at most): how many requests, how many were not served, mean and longest wait in the queue, mean delivery "
           "time at the model, and tokens: Tokens in are the prompt tokens the model processed, Tokens in (cached) the ones it reused from its cache, Tokens out the "
           "generated ones. Sessions with a high mean wait are the ones that sent while others held the model; sessions with many requests are the heavy users. "
           "Click a header to sort.",
      overrides=[
          over("Session", **{"custom.width": 260}),
          over("Requests", decimals=0),
          over("Not served", decimals=0, **{"custom.cellOptions": {"type": "color-text"}, "thresholds": steps((None, "text"), (1, "orange"), (10, "red"))}),
          over("Mean wait", unit="s", decimals=1, **{"custom.cellOptions": {"type": "color-background", "mode": "basic"}, "thresholds": WAIT_TH}),
          over("Max wait", unit="s", decimals=1, **{"custom.cellOptions": {"type": "color-background", "mode": "basic"}, "thresholds": WAIT_TH}),
          over("Mean delivery", unit="s", decimals=1),
          over("Tokens in", unit="short", decimals=0, **{"custom.width": 140}),
          over("Tokens in (cached)", unit="short", decimals=0, **{"custom.width": 190}),
          over("Tokens out", unit="short", decimals=0, **{"custom.width": 140}),
          over("Last request", **{"custom.width": 200}),
      ])

# ---------------------------------------------------------------- variables and dashboard
CLIENTS = (f"SELECT client_id\nFROM (\n  SELECT client_id\n  FROM {TABLE}\n  WHERE $__timeFilter(ts)\n  GROUP BY client_id\n  ORDER BY max(ts) DESC\n  LIMIT 200\n) c\nORDER BY 1")
QUEUES = f"SELECT DISTINCT queue\nFROM {TABLE}\nWHERE $__timeFilter(ts)\nORDER BY 1"


def var(name, label, sql, desc):
    return {"type": "query", "name": name, "label": label, "description": desc, "datasource": PG, "query": sql, "definition": sql,
            "refresh": 2, "multi": True, "includeAll": True, "sort": 0, "hide": 0, "regex": "", "skipUrlSync": False,
            "current": {"selected": True, "text": ["All"], "value": ["$__all"]}, "options": []}


templating = [
    var("client", "Session", CLIENTS, "Agent sessions that made a request in the time range (the 200 most recent), as the dispatcher saw them (client_id). All = every one of them."),
    var("queue", "Queue", QUEUES, "Dispatcher queue (one per model; the worker normally has one, LIGHT). All = every queue that has requests in the range."),
]

d = {"uid": "localworker-requests", "title": "Local worker: every request", "tags": ["Axiumine", "axiworker", "llm"], "editable": False,
     "description": "Every request of the local LLM worker, one row each, from the PostgreSQL log of the dispatcher: wait in the queue, delivery time, "
                    "prefill and decode speed, per interval and per session. Needs the dispatcher's request log (dispatcher.request_log).",
     "timezone": "browser", "refresh": "30s", "time": {"from": "now-6h", "to": "now"}, "graphTooltip": 1, "schemaVersion": 41, "version": 1,
     "links": [{"title": "Local worker", "type": "link", "url": "/d/localworker", "keepTime": True, "icon": "dashboard"}],
     "templating": {"list": templating}, "annotations": {"list": []}, "panels": panels}
dashlib.finish(d, O, panels, "PostgreSQL")
