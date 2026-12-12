"""The order-intake cost objects (RC1-754), offline, no network.

What is worth pinning:

- **The monitor is a per-intake defect alarm.** It reads `max` of the
  distribution for reference-size production intakes only, so neither volume
  nor a dry-run replay can trip it, and silence never alerts.
- **No cost widget lets Datadog autoscale.** The nanodollar metadata on
  `ml_obs.span.llm.total.cost` converts twice otherwise (RC1-405), and the one
  query that reads it divides by 1e9 itself.
- **The tag configuration keeps bounded tags only.** `case_id` and `version`
  would be unbounded custom-metric series.
- **plan reads, apply creates once,** and a tag configuration waits for data.
"""

from __future__ import annotations

import json

import httpx

from kpi import datadog_sync
from kpi import order_intake_assets as oi


def test_monitor_alarms_on_one_reference_intake_over_the_ceiling_in_production_only():
    p = oi.monitor_payload()
    assert p["query"] == (
        "max(last_5m):max:order_intake.intake.cost_usd"
        "{size_band:reference,env:prod,service:order-intake-desk} > 0.25"
    )
    assert p["options"]["thresholds"] == {"critical": 0.25}
    assert p["options"]["notify_no_data"] is False
    assert "guard defect, not a busy day" in p["message"]
    assert "rc1:754" in p["tags"]


def _cost_formulas(widget: dict) -> list[dict]:
    d = widget["definition"]
    return [f for r in d.get("requests", []) for f in r.get("formulas", []) if "number_format" in f]


def test_every_cost_widget_pins_the_unit_and_never_autoscales():
    dash = oi.dashboard_payload(123)
    pinned = 0
    for w in dash["widgets"]:
        d = w["definition"]
        if d["type"] == "query_value":
            assert d["autoscale"] is False, d["title"]
        for f in _cost_formulas(w):
            assert f["number_format"] == {"unit": {"type": "custom_unit_label", "label": "$"}}
            pinned += 1
    assert pinned >= 10
    queries = [q["query"] for w in dash["widgets"] for r in w["definition"].get("requests", [])
               for q in r.get("queries", [])]
    assert sum("ml_obs.span.llm.total.cost" in q for q in queries) == 1
    nanodollar = next(
        f for w in dash["widgets"] for f in _cost_formulas(w)
        if "1000000000" in f["formula"]
    )
    assert nanodollar["formula"] == "q / 1000000000"


def test_dashboard_reads_the_emitted_names_and_links_the_monitor():
    text = json.dumps(oi.dashboard_payload(4242))
    for name in (oi.METRIC, oi.ORDER_SPEND, oi.ORDER_COUNT, oi.ORDER_COST, "ml_app:order-intake"):
        assert name in text
    assert '"id:4242"' in text
    assert "size_band:reference" in text and "case_id" not in text


def test_tag_configuration_is_bounded_and_switches_on_percentiles():
    attrs = oi.metric_tags_payload()["data"]["attributes"]
    assert attrs["include_percentiles"] is True and attrs["metric_type"] == "distribution"
    assert not {"case_id", "version", "dataset_epoch"} & set(attrs["tags"])


def _account(*, seen: bool, configured: bool, monitors=(), dashboards=()):
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        path = request.url.path
        if request.method == "POST":
            return httpx.Response(200, json={"id": 99})
        if path == "/api/v1/monitor":
            return httpx.Response(200, json=[{"name": n, "id": 7} for n in monitors])
        if path == "/api/v1/dashboard":
            return httpx.Response(200, json={"dashboards": [{"title": t, "id": "abc"}
                                                            for t in dashboards]})
        if path.endswith("/tags"):
            return httpx.Response(200 if configured else 404, json={})
        if path.startswith("/api/v1/metrics/"):
            return httpx.Response(200 if seen else 404, json={})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.test")
    return http, calls


def test_plan_never_writes():
    http, calls = _account(seen=True, configured=False)
    lines = oi.run("plan", http)
    assert not [c for c in calls if c[0] != "GET"]
    assert any(line.startswith("create  monitor") for line in lines)


def test_apply_waits_for_data_before_configuring_the_metric():
    http, calls = _account(seen=False, configured=False)
    lines = oi.run("apply", http)
    assert any(line.startswith("  wait  tag configuration") for line in lines)
    posts = [p for m, p in calls if m == "POST"]
    assert posts == ["/api/v1/monitor", "/api/v1/dashboard"]


def test_apply_on_a_full_account_creates_nothing():
    http, calls = _account(seen=True, configured=True, monitors=[oi.MONITOR],
                           dashboards=[oi.DASHBOARD_TITLE])
    oi.run("apply", http)
    assert [c for c in calls if c[0] != "GET"] == []


# --- datadog_sync's metrics kind (RC1-754, Q3) ------------------------------------------------

def test_metrics_kind_strips_timestamps_and_patches_without_the_metric_type():
    doc = {"type": "manage_tags", "id": oi.METRIC, "attributes": {
        "tags": ["env"], "include_percentiles": True, "metric_type": "distribution",
        "created_at": "x", "modified_at": "y"}}
    out = datadog_sync.normalize("metrics", doc)
    assert set(out["attributes"]) == {"tags", "include_percentiles", "metric_type"}

    sent: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(method=request.method, url=str(request.url), body=json.loads(request.content))
        return httpx.Response(200, json={})

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.datadoghq.com")
    datadog_sync.put(http, "metrics", oi.METRIC, out)
    assert sent["method"] == "PATCH"
    assert sent["url"].endswith(f"/api/v2/metrics/{oi.METRIC}/tags")
    assert sent["body"] == {"data": {"type": "manage_tags", "id": oi.METRIC, "attributes": {
        "tags": ["env"], "include_percentiles": True}}}


def test_metrics_kind_unwraps_the_envelope_on_fetch():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"type": "manage_tags", "id": oi.METRIC,
                                                  "attributes": {"tags": [], "created_at": "x"}}})

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.datadoghq.com")
    assert datadog_sync.fetch(http, "metrics", oi.METRIC) == {
        "type": "manage_tags", "id": oi.METRIC, "attributes": {"tags": []}}


def test_every_sum_of_a_distribution_counts_rather_than_averages():
    """`sum:` on a distribution without `.as_count()` averages over the rollup interval: the first
    reconciliation read $0.71 for $1.59 sent (RC1-754)."""
    dash = oi.dashboard_payload(1)
    queries = [q["query"] for w in dash["widgets"] for r in w["definition"].get("requests", [])
               for q in r.get("queries", [])]
    sums = [q for q in queries if q.startswith("sum:")]
    assert sums and all(q.endswith(".as_count()") or "/ 1000000000" in q for q in sums)
