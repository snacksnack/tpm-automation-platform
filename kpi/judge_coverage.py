"""Is each Datadog judge still scoring the traffic it exists to score? (RC1-849)

Both prompt-injection judges skipped every span for at least 15 days, because
their filters named `service` values the traces no longer carried. A skipped
span gets status WARN and no assessment, and monitor 322028416 reads only
assessments, so a dead judge and a quiet day looked the same: green.

This reads the spans themselves. For each judge it counts the production spans
the judge should score, and how many of them carry an assessment from it. Spans
and no assessments means the judge is silent. No spans is a quiet day, not a
failure. One monitor query cannot compare those two counts, so the result is a
daily gauge and the monitor (`MONITOR`) alerts on the gauge.

Two rules keep the check from failing the way the judges did:

- **Traffic is never selected by `service`, nor by a judge's own filter.** A
  rename would zero both sides and hide the failure. It is selected by
  `ml_app`, then what should not count is taken out in Python.
- **The window is 48 hours and ends an hour ago.** A verdict lands a few
  minutes after its span; the hour keeps an unjudged new span out. 48 hours
  lets a late or missed cron run (GitHub's are) leave no gap.

What it cannot see: a renamed `ml_app`, or a renamed `pr_review` span, reads as
no traffic. The traffic gauge is shipped so that shows up on a graph.

    python -m kpi.judge_coverage              # check, post the gauges
    python -m kpi.judge_coverage --dry-run    # check, post nothing
    python -m kpi.judge_coverage --replay 15  # the verdict on each past day
    python -m kpi.judge_coverage --create-monitor  # once; idempotent by name

Env: `DD_API_KEY` and `DD_APP_KEY`, `DD_SITE` optional.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from kpi.copilot_assets import ALERT_HANDLE
from kpi.datadog import GAUGE, ship
from kpi.datadog_sync import client

SEARCH_PATH = "/api/v2/llm-obs/v1/spans/events/search"
PAGE_SIZE = 200
#: Far above real traffic (under 200 spans in 15 days). Reaching it raises: a
#: truncated read could drop exactly the spans that were judged.
MAX_PAGES = 50

HOUR = 3600
DAY = 24 * HOUR
WINDOW = 2 * DAY
SETTLE = HOUR

SPAN_METRIC = "judge_coverage.span"
VERDICT_METRIC = "judge_coverage.verdict"
SILENT_METRIC = "judge_coverage.silent"

#: A span with no `env`, or one of these, came from a laptop or a test run.
#: Listed as what to drop, not what to keep, so a renamed production env still
#: counts as traffic.
NON_PRODUCTION_ENVS = frozenset({"", "test", "ci", "dev", "development", "local"})
#: agent-evals probe spans.
PROBE_SERVICE = "service:evals"
#: The role-fit call answers from a job description, with no question to check
#: against the resume, so the hallucination judge skips it by design.
FIT_CARD_TOOL = "render_fit_card"


def _is_fit_card(span: dict) -> bool:
    return any(t.get("name") == FIT_CARD_TOOL for t in span.get("tool_definitions") or [])


def _never(span: dict) -> bool:
    return False


@dataclass(frozen=True)
class Judge:
    evaluation: str
    ml_app: str
    #: The rest of the span search filter: which of the app's spans it scores.
    select: tuple[tuple[str, str], ...]
    #: Spans the judge skips on purpose.
    exempt: Callable[[dict], bool] = _never


JUDGES = (
    Judge("prompt-injection-2", "hihelloreid-chat", (("span_kind", "llm"),)),
    Judge("hallucination", "hihelloreid-chat", (("span_kind", "llm"),), _is_fit_card),
    Judge("prompt-injection", "pr-review-agent", (("span_name", "pr_review"),)),
)


@dataclass(frozen=True)
class Coverage:
    spans: int
    verdicts: int

    @property
    def silent(self) -> bool:
        return self.spans > 0 and self.verdicts == 0


def _iso(at: int) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_spans(http: httpx.Client, judge: Judge, start: int, end: int) -> list[dict]:
    """The attributes of every span the judge's app sent in [start, end)."""
    search = {"ml_app": judge.ml_app, **dict(judge.select), "from": _iso(start), "to": _iso(end)}
    spans: list[dict] = []
    page: dict[str, Any] = {"limit": PAGE_SIZE}
    for _ in range(MAX_PAGES):
        body = {"data": {"type": "spans", "attributes": {"filter": search, "page": page}}}
        resp = http.post(SEARCH_PATH, json=body)
        resp.raise_for_status()
        doc = resp.json()
        spans.extend(row["attributes"] for row in doc["data"])
        after = ((doc.get("meta") or {}).get("page") or {}).get("after")
        if not after or not doc["data"]:
            return spans
        page = {"limit": PAGE_SIZE, "cursor": after}
    raise RuntimeError(f"more than {MAX_PAGES * PAGE_SIZE} spans; narrow the window")


def is_traffic(span: dict, judge: Judge) -> bool:
    """Should this judge have scored this span?"""
    tags = span.get("tags") or []
    env = next((t.partition(":")[2] for t in tags if t.startswith("env:")), "")
    return (
        env not in NON_PRODUCTION_ENVS and PROBE_SERVICE not in tags and not judge.exempt(span)
    )


def has_verdict(span: dict, judge: Judge) -> bool:
    """A skipped span carries the evaluation too, as status WARN with no assessment."""
    result = (span.get("evaluation") or {}).get(judge.evaluation) or {}
    return bool(result.get("assessment"))


def measure(spans: list[dict], judge: Judge, start: int, end: int) -> Coverage:
    traffic = [
        s
        for s in spans
        if start <= int(s["start_ns"]) // 1_000_000_000 < end and is_traffic(s, judge)
    ]
    return Coverage(len(traffic), sum(has_verdict(s, judge) for s in traffic))


def window(at: int) -> tuple[int, int]:
    end = at - SETTLE
    return end - WINDOW, end


def series_for(judge: Judge, coverage: Coverage, *, at: int) -> list[dict]:
    values = {
        SPAN_METRIC: coverage.spans,
        VERDICT_METRIC: coverage.verdicts,
        SILENT_METRIC: int(coverage.silent),
    }
    return [
        {
            "metric": metric,
            "type": GAUGE,
            "points": [{"timestamp": at, "value": float(value)}],
            "tags": [f"ml_app:{judge.ml_app}", f"evaluation:{judge.evaluation}"],
        }
        for metric, value in values.items()
    ]


def describe(judge: Judge, coverage: Coverage) -> str:
    state = "SILENT" if coverage.silent else "ok" if coverage.spans else "no traffic"
    return (
        f"{judge.ml_app:17s} {judge.evaluation:19s} {state:11s} "
        f"spans {coverage.spans:4d}  verdicts {coverage.verdicts:4d}"
    )


def check(http: httpx.Client, *, at: int) -> tuple[list[dict], bool]:
    """(series, every judge was read). A judge that could not be read gets no
    point, never a zero, and must not cost the others theirs."""
    start, end = window(at)
    series: list[dict] = []
    complete = True
    for judge in JUDGES:
        try:
            coverage = measure(fetch_spans(http, judge, start, end), judge, start, end)
        except (httpx.HTTPError, RuntimeError) as e:
            why = f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else e
            print(f"::error title=Judge coverage: {judge.evaluation} not read::{why}")
            complete = False
            continue
        print(describe(judge, coverage))
        series.extend(series_for(judge, coverage, at=at))
    return series, complete


def replay(http: httpx.Client, days: int, *, at: int) -> None:
    """What the check would have said at this time on each past day."""
    for judge in JUDGES:
        spans = fetch_spans(http, judge, window(at - days * DAY)[0], window(at)[1])
        for ago in range(days, -1, -1):
            start, end = window(at - ago * DAY)
            print(_iso(at - ago * DAY)[:10], describe(judge, measure(spans, judge, start, end)))


# --- the monitor -----------------------------------------------------------------------------

MONITOR = "LLM Obs judge silent — {{ml_app.name}} / {{evaluation.name}}"
MONITOR_TAG = "rc1:849"


def monitor_payload() -> dict[str, Any]:
    return {
        "name": MONITOR,
        "type": "query alert",
        "query": f"max(last_1h):max:{SILENT_METRIC}{{*}} by {{ml_app,evaluation}} >= 1",
        "message": (
            "{{#is_alert}}The **{{evaluation.name}}** judge scored none of "
            "**{{ml_app.name}}**'s production spans in the last 48 hours, though there were "
            "some. It is probably skipping them.\n\n"
            "Compare the judge's filter with the tags on a current span: LLM Observability → "
            "Evaluations → {{evaluation.name}} → filter, against a recent {{ml_app.name}} trace. "
            "A renamed `service` or `env` is the likeliest cause. If the filter matches, open "
            "the evaluation on that span and read its error (the judge's Anthropic key or "
            "credit).\n\n"
            "Until it is fixed, nothing is checking this app for what the judge "
            "detects.{{/is_alert}}\n"
            "{{#is_no_data}}The daily judge check has not reported for 36 hours: read the "
            "`Judge coverage` workflow in tpm-automation-platform.{{/is_no_data}}\n"
            "{{#is_recovery}}The {{evaluation.name}} judge is scoring {{ml_app.name}} "
            "again.{{/is_recovery}}\n\n"
            "Source: `python -m kpi.judge_coverage`, daily. To confirm a fix without waiting, "
            "run the workflow by hand an hour after new traffic.\n\n"
            f"{ALERT_HANDLE}\n@webhook-incident-summarizer"
        ),
        "tags": [MONITOR_TAG, "fleet:llm-obs", "generated:manual", "service:agent-fleet"],
        "priority": 3,
        "options": {
            "thresholds": {"critical": 1},
            "include_tags": False,
            "notify_audit": False,
            "notify_no_data": True,
            "no_data_timeframe": 2160,
            "renotify_interval": 0,
            "require_full_window": False,
        },
    }


def create_monitor(http: httpx.Client) -> str:
    """Create it once. Afterwards `datadog/monitors/` is the record (RC1-715)."""
    resp = http.get("/api/v1/monitor", params={"monitor_tags": MONITOR_TAG, "page_size": 100})
    resp.raise_for_status()
    for monitor in resp.json():
        if monitor["name"] == MONITOR:
            return f"keep monitor {monitor['id']}"
    resp = http.post("/api/v1/monitor", json=monitor_payload())
    resp.raise_for_status()
    return f"created monitor {resp.json()['id']}: add it to datadog/manifest.json, then pull"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m kpi.judge_coverage",
        description="Check that each Datadog judge scores its app's traffic (RC1-849).",
    )
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="check; do not post the gauges")
    mode.add_argument("--replay", type=int, metavar="DAYS", help="the verdict on each past day")
    mode.add_argument("--create-monitor", action="store_true", help="create the monitor, once")
    args = ap.parse_args(argv)

    at = int(time.time())
    with client() as http:
        if args.create_monitor:
            print(create_monitor(http))
            return 0
        if args.replay is not None:
            replay(http, args.replay, at=at)
            return 0
        series, complete = check(http, at=at)

    if args.dry_run:
        print(f"dry run: {len(series)} series not sent")
    elif series:
        ship(series, api_key=os.environ["DD_API_KEY"])
        print(f"shipped {len(series)} series to Datadog")
    return 0 if complete else 1


if __name__ == "__main__":
    sys.exit(main())
