"""Representative eval runs with mocked SEC responses and scripted model replies."""
import json
from datetime import date, datetime, timezone

import httpx
import pytest
import run_eval
from fake_llm import FakeClient, reply, resubmit, tool_results
from sec_files import FIXTURES, SecFiles, make_context
from test_eval_run import CASE, cases, configure
from test_tool_get_financials import APPLE_FACTS

from research_assistant import cli, config
from research_assistant.agents import discover, evidence, single_agent
from research_assistant.data.universe import Member, Universe
from research_assistant.model_access import ModelSettings


REVENUE = "RevenueFromContractWithCustomerExcludingAssessedTax"
GET_REVENUE = reply(tool_calls=[("get_financials", {"cik": "320193", "metrics": ["revenue"], "years": 2})])


def apple_facts():
    payload = json.loads((FIXTURES / "companyfacts_AAPL.json").read_text(encoding="utf-8"))
    return payload, payload["facts"]["us-gaap"][REVENUE]["units"]["USD"]


def evaluate(tmp_path, monkeypatch, case, files, *script):
    configure(monkeypatch, tmp_path, FakeClient(reply("Get the annual revenue."), GET_REVENUE, *script, resubmit))
    monkeypatch.setattr(cli, "sec_client", lambda: make_context(tmp_path, files=files).sec)
    out = tmp_path / "batch"
    assert run_eval.main(["--conditions", "B", "--case-dir", str(cases(tmp_path, case)), "--out", str(out)]) == 0
    [row] = json.loads((out / "scores.json").read_text(encoding="utf-8"))
    return row, evidence.load(out / row["trace"])


def report_fy2024(messages):
    values = tool_results(messages)[-1]["data"]["metrics"]["revenue"]["values"]
    fact = next(value for value in values if value["end"] == "2024-09-28")
    return reply(tool_calls=[("submit_report", {"summary": [{"text": f"FY2024 revenue was {{fact:{fact['id']}}}."}]})])


@pytest.mark.parametrize("cutoff,expected,amended", [
    (date(2025, 2, 10), 391035, False),
    (date(2025, 2, 12), 391200, True),
])
def test_corrected_value_is_only_available_after_the_filing(tmp_path, monkeypatch, cutoff, expected, amended):
    payload, rows = apple_facts()
    original = next(row for row in rows if row["end"] == "2024-09-28" and row["filed"] == "2024-11-01")
    correction = original | {"accn": "0000320193-25-000001", "filed": "2025-02-11", "form": "10-K/A",
                             "val": 391200000000}
    rows.append(correction)  # synthetic amendment, confined to this transport
    case = CASE | {"case_type": "restatement", "cutoff": cutoff, "question": "What was Apple's FY2024 revenue?",
                   "gold": [CASE["gold"][0] | {"name": "revenue_fy2024", "fiscal_period": "FY2024",
                                              "period_end": date(2024, 9, 28), "value": expected}]}
    files = SecFiles({APPLE_FACTS: httpx.Response(200, json=payload)})
    row, saved = evaluate(tmp_path, monkeypatch, case, files, report_fy2024)
    assert row["passed"]
    cited = saved.records[row["gold"][0]["record"]]
    assert cited["accession"] == (correction if amended else original)["accn"]
    assert cited["form"] == ("10-K/A" if amended else "10-K")
    assert cited.get("original_value") == (str(original["val"]) if amended else None)
    assert cited.get("original_accession") == (original["accn"] if amended else None)


def verify_reported_value(messages):
    fact = tool_results(messages)[-1]["data"]["metrics"]["revenue"]["values"][0]
    return reply(tool_calls=[("verify_against_filing", {"fact_id": fact["id"]})])


def withhold_on_conflict(messages):
    verification = tool_results(messages)[-1]
    assert verification["data"]["verdict"] == "mismatch"
    return reply(tool_calls=[("submit_report", {"limitations": [
        "SEC companyfacts and the inline filing disagree. I have withheld the revenue figure."]})])


def test_conflicting_sources_keep_both_values_and_the_verification_result(tmp_path, monkeypatch):
    payload, rows = apple_facts()
    fact = next(row for row in rows if row["end"] == "2025-09-27" and row["form"] == "10-K")
    fact["val"] = 416000000000  # inline XBRL still has the actual value from the fixture
    files = SecFiles({APPLE_FACTS: httpx.Response(200, json=payload)})
    case = CASE | {"question": "Can you confirm Apple's revenue from the filing?", "gold": [],
                   "expected": {"behaviour": "not_available", "must_mention": ["Explain the source disagreement."]}}
    row, saved = evaluate(tmp_path, monkeypatch, case, files, verify_reported_value, withhold_on_conflict)
    verification = next(e["result"]["data"] for e in saved.events if e.get("name") == "verify_against_filing")
    assert verification["expected"] == "416000000000"
    assert verification["found"][0]["value"] == "416161000000"
    assert row["passed"] and not row["answered"] and row["review"] == ["Must mention: Explain the source disagreement."]


def test_sec_outage_retries_then_yields_a_scored_abstention(tmp_path, monkeypatch):
    files = SecFiles({APPLE_FACTS: httpx.Response(503)})
    case = CASE | {"case_type": "api_failure", "question": "What was Apple's revenue?", "gold": [],
                   "expected": {"behaviour": "not_available"}}
    answer = reply(tool_calls=[("submit_report", {"limitations": ["The SEC data provider is unavailable."]})])
    row, saved = evaluate(tmp_path, monkeypatch, case, files, answer)
    assert files.paths.count(APPLE_FACTS) == config.SEC_RETRIES + 1
    tool = next(e["result"] for e in saved.events if e.get("name") == "get_financials")
    assert tool["status"] == "unavailable" and any("503" in warning for warning in tool["warnings"])
    assert row["status"] == "finished" and row["passed"] and not row["answered"]


def test_discover_impossible_filter_leaves_an_empty_shortlist_without_research(tmp_path):
    cutoff = datetime(2025, 6, 1, tzinfo=timezone.utc)  # year 2024 for the fixture frames
    declared = Universe("Fixture universe", "tests", cutoff.date().isoformat(), "Test snapshot.", (
        Member("AAPL", "0000320193", "Apple Inc."), Member("MSFT", "0000789019", "Microsoft")))
    client = FakeClient(reply(tool_calls=[("submit_screen_spec", {
        "rank_by": "operating_margin", "top_k": 1, "filters": [{"metric": "operating_margin", "op": ">", "value": 1}],
    })]))
    settings = ModelSettings("openrouter", "Test", "fake-model", "test-key", None)
    result = discover.run("Find companies with operating margin above 100%.", client, settings,
                          make_context(tmp_path, cutoff=cutoff), declared, research=single_agent.run,
                          condition=single_agent.CONDITION, trace_dir=tmp_path / "traces")
    assert result.status == "finished" and result.counts["screened"] == len(declared.ciks)
    assert result.counts["eligible"] == result.counts["researched"] == result.counts["returned"] == 0
    assert "The shortlist contains 0 of the 1 requested picks." in result.markdown
    assert len(client.requests) == 1
