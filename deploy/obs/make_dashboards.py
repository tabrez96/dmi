"""Generate the Grafana dashboards (provisioning/dashboards/json/*.json). Run after editing: python3 make_dashboards.py

dmi-crew    : the one dashboard. Public: counts, timings and two spend totals (all-time and per prompt; the operator chose
              to share them), no model names, no message text. Operator-only: the panels with ids from 91 up (spend per day,
              crew member, ticket and PR, the models table). The log lives on its own page, /dashboard/logs. dmi sends them, and answers their
              queries, only to a viewer who logged in at /dashboard/login. Everyone else gets the locked card (id 98) in
              their place. See hq/activity.py (GATED_FROM, LOCK_PANEL).
"""
import json
from pathlib import Path

OUT = Path(__file__).with_name("provisioning") / "dashboards" / "json"
DS = {"type": "frser-sqlite-datasource", "uid": "dmi-activity"}
LOGS = {"type": "victoriametrics-logs-datasource", "uid": "dmi-logs"}
AMBER, GREEN, RED = "#f5a524", "#34d399", "#f87171"
FROM, TO = "$__from/1000", "$__to/1000"


def query(sql, fmt="time_series", ref="A", ds=DS, time_cols=("time",)):
    return {"refId": ref, "datasource": ds, "queryText": sql, "rawQueryText": sql, "queryType": fmt,
            "timeColumns": list(time_cols)}


def panel(pid, title, kind, x, y, w, h, targets, color=AMBER, unit=None, extra=None, desc=None):
    result = {"id": pid, "title": title, "type": kind, "gridPos": {"x": x, "y": y, "w": w, "h": h},
         "datasource": targets[0].get("datasource", DS), "targets": targets,
         "fieldConfig": {"defaults": {"color": {"mode": "fixed", "fixedColor": color}, **({"unit": unit} if unit else {}),
                                      "custom": {"fillOpacity": 25, "lineWidth": 2}}, "overrides": []},
         "options": {}}
    if desc:
        result["description"] = desc
    if extra:
        result.update(extra)
    return result


def dash(uid, title, panels, tags):
    return {"uid": uid, "title": title, "tags": tags, "schemaVersion": 39, "version": 1, "editable": False,
            "timezone": "browser", "refresh": "1m", "time": {"from": "now-7d", "to": "now"},
            "panels": panels, "templating": {"list": []}, "annotations": {"list": []}, "style": "dark"}


CONC = f"""WITH RECURSIVE t(ts) AS (SELECT (CAST({FROM} AS INT)/300)*300 UNION ALL SELECT ts+300 FROM t WHERE ts < {TO})
SELECT ts AS time, (SELECT COUNT(*) FROM runs r WHERE r.started <= t.ts AND COALESCE(r.ended, MIN(CAST(strftime('%s','now') AS INTEGER), r.started+3600)) > t.ts)
 AS "agents at once" FROM t ORDER BY ts"""     # the runs going at each sampled instant, not just within its 5 minutes
OK_FAIL = f"""SELECT (CAST(started AS INT)/3600)*3600 AS time, SUM(ok=1) AS finished, SUM(COALESCE(ok,1)=0) AS failed
FROM runs WHERE started BETWEEN {FROM} AND {TO} AND ended IS NOT NULL GROUP BY 1 ORDER BY 1"""
BY_ROLE = f"SELECT role, COUNT(*) AS runs FROM runs WHERE started BETWEEN {FROM} AND {TO} GROUP BY role ORDER BY runs DESC"
DUR = f"""SELECT role, ROUND(AVG(ended-started)/60.0,1) AS "avg minutes" FROM runs
WHERE started BETWEEN {FROM} AND {TO} AND ended IS NOT NULL AND ended-started<=3600 GROUP BY role ORDER BY 2 DESC"""
RUNS = f"SELECT COUNT(*) AS runs FROM runs WHERE started BETWEEN {FROM} AND {TO}"
RUNNING = "SELECT COUNT(*) AS \"running now\" FROM runs WHERE ended IS NULL AND started > strftime('%s','now')-3600"
SUCCESS = f"""SELECT ROUND(100.0*SUM(ok=1)/NULLIF(COUNT(*),0),1) AS "success %" FROM runs
WHERE started BETWEEN {FROM} AND {TO} AND ended IS NOT NULL"""
# The most runs going at the same instant, by a sweep: the runs already going when the range starts, then +1 at each
# start and -1 at each end inside it (ends first at a tie). One pass, so it stays quick with a long history.
_END = "COALESCE(ended, MIN(CAST(strftime('%s','now') AS INTEGER), started+3600))"
PEAK = f"""WITH ev AS (
 SELECT started AS t, 1 AS d FROM runs WHERE started > {FROM} AND started <= {TO}
 UNION ALL SELECT {_END} AS t, -1 AS d FROM runs WHERE started <= {TO} AND {_END} > {FROM} AND {_END} <= {TO}),
 sweep AS (SELECT SUM(d) OVER (ORDER BY t, d ROWS UNBOUNDED PRECEDING) AS running FROM ev)
SELECT (SELECT COUNT(*) FROM runs WHERE started <= {FROM} AND {_END} > {FROM})
 + MAX(0, COALESCE((SELECT MAX(running) FROM sweep), 0)) AS 'most at once'"""
EVENTS = f"""SELECT datetime(ts,'unixepoch') AS "when (UTC)", 'T-'||ticket_id AS ticket, actor, COALESCE(to_state, kind) AS "what happened"
FROM events WHERE ts BETWEEN {FROM} AND {TO} ORDER BY ts DESC LIMIT 40"""
COST = f"""SELECT (CAST(started AS INT)/86400)*86400 AS time, ROUND(SUM(COALESCE(cost_usd,0)),2) AS "USD per day" FROM runs
WHERE started BETWEEN {FROM} AND {TO} GROUP BY 1 ORDER BY 1"""
COST_ROLE = f"""SELECT role, ROUND(SUM(COALESCE(cost_usd,0)),2) AS usd FROM runs
WHERE started BETWEEN {FROM} AND {TO} GROUP BY role ORDER BY usd DESC"""
COST_MODEL = f"""SELECT model, COUNT(*) AS runs, ROUND(SUM(COALESCE(cost_usd,0)),2) AS usd FROM runs
WHERE started BETWEEN {FROM} AND {TO} GROUP BY model ORDER BY usd DESC"""

PROMPTS = f"SELECT COUNT(*) AS prompts FROM messages WHERE author='pm' AND kind='say' AND ts BETWEEN {FROM} AND {TO}"
SHIPPED_PRS = """SELECT COUNT(*) AS "PRs shipped" FROM tickets WHERE state='shipped' AND pr_number IS NOT NULL"""
LAUNCHED = "SELECT COUNT(*) AS products FROM products WHERE state='launched'"
HOURS = f"""SELECT ROUND(SUM(MIN(COALESCE(ended, strftime('%s','now'))-started, 3600))/3600.0,1) AS hours FROM runs
WHERE started BETWEEN {FROM} AND {TO}"""
PROMPTS_DAY = f"""SELECT (CAST(ts AS INT)/86400)*86400 AS time, COUNT(*) AS "prompts given" FROM messages
WHERE author='pm' AND kind='say' AND ts BETWEEN {FROM} AND {TO} GROUP BY 1 ORDER BY 1"""
PRS_DAY = f"""SELECT (CAST(e.ts AS INT)/86400)*86400 AS time, COUNT(*) AS "PRs shipped" FROM events e JOIN tickets t ON t.id=e.ticket_id
WHERE e.to_state='shipped' AND t.pr_number IS NOT NULL AND e.ts BETWEEN {FROM} AND {TO} GROUP BY 1 ORDER BY 1"""
PIPELINE = "SELECT state, COUNT(*) AS tickets FROM tickets GROUP BY state ORDER BY tickets DESC"
TALK = f"SELECT author AS crew, COUNT(*) AS messages FROM messages WHERE kind='say' AND author!='pm' AND ts BETWEEN {FROM} AND {TO} GROUP BY author ORDER BY 2 DESC"

REVIEW = "kind='transition' AND from_state IN ('in_qa','design_qa','pr_review') AND to_state NOT IN ('blocked','escalated')"
SENT_BACK = f"SELECT ROUND(100.0*SUM(to_state='ready_for_dev')/NULLIF(COUNT(*),0),1) AS \"sent back %\" FROM events WHERE {REVIEW} AND ts BETWEEN {FROM} AND {TO}"
OUTCOMES = f"""SELECT CASE from_state WHEN 'in_qa' THEN 'QA' WHEN 'design_qa' THEN 'design check' ELSE 'PR review' END AS stage,
SUM(to_state!='ready_for_dev') AS passed, SUM(to_state='ready_for_dev') AS "sent back" FROM events
WHERE {REVIEW} AND ts BETWEEN {FROM} AND {TO} GROUP BY from_state"""
TO_SHIP = f"""SELECT 'T-'||s.ticket_id AS ticket, ROUND((s.ts-MIN(r.ts))/3600.0,1) AS hours FROM events s
JOIN events r ON r.ticket_id=s.ticket_id AND r.to_state='ready_for_dev'
WHERE s.to_state='shipped' AND s.ts BETWEEN {FROM} AND {TO} GROUP BY s.ticket_id ORDER BY s.ts"""
AVG_SHIP = f"""SELECT ROUND(AVG(h),1) AS hours FROM (SELECT (s.ts-MIN(r.ts))/3600.0 AS h FROM events s
JOIN events r ON r.ticket_id=s.ticket_id AND r.to_state='ready_for_dev'
WHERE s.to_state='shipped' AND s.ts BETWEEN {FROM} AND {TO} GROUP BY s.ticket_id)"""
IN_FLIGHT = "SELECT COUNT(*) AS tickets FROM tickets WHERE state NOT IN ('shipped','rejected','blocked')"
PER_PR = """SELECT 'T-'||t.id AS ticket, ROUND(SUM(COALESCE(r.cost_usd,0)),2) AS usd FROM runs r
JOIN tickets t ON r.subject='ticket' AND r.subject_id=t.id WHERE t.state='shipped' AND t.pr_number IS NOT NULL GROUP BY t.id ORDER BY t.id"""
AVG_PR = """SELECT ROUND(SUM(COALESCE(r.cost_usd,0))/NULLIF(COUNT(DISTINCT t.id),0),2) AS usd FROM runs r
JOIN tickets t ON r.subject='ticket' AND r.subject_id=t.id WHERE t.state='shipped' AND t.pr_number IS NOT NULL"""

TOTAL_SPEND = "SELECT ROUND(SUM(COALESCE(cost_usd,0)),2) AS usd FROM runs"
PER_PROMPT = f"""SELECT ROUND((SELECT SUM(COALESCE(cost_usd,0)) FROM runs WHERE started BETWEEN {FROM} AND {TO})
/NULLIF((SELECT COUNT(*) FROM messages WHERE author='pm' AND kind='say' AND ts BETWEEN {FROM} AND {TO}),0),2) AS usd"""

stat = {"options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "value", "graphMode": "none"}}
bars = {"options": {"orientation": "horizontal", "showValue": "auto", "legend": {"showLegend": False}}}
ts = {"options": {"legend": {"displayMode": "list", "placement": "bottom"}}}

public = dash("dmi-crew", "Dunder Mifflin: crew activity", [
    panel(1, "Prompts given", "stat", 0, 0, 4, 4, [query(PROMPTS, "table")], extra=stat, desc="Messages the operator sent to the crew."),
    panel(2, "PRs shipped", "stat", 4, 0, 4, 4, [query(SHIPPED_PRS, "table")], GREEN, extra=stat, desc="All time."),
    panel(4, "Products launched", "stat", 12, 0, 4, 4, [query(LAUNCHED, "table")], GREEN, extra=stat, desc="All time."),
    panel(5, "Agent runs", "stat", 16, 0, 4, 4, [query(RUNS, "table")], extra=stat),
    panel(6, "Hours worked", "stat", 20, 0, 4, 4, [query(HOURS, "table")], extra=stat),
    panel(7, "Running now", "stat", 0, 4, 4, 4, [query(RUNNING, "table")], GREEN, extra=stat),
    panel(8, "Peak at once", "stat", 4, 4, 4, 4, [query(PEAK, "table")], extra=stat,
          desc="The most agent runs going at the same moment in the range (chat replies included)."),
    panel(9, "Runs OK", "stat", 8, 4, 4, 4, [query(SUCCESS, "table")], GREEN, "percent", extra=stat),
    panel(13, "Sent back", "stat", 12, 4, 4, 4, [query(SENT_BACK, "table")], AMBER, "percent", extra=stat,
          desc="Sent back after review: share of QA, design and PR reviews that sent the ticket back to the engineer."),
    panel(19, "Hours to ship", "stat", 16, 4, 4, 4, [query(AVG_SHIP, "table")], extra=stat,
          desc="Average hours to ship a ticket: from ready for development to merged. Includes waiting for approval."),
    panel(20, "In flight", "stat", 20, 4, 4, 4, [query(IN_FLIGHT, "table")], extra=stat, desc="Tickets in flight: not yet shipped, rejected or blocked."),
    panel(10, "Prompts and shipped PRs per day", "timeseries", 0, 8, 12, 8, [query(PROMPTS_DAY), {**query(PRS_DAY), "refId": "B"}], extra={
        **ts, "fieldConfig": {"defaults": {"custom": {"drawStyle": "bars", "fillOpacity": 70}}, "overrides": [
            {"matcher": {"id": "byName", "options": "PRs shipped"}, "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": GREEN}}]},
            {"matcher": {"id": "byName", "options": "prompts given"}, "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": AMBER}}]}]}}),
    panel(11, "Tickets by stage (now)", "barchart", 12, 8, 6, 8, [query(PIPELINE, "table")], extra={
        "options": {"orientation": "horizontal", "legend": {"showLegend": False}, "xField": "state"}}),
    panel(12, "Chat messages per crew member", "barchart", 18, 8, 6, 8, [query(TALK, "table")], extra={
        "options": {"orientation": "horizontal", "legend": {"showLegend": False}, "xField": "crew"}}),
    panel(23, "Total spent (all time)", "stat", 0, 0, 12, 4, [query(TOTAL_SPEND, "table")],
          extra={**stat, "fieldConfig": {"defaults": {"unit": "currencyUSD"}, "overrides": []}}, desc="Every run since the start."),
    panel(24, "Spend per prompt", "stat", 0, 0, 12, 4, [query(PER_PROMPT, "table")],
          extra={**stat, "fieldConfig": {"defaults": {"unit": "currencyUSD"}, "overrides": []}}, desc="Spend in range divided by the prompts sent in the same range."),
    panel(21, "Hours to ship each ticket", "barchart", 0, 16, 12, 8, [query(TO_SHIP, "table")], extra={
        "options": {"orientation": "auto", "legend": {"showLegend": False}, "xField": "ticket"}},
          desc="Ready for development to merged. Includes waiting for approval."),
    panel(22, "Review outcomes by stage", "barchart", 12, 16, 12, 8, [query(OUTCOMES, "table")], extra={
        "options": {"orientation": "horizontal", "stacking": "normal", "legend": {"displayMode": "list", "placement": "bottom"}, "xField": "stage"},
        "fieldConfig": {"defaults": {}, "overrides": [
            {"matcher": {"id": "byName", "options": "passed"}, "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": GREEN}}]},
            {"matcher": {"id": "byName", "options": "sent back"}, "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": RED}}]}]}}),
    panel(14, "Agents running at once", "timeseries", 0, 24, 24, 8, [query(CONC)], extra=ts,
          desc="How many agent runs overlapped, in 5 minute steps."),
    panel(15, "Finished and failed runs per hour", "timeseries", 0, 32, 12, 8, [query(OK_FAIL)], extra={
        **ts, "fieldConfig": {"defaults": {"custom": {"drawStyle": "bars", "fillOpacity": 70, "stacking": {"mode": "normal"}}},
                              "overrides": [{"matcher": {"id": "byName", "options": "failed"},
                                             "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": RED}}]},
                                            {"matcher": {"id": "byName", "options": "finished"},
                                             "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": GREEN}}]}]}}),
    panel(16, "Runs per crew member", "barchart", 12, 32, 12, 8, [query(BY_ROLE, "table")], extra={
        "options": {"orientation": "horizontal", "legend": {"showLegend": False}, "xField": "role"}}),
    panel(17, "Average run length (minutes)", "barchart", 0, 40, 12, 8, [query(DUR, "table")], extra={
        "options": {"orientation": "horizontal", "legend": {"showLegend": False}, "xField": "role"}}),
    panel(18, "Latest ticket activity", "table", 12, 40, 12, 8, [query(EVENTS, "table", time_cols=())]),
], ["dmi", "public"])

_ops = dash("ops", "operator panels, merged into dmi-crew below", [
    panel(1, "Spend in range (USD)", "stat", 0, 0, 6, 4, [query(f"SELECT ROUND(SUM(COALESCE(cost_usd,0)),2) AS usd FROM runs WHERE started BETWEEN {FROM} AND {TO}", "table")],
          extra={**stat, "fieldConfig": {"defaults": {"unit": "currencyUSD"}, "overrides": []}}),
    panel(2, "Spend per day", "timeseries", 6, 0, 18, 8, [query(COST)], extra=ts),
    panel(3, "Spend per crew member", "barchart", 0, 8, 12, 8, [query(COST_ROLE, "table")],
          extra={"options": {"orientation": "horizontal", "legend": {"showLegend": False}, "xField": "role"}}),
    panel(4, "Models", "table", 12, 8, 12, 8, [query(COST_MODEL, "table")]),
    panel(8, "Total spent (all time)", "stat", 0, 0, 8, 4, [query(TOTAL_SPEND, "table")],
          extra={**stat, "fieldConfig": {"defaults": {"unit": "currencyUSD"}, "overrides": []}}, desc="Every run since the start, not just the selected range."),
    panel(9, "Spend per prompt", "stat", 0, 0, 8, 4, [query(PER_PROMPT, "table")],
          extra={**stat, "fieldConfig": {"defaults": {"unit": "currencyUSD"}, "overrides": []}},
          desc="Spend in range divided by the prompts you sent in the same range."),
    panel(6, "Spend per shipped PR (USD)", "stat", 0, 16, 6, 8, [query(AVG_PR, "table")],
          extra={**stat, "fieldConfig": {"defaults": {"unit": "currencyUSD"}, "overrides": []}},
          desc="All time: the average cost of every ticket run, per shipped PR."),
    panel(7, "Spend per ticket (shipped PRs)", "barchart", 6, 16, 18, 8, [query(PER_PR, "table")], desc="All time.",
          extra={"options": {"orientation": "auto", "legend": {"showLegend": False}, "xField": "ticket"}}),
    panel(5, "Activity log (messages, runs, VMs, state changes)", "logs", 0, 24, 24, 14,
          [{"refId": "A", "datasource": LOGS, "expr": "app:dmi", "queryType": "instant", "maxLines": 200}],
          extra={"options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending"}}),
], [])



def header(pid, title):
    """A section heading across the dashboard (a Grafana row that stays open)."""
    return {"id": pid, "type": "row", "title": title, "collapsed": False, "panels": [],
            "gridPos": {"x": 0, "y": 0, "w": 24, "h": 1}}


def layout(dashboard, rows):
    """Place panels row by row: rows = [[(title, width), ...], ...], or a heading's title on its own. Few, wide
    panels so no title is cut off on a phone."""
    by = {each["title"]: each for each in dashboard["panels"]}
    y = 0
    for row in rows:
        if isinstance(row, str):               # a section heading
            by[row]["gridPos"] = {"x": 0, "y": y, "w": 24, "h": 1}
            y += 1
            continue
        h = max(4 if by[t]["type"] == "stat" else 8 for t, _ in row)
        x = 0
        for t, w in row:
            by[t]["gridPos"] = {"x": x, "y": y, "w": w, "h": h}
            x += w
        y += h
    assert len(by) == sum(1 if isinstance(r, str) else len(r) for r in rows), "every panel needs a place"


GATED_IDS = {"Spend in range (USD)": 91, "Spend per shipped PR (USD)": 92, "Spend per day": 93,
             "Spend per crew member": 94, "Spend per ticket (shipped PRs)": 95, "Models": 96}
for _p in _ops["panels"]:
    if _p["title"] in GATED_IDS:
        _p["id"] = GATED_IDS[_p["title"]]
        public["panels"].append(_p)

# Section headings, so it's plain which numbers follow the time filter. Ids below 90 are public; 97 is operator-only
# (visitors see the locked card there instead).
SECTIONS = {80: "All time and right now (the time filter doesn't change these)", 81: "In the selected time range (top right)", 97: "Spend breakdowns (private)"}
public["panels"] += [header(pid, title) for pid, title in SECTIONS.items()]

layout(public, [
    "All time and right now (the time filter doesn't change these)",
    [("PRs shipped", 8), ("Products launched", 8), ("Total spent (all time)", 8)],
    [("Running now", 12), ("In flight", 12)],
    [("Tickets by stage (now)", 24)],
    "In the selected time range (top right)",
    [("Prompts given", 8), ("Agent runs", 8), ("Hours worked", 8)],
    [("Peak at once", 8), ("Runs OK", 8), ("Sent back", 8)],
    [("Hours to ship", 12), ("Spend per prompt", 12)],
    [("Prompts and shipped PRs per day", 12), ("Chat messages per crew member", 12)],
    [("Hours to ship each ticket", 12), ("Review outcomes by stage", 12)],
    [("Agents running at once", 24)],
    [("Finished and failed runs per hour", 12), ("Runs per crew member", 12)],
    [("Average run length (minutes)", 12), ("Latest ticket activity", 12)],
    "Spend breakdowns (private)",
    [("Spend in range (USD)", 12), ("Spend per shipped PR (USD)", 12)],
    [("Spend per day", 12), ("Spend per crew member", 12)],
    [("Spend per ticket (shipped PRs)", 12), ("Models", 12)],
])
# The card visitors see in place of the operator-only panels. dmi drops it, and sends those panels, once the viewer has logged in.
_first = next(each for each in public["panels"] if each["id"] == 97)     # where the private section starts
_lock = panel(98, "Spend breakdowns", "text", 0, _first["gridPos"]["y"], 24, 5, [query("SELECT 1", "table")],
              extra={"options": {"mode": "html", "content": (
                  '<div style="display:flex;flex-direction:column;align-items:center;justify-content:center;height:100%;gap:14px">'
                  '<div style="opacity:.8">The spend breakdowns are private.</div>'
                  '<a href="/dashboard/login" target="_top" style="padding:9px 20px;border-radius:8px;background:#f5a524;'
                  'color:#111;font-weight:600;text-decoration:none">Log in to view them</a></div>')}})
_lock.pop("targets"), _lock.pop("datasource")
public["panels"].append(_lock)

OUT.mkdir(parents=True, exist_ok=True)
for dashboard in (public,):
    (OUT / f"{dashboard['uid']}.json").write_text(json.dumps(dashboard, indent=1))
print("wrote", [p.name for p in OUT.iterdir()])
