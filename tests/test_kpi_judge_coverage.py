"""Judge coverage (RC1-849), offline: Datadog is an httpx MockTransport."""

from __future__ import annotations

import json

import httpx
import pytest

from kpi import judge_coverage as jc

AT = 1_800_000_000
CHAT_INJECTION, HALLUCINATION, PR_INJECTION = jc.JUDGES
SKIPPED = {"status": "WARN", "error": {"message": "Span does not match the query filter"}}
PASS = {"assessment": "pass", "eval_metric_type": "categorical"}


def _span(evaluation=None, *, age=2 * jc.HOUR, tags=("env:production", "service:x"), **extra):
    return {
        "start_ns": str((AT - age) * 1_000_000_000),
        "tags": list(tags),
        "evaluation": evaluation or {},
        **extra,
    }


def _measure(spans, judge=CHAT_INJECTION):
    return jc.measure(spans, judge, *jc.window(AT))


def _http(handler) -> httpx.Client:
    return httpx.Client(base_url="https://dd.test", transport=httpx.MockTransport(handler))


def test_a_judge_that_skips_every_span_is_silent():
    # The RC1-849 failure: the evaluation is present on the span, as a WARN.
    coverage = _measure([_span({"prompt-injection-2": SKIPPED})] * 3)
    assert coverage == jc.Coverage(spans=3, verdicts=0)
    assert coverage.silent


def test_a_judge_that_never_ran_is_silent():
    assert _measure([_span()]).silent


def test_a_fail_verdict_is_still_a_verdict():
    assert not _measure([_span({"prompt-injection-2": {"assessment": "fail"}})]).silent


def test_another_judges_verdict_does_not_count():
    assert _measure([_span({"hallucination": PASS})]).silent


def test_no_traffic_is_not_silence():
    assert not _measure([]).silent


@pytest.mark.parametrize(
    "tags", [["service:x"], ["env:", "service:x"], ["env:test"], ["env:prod", "service:evals"]]
)
def test_test_runs_and_probes_are_not_traffic(tags):
    assert _measure([_span(tags=tags)]).spans == 0


def test_a_renamed_service_or_env_still_counts_as_traffic():
    assert _measure([_span(tags=["env:live", "service:renamed"])]).silent


def test_a_span_too_new_to_be_judged_is_left_out():
    assert _measure([_span(age=jc.HOUR // 2)]).spans == 0


def test_a_fit_card_call_is_exempt_for_the_hallucination_judge_only():
    card = _span(tool_definitions=[{"name": "render_fit_card"}])
    assert _measure([card], HALLUCINATION).spans == 0
    assert _measure([card], CHAT_INJECTION).spans == 1
    chat = _span(tool_definitions=[{"name": "schedule_meeting"}])
    assert _measure([chat], HALLUCINATION).spans == 1


def test_no_judge_selects_traffic_by_service():
    for judge in jc.JUDGES:
        assert {key for key, _ in judge.select} <= {"span_kind", "span_name"}


def test_fetch_follows_the_cursor():
    seen = []

    def handler(request):
        page = json.loads(request.content)["data"]["attributes"]["page"]
        seen.append(page.get("cursor"))
        after = None if page.get("cursor") else "next"
        return httpx.Response(
            200, json={"data": [{"attributes": _span()}], "meta": {"page": {"after": after}}}
        )

    with _http(handler) as http:
        assert len(jc.fetch_spans(http, PR_INJECTION, 0, AT)) == 2
    assert seen == [None, "next"]


def test_an_endless_result_raises_instead_of_truncating(monkeypatch):
    monkeypatch.setattr(jc, "MAX_PAGES", 2)
    body = {"data": [{"attributes": _span()}], "meta": {"page": {"after": "more"}}}
    with _http(lambda r: httpx.Response(200, json=body)) as http, pytest.raises(RuntimeError):
        jc.fetch_spans(http, PR_INJECTION, 0, AT)


def test_an_unreadable_judge_gets_no_point_and_fails_the_run(capsys):
    def handler(request):
        search = json.loads(request.content)["data"]["attributes"]["filter"]
        if search["ml_app"] == "pr-review-agent":
            return httpx.Response(500)
        return httpx.Response(200, json={"data": [{"attributes": _span()}]})

    with _http(handler) as http:
        series, complete = jc.check(http, at=AT)
    assert not complete
    assert len(series) == 6
    assert not any("ml_app:pr-review-agent" in s["tags"] for s in series)
    assert "prompt-injection not read::HTTP 500" in capsys.readouterr().out


def test_series_carry_both_counts_and_the_flag():
    series = jc.series_for(PR_INJECTION, jc.Coverage(4, 0), at=AT)
    values = {s["metric"]: s["points"][0]["value"] for s in series}
    assert values == {
        "judge_coverage.span": 4.0,
        "judge_coverage.verdict": 0.0,
        "judge_coverage.silent": 1.0,
    }
    assert series[0]["tags"] == ["ml_app:pr-review-agent", "evaluation:prompt-injection"]


def test_monitor_names_the_judge_and_is_created_once():
    payload = jc.monitor_payload()
    assert jc.SILENT_METRIC in payload["query"]
    assert "{{evaluation.name}}" in payload["name"]
    assert "filter with the tags on a current span" in payload["message"]

    def handler(request):
        assert request.method == "GET"
        return httpx.Response(200, json=[{"id": 7, "name": jc.MONITOR}])

    with _http(handler) as http:
        assert jc.create_monitor(http) == "keep monitor 7"
