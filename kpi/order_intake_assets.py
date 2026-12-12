"""Bootstrap the order-intake desk's cost objects in Datadog (RC1-754).

The order-intake-desk app (ADR 0033 in that repo) records every model call's
cost in its own database and mirrors it here: one `order_intake.intake.cost_usd`
distribution point per intake, `order_intake.orders.*` gauges per dataset epoch,
and hand-built LLM Observability spans under `ml_app:order-intake` that carry
tokens but never a cost, so Datadog's estimate is its own. The app's record
is the source of truth; nothing here is read back into it.

    python -m kpi.order_intake_assets plan     # what exists, what would be created
    python -m kpi.order_intake_assets apply    # create what is missing, once

The `copilot_assets` pattern: idempotent by name, never an overwrite. After the
first apply the exported JSON under `datadog/` (dashboards/, monitors/, and
metrics/ for the tag configuration) is the record, and edits go through
`datadog_sync push`.

What is worth knowing before editing a query:

- **Cost widgets pin the unit.** `ml_obs.span.llm.total.cost` carries
  `nanodollar` unit metadata, so a widget that lets Datadog autoscale divides
  twice (RC1-405). Every cost widget here sets `custom_unit_label` "$" and,
  for query values, `autoscale: false`. Our own metric has no unit metadata;
  it is pinned anyway, so a later vendor change cannot rescale it.
- **The monitor is a defect alarm, not a load alarm.** It reads `max` of a
  per-intake value. Volume cannot trip it: the guard in the app should make a
  reference-size intake over $0.25 impossible.
- **The tag configuration** keeps only the bounded tags and switches on
  percentiles, which p50/p95 need. It is POSTed only once the metric has data:
  Datadog refuses a configuration for a metric it has never seen.
"""

from __future__ import annotations

import argparse
from typing import Any

import httpx

from kpi.copilot_assets import ALERT_HANDLE
from kpi.datadog_sync import client

SERVICE = "order-intake-desk"
ML_APP = "order-intake"
METRIC = "order_intake.intake.cost_usd"
ORDER_SPEND = "order_intake.orders.model_spend_usd"
ORDER_COUNT = "order_intake.orders.confirmed"
ORDER_COST = "order_intake.orders.cost_per_confirmed_usd"

#: The PRD 2.1 ceiling for a reference-size intake (<= 5 pages, <= 10 lines),
#: `ceiling_usd` and `monitoring.max_per_intake_alert_usd` in the app's
#: config/model_budget.yaml.
CEILING_USD = 0.25
#: `monitoring.min_sample`: p50/p95 over 7 days mean something only with this many.
MIN_SAMPLE = 20

#: The only tags the distribution is queryable by (ADR 0033 section 3). All are
#: closed sets; `case_id` and `version` are deliberately absent (spans carry them).
METRIC_TAGS = [
    "attempt_count", "customer", "env", "format", "model", "outcome", "service", "size_band",
]

MONITOR = "Order intake: reference-size intake over $0.25 (guard defect) (RC1-754)"
DASHBOARD_TITLE = "Order intake — cost per intake"
TAGS = ["rc1:754", f"service:{SERVICE}", "kind:cost", "generated:manual"]

#: Production intakes only. Replays and paid evaluation runs go out as
#: `service:dry-run` / `env:dev` and must never move the monitor.
PROD = f"env:prod,service:{SERVICE}"
DOLLARS = {"unit": {"type": "custom_unit_label", "label": "$"}}


def metric_tags_payload() -> dict[str, Any]:
    return {"data": {"type": "manage_tags", "id": METRIC, "attributes": {
        "tags": METRIC_TAGS, "metric_type": "distribution", "include_percentiles": True}}}


def monitor_payload() -> dict[str, Any]:
    return {
        "name": MONITOR,
        "type": "query alert",
        "query": f"max(last_5m):max:{METRIC}{{size_band:reference,{PROD}}} > {CEILING_USD}",
        "message": (
            "{{#is_alert}}A reference-size intake (<= 5 pages, <= 10 lines) cost "
            f"more than ${CEILING_USD} in model spend. The pre-call guard (ADR 0009) "
            "should make that impossible, so this is a **guard defect, not a busy "
            "day**: the metric is per intake, and volume cannot trip it.{{/is_alert}}\n\n"
            "Triage: find the case in LLM Observability (`ml_app:order-intake`, "
            "`run_size_band:reference`); its spans carry `case_id`. Then read that "
            "case's `model_calls` rows in the app database: the app's record is the "
            "source of truth, and the number here only mirrors it (ADR 0033). "
            "Check the price table version, a billing-unknown call charged at "
            "worst case, and the case cap the worker applied.\n\n"
            f"{ALERT_HANDLE}"
        ),
        "tags": TAGS,
        "priority": 2,
        "options": {
            "thresholds": {"critical": CEILING_USD},
            "include_tags": False,
            "notify_audit": False,
            # Intakes are sparse; silence is normal, not a failure.
            "notify_no_data": False,
            "renotify_interval": 0,
        },
    }


# --- dashboard ------------------------------------------------------------------------------------

def _q(name: str, query: str, aggregator: str | None = None) -> dict[str, Any]:
    q: dict[str, Any] = {"data_source": "metrics", "name": name, "query": query}
    if aggregator:
        q["aggregator"] = aggregator
    return q


def _value(title: str, query: str, aggregator: str, *, dollars: bool = True,
           formula: str = "q", conditional: list | None = None,
           precision: int = 4) -> dict[str, Any]:
    f: dict[str, Any] = {"formula": formula}
    if dollars:
        f["number_format"] = DOLLARS
    request: dict[str, Any] = {"response_format": "scalar", "formulas": [f],
                               "queries": [_q("q", query, aggregator)]}
    if conditional:
        request["conditional_formats"] = conditional
    return {"definition": {"title": title, "type": "query_value", "autoscale": False,
                           "precision": precision if dollars else 0, "requests": [request],
                           "time": {"live_span": "1w"}}}


def _toplist(title: str, query: str, aggregator: str, *, dollars: bool = True) -> dict[str, Any]:
    f: dict[str, Any] = {"formula": "q", "limit": {"count": 10, "order": "desc"}}
    if dollars:
        f["number_format"] = DOLLARS
    return {"definition": {"title": title, "type": "toplist", "time": {"live_span": "1w"},
                           "requests": [{"response_format": "scalar", "formulas": [f],
                                         "queries": [_q("q", query, aggregator)]}]}}


def _note(text: str) -> dict[str, Any]:
    return {"definition": {"type": "note", "content": text, "background_color": "gray",
                           "font_size": "14", "text_align": "left", "show_tick": False,
                           "has_padding": True}}


def dashboard_payload(monitor_id: int) -> dict[str, Any]:
    ref = f"{METRIC}{{size_band:reference,$env,$service}}"
    over = [{"comparator": ">", "value": CEILING_USD, "palette": "white_on_red"},
            {"comparator": "<=", "value": CEILING_USD, "palette": "white_on_green"}]
    thin = [{"comparator": "<", "value": MIN_SAMPLE, "palette": "white_on_yellow"},
            {"comparator": ">=", "value": MIN_SAMPLE, "palette": "white_on_green"}]
    widgets = [
        _note(
            "**Cost per intake** is the app's record (order-intake-desk ADR 0033): every model "
            "call for a case, retries and resumes included, a billing-unknown call at its worst "
            "case. One point per intake, sent when its model spend is final. **Reference size** "
            "is <= 5 pages and <= 10 lines. p50/p95 read only when the 7-day count is at least "
            f"{MIN_SAMPLE} (yellow below that: insufficient sample). Replays and paid runs are "
            "`service:dry-run`: switch the template variables to see them."
        ),
        _value("p50 cost per reference intake (7d)", f"p50:{ref}", "percentile"),
        _value("p95 cost per reference intake (7d)", f"p95:{ref}", "percentile"),
        _value("max cost per reference intake (7d)", f"max:{ref}", "max", conditional=over),
        _value("reference intakes (7d)", f"count:{ref}.as_count()", "sum", dollars=False,
               conditional=thin),
        {"definition": {
            "title": "p95 and max cost per reference intake, against the $0.25 ceiling",
            "type": "timeseries",
            "markers": [{"value": f"y = {CEILING_USD}", "display_type": "error dashed",
                         "label": f"${CEILING_USD} ceiling (PRD 2.1)"}],
            "requests": [{"response_format": "timeseries", "display_type": "line",
                          "formulas": [{"formula": "p95", "number_format": DOLLARS},
                                       {"formula": "mx", "number_format": DOLLARS}],
                          "queries": [_q("p95", f"p95:{ref}"), _q("mx", f"max:{ref}")]}]}},
        _toplist("p95 cost per intake by outcome", f"p95:{METRIC}{{$env,$service}} by {{outcome}}",
                 "percentile"),
        _toplist("p95 cost per intake by model", f"p95:{METRIC}{{$env,$service}} by {{model}}",
                 "percentile"),
        _toplist("p95 cost per intake by format", f"p95:{METRIC}{{$env,$service}} by {{format}}",
                 "percentile"),
        _toplist("p95 cost per intake by customer (reference id)",
                 f"p95:{METRIC}{{$env,$service}} by {{customer}}", "percentile"),
        _toplist("intakes by attempt count", f"count:{METRIC}{{$env,$service}} by {{attempt_count}}"
                 ".as_count()", "sum", dollars=False),
        _toplist("cost per confirmed order, by dataset epoch",
                 f"max:{ORDER_COST}{{$env,$service}} by {{dataset_epoch}}", "last"),
        _toplist("confirmed orders, by dataset epoch",
                 f"max:{ORDER_COUNT}{{$env,$service}} by {{dataset_epoch}}", "last", dollars=False),
        _toplist("model spend, by dataset epoch",
                 f"max:{ORDER_SPEND}{{$env,$service}} by {{dataset_epoch}}", "last"),
        _note(
            "**Reconciliation.** Left: Datadog's own estimate from the span tokens "
            "(`ml_obs.span.llm.total.cost` is nanodollars; divided by 1e9, unit pinned). Right: "
            "the app's record. They differ by design where the app charges a worst case Datadog "
            "cannot see (billing-unknown calls, reservations never settled) and wherever "
            "Datadog's price list differs. The written comparison is the app repo's "
            "docs/cost-report.md; the app's numbers are never adjusted to match."
        ),
        _value("Datadog estimated LLM cost (7d)",
               f"sum:ml_obs.span.llm.total.cost{{ml_app:{ML_APP},$env,$service}}.as_count()", "sum",
               formula="q / 1000000000"),
        _value("App-recorded cost per intake, summed (7d)",
               f"sum:{METRIC}{{$env,$service}}.as_count()", "sum"),
        {"definition": {"title": "Guard defect monitor", "type": "manage_status",
                        "query": f"id:{monitor_id}", "display_format": "countsAndList",
                        "color_preference": "text", "hide_zero_counts": True,
                        "show_last_triggered": True, "sort": "status,asc",
                        "summary_type": "monitors"}},
    ]
    return {
        "title": DASHBOARD_TITLE,
        "description": (
            "RC1-754. Model spend per intake and per confirmed order for the order-intake desk, "
            "mirrored from the app's own record (ADR 0033). Cost widgets pin the unit: Datadog's "
            "nanodollar metadata would otherwise convert twice (RC1-405)."
        ),
        "layout_type": "ordered",
        "template_variables": [{"name": "env", "prefix": "env", "available_values": [],
                                "default": "prod"},
                               {"name": "service", "prefix": "service", "available_values": [],
                                "default": SERVICE}],
        "widgets": widgets,
    }


# --- plan / apply ---------------------------------------------------------------------------------

def _existing(http: httpx.Client) -> dict[str, Any]:
    monitors = {m["name"]: m["id"] for m in http.get(
        "/api/v1/monitor", params={"monitor_tags": "rc1:754", "page_size": 100}).json()}
    dashboards = {d["title"]: d["id"]
                  for d in http.get("/api/v1/dashboard").json().get("dashboards", [])}
    tag_config = http.get(f"/api/v2/metrics/{METRIC}/tags").status_code == 200
    metric_seen = http.get(f"/api/v1/metrics/{METRIC}").status_code == 200
    return {"monitors": monitors, "dashboards": dashboards, "tag_config": tag_config,
            "metric_seen": metric_seen}


def _post(http: httpx.Client, path: str, payload: dict) -> dict:
    resp = http.post(path, json=payload)
    if resp.is_error:
        raise SystemExit(f"POST {path} failed {resp.status_code}: {resp.text[:400]}")
    return resp.json()


def run(cmd: str, http: httpx.Client | None = None) -> list[str]:
    """plan: report; apply: create what is missing. Returns report lines."""
    apply = cmd == "apply"
    lines: list[str] = []
    with (http or client()) as http:
        state = _existing(http)

        if state["tag_config"]:
            lines.append(f"  keep  tag configuration {METRIC}")
        elif not state["metric_seen"]:
            lines.append(f"  wait  tag configuration {METRIC}: no data yet "
                         "(send a point first, then apply again)")
        else:
            lines.append(f"create  tag configuration {METRIC} "
                         f"(percentiles, {len(METRIC_TAGS)} tags)")
            if apply:
                _post(http, f"/api/v2/metrics/{METRIC}/tags", metric_tags_payload())

        monitor_id = state["monitors"].get(MONITOR)
        if monitor_id:
            lines.append(f"  keep  monitor {MONITOR!r} ({monitor_id})")
        else:
            lines.append(f"create  monitor {MONITOR!r}")
            if apply:
                monitor_id = _post(http, "/api/v1/monitor", monitor_payload())["id"]
                lines.append(f"        -> id {monitor_id}")

        if DASHBOARD_TITLE in state["dashboards"]:
            lines.append(f"  keep  dashboard {DASHBOARD_TITLE!r} "
                         f"({state['dashboards'][DASHBOARD_TITLE]})")
        else:
            lines.append(f"create  dashboard {DASHBOARD_TITLE!r}")
            if apply:
                created = _post(http, "/api/v1/dashboard", dashboard_payload(monitor_id or 0))
                lines.append(f"        -> id {created['id']}")

    if apply:
        lines.append("next: add the ids to datadog/manifest.json (dashboards, monitors, and "
                     f"metrics: {METRIC}), `python -m kpi.datadog_sync pull`, then `diff` "
                     "until clean, before the PR merges.")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m kpi.order_intake_assets",
        description="Bootstrap the order-intake cost objects (RC1-754): plan shows what is "
                    "missing, apply creates it once, idempotent by name.",
    )
    ap.add_argument("cmd", choices=["plan", "apply"])
    args = ap.parse_args(argv)
    for line in run(args.cmd):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
