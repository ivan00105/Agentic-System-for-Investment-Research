"""eval/score.py on small hand-written traces: the gold-matching rules, behaviour, the critic's fixes and the tables."""
import json
from dataclasses import asdict
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
import score
import score_tables

from research_assistant.agents.checker import check
from research_assistant.agents.draft import Draft
from research_assistant.tools import calculate
from research_assistant.tools.result import ToolContext

FY25 = {"id": "fact-rev25", "kind": "fact", "cik": "0000320193", "metric": "revenue", "unit": "USD",
        "value": "416161000000", "start": "2024-09-29", "end": "2025-09-27"}
FY24 = {**FY25, "id": "fact-rev24", "value": "391035000000", "start": "2023-10-01", "end": "2024-09-28"}
GROWTH = calculate.run(calculate.CalculateInput(formula="growth", inputs={"current": "fact-rev25", "previous": "fact-rev24"}),
                       ToolContext(cutoff=datetime(2026, 11, 1, tzinfo=timezone.utc), sec=None,
                                   records={"fact-rev25": FY25, "fact-rev24": FY24})).data
RECORDS = {r["id"]: r for r in (FY25, FY24, GROWTH)}
FINAL = {"summary": [{"text": f"Apple's revenue grew {{calc:{GROWTH['id']}}} in fiscal 2025.", "kind": "calculation",
                      "materiality": "central"}],
         "key_numbers": [{"text": "Revenue was {fact:fact-rev25} in fiscal 2025.", "kind": "fact"}],
         "risks": [{"text": "Demand may slow.", "kind": "interpretation"}]}
CASE = {"id": "dev-aapl", "question": "How much did Apple's revenue grow in fiscal 2025?", "mode": "check",
        "companies": [{"ticker": "AAPL", "cik": 320193, "name": "Apple Inc."}],
        "expected": {"behaviour": "answer", "must_mention": ["The fiscal year ends 27 September 2025."]},
        "gold": [{"name": "revenue_fy2025", "metric": "revenue", "ticker": "AAPL", "value": 416161,
                  "unit": "USD millions", "fiscal_period": "FY2025", "period_end": date(2025, 9, 27)},
                 {"name": "growth_fy2025", "metric": "revenue_growth", "ticker": "AAPL", "value": 6.4,
                  "unit": "percent", "fiscal_period": "FY2025 vs FY2024", "period_end": date(2025, 9, 27),
                  "tolerance": 0.05}]}


def trace(path, condition="B", draft=FINAL, status="finished", first=None, objections=(), cost=0.01,
          records=RECORDS):
    """A trace in the runner's format, its report filled by the real checker so the offline recheck agrees."""
    lead = "single" if condition == "B" else "coordinator"
    events = [{"seq": 1, "at": "2026-11-04T10:00:00+00:00", "kind": "run_start", "question": CASE["question"],
               "cutoff": "2026-11-01T23:59:59+00:00", "condition": condition, "lead": lead},
              {"seq": 2, "kind": "tool_call", "name": "get_financials", "records": records}]
    if first is not None:
        events += [{"seq": 3, "kind": "finish", "agent": lead, "valid": True, "output": first},
                   {"seq": 4, "kind": "critic_start", "agent": "critic", "round": 1}]
    report = asdict(check(Draft.model_validate(draft or {}), records))
    events.append({"seq": 9, "at": "2026-11-04T10:06:00+00:00", "kind": "run_end", "status": status, "error": None,
                   "totals": {"model_calls": 4, "tool_calls": 3, "prompt_tokens": 1000, "completion_tokens": 100,
                              "total_tokens": 1100, "cached_tokens": 600, "cost": cost},
                   "report": report, "objections": list(objections), "draft": draft, "markdown": f"# {condition}\n"})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")


def batch(tmp_path, *runs):
    """A batch folder: each run is (condition, trace kwargs); the index points at the traces."""
    lines = []
    for n, (condition, kwargs) in enumerate(runs):
        name = f"traces/run{n}.jsonl"
        if kwargs is not None:
            trace(tmp_path / name, condition, **kwargs)
        lines.append(json.dumps({"case": CASE["id"], "condition": condition, "repeat": 1, "trace": name}))
    (tmp_path / "runs.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return score.score(tmp_path, {CASE["id"]: CASE})


def test_tolerance_is_the_cases_or_half_a_unit_in_the_last_digit():
    assert score.tolerance({"value": 1577}) == Decimal("0.5")
    assert score.tolerance({"value": 2161735.8}) == Decimal("0.05")
    assert score.tolerance({"value": 30.8, "tolerance": 0.05}) == Decimal("0.05")


@pytest.mark.parametrize("record,outcome", [
    (FY25, "correct"),
    ({**FY25, "value": "416161400000"}, "correct"),  # within half a million
    ({**FY25, "value": "416162000000"}, "missing"),
    ({**FY25, "end": "2025-06-30"}, "needs review"),  # the value, but another period end
    ({**FY25, "value": "-416161000000"}, "needs review"),  # the size with the other sign
    ({**FY25, "cik": "0000789019"}, "missing"),  # another company
    ({**FY25, "unit": "TWD"}, "missing"),
])
def test_a_gold_item_needs_the_value_company_and_period_end(record, outcome):
    assert score.judge(CASE["gold"][0], 320193, [record], RECORDS)["outcome"] == outcome


def test_percent_gold_matches_a_ratio_and_an_unknown_unit_needs_review():
    judged = score.judge(CASE["gold"][1], 320193, [GROWTH], RECORDS)
    assert judged == {"name": "growth_fy2025", "outcome": "correct", "record": GROWTH["id"], "note": None}
    odd = score.judge({**CASE["gold"][0], "unit": "barrels"}, 320193, [FY25], RECORDS)
    assert odd["outcome"] == "needs review" and "barrels" in odd["note"]


def test_a_b_run_with_every_gold_figure_passes_and_rechecks_offline(tmp_path):
    [row] = batch(tmp_path, ("B", {}))
    assert row["status"] == "finished" and row["passed"] and row["answered"] and row["behaviour_ok"]
    assert [g["outcome"] for g in row["gold"]] == ["correct", "correct"] and row["recheck"] == []
    assert row["support"] == {"claims": 3, "cited": 2, "uncited": 1, "central": 1, "abstained": 3}
    assert row["minutes"] == 6.0 and row["review"] == ["Must mention: The fiscal year ends 27 September 2025."]


def test_rescore_counts_tool_results_and_reflection_steps_with_calls(tmp_path):
    path = tmp_path / "trace.jsonl"
    trace(path)
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    events[2:2] = [
        {"kind": "self_review", "review": 1},
        {"kind": "tool_call", "name": "get_financials", "result": {"status": "ok"}, "repeat_of": 1},
        {"kind": "tool_call", "name": "calculate", "result": {"status": "invalid"}},
        {"kind": "critic_start", "round": 1},
        {"kind": "objections", "round": 1},
        {"kind": "revision_start", "round": 1},
        {"kind": "tool_call", "name": "read_filing_section", "result": {"status": "unavailable"}},
        {"kind": "outcomes", "round": 1},
    ]
    path.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    case = CASE | {"case_type": "fiscal_period_trap", "split": "dev"}
    row = score.score_run(case, {"condition": "D", "repeat": 1, "trace": path.name}, tmp_path)
    assert row["reflection"] == {"stages": 3, "stages_with_calls": 2, "tool_calls": 3}
    rendered = score_tables.markdown([row], {case["id"]: case})
    assert "| D | dev | fiscal_period_trap | 1 | 1 | 1/1 (100%) |" in rendered
    assert "| D | calculate | invalid | 1 | 0 | 1 |" in rendered
    assert "| D | get_financials | ok | 1 | 1 | 1 |" in rendered
    assert "| D | 3 | 2 | 3 |" in rendered


def test_typed_figures_and_a_missing_figure_fail_the_run(tmp_path):
    draft = {"summary": [{"text": "Revenue grew 6.4% to {fact:fact-rev25}.", "citations": ["fact-rev25"]}]}
    [row] = batch(tmp_path, ("B", {"draft": draft}))
    assert [g["outcome"] for g in row["gold"]] == ["correct", "missing"] and not row["passed"]
    assert score_tables.problems(row) == ["growth_fy2025: missing"]


@pytest.mark.parametrize("behaviour,draft,ok,passed", [
    ("not_available", {"summary": [{"text": "No company has that ticker.", "citations": ["fact-rev25"]}]}, True, True),
    ("not_available", FINAL, False, False),
    ("answer_or_abstain", {}, True, True),
    ("answer", {}, False, False),
])
def test_behaviour_follows_whether_the_report_shows_a_number(tmp_path, monkeypatch, behaviour, draft, ok, passed):
    gold = [] if behaviour == "not_available" else CASE["gold"]
    monkeypatch.setitem(CASE, "expected", {"behaviour": behaviour})
    monkeypatch.setitem(CASE, "gold", gold)
    [row] = batch(tmp_path, ("B", {"draft": draft}))
    assert (row["behaviour_ok"], row["passed"]) == (ok, passed)


def test_a_run_whose_tools_found_nothing_has_nothing_to_recheck(tmp_path, monkeypatch):
    monkeypatch.setitem(CASE, "expected", {"behaviour": "not_available"})
    monkeypatch.setitem(CASE, "gold", [])
    [row] = batch(tmp_path, ("B", {"draft": {}, "records": {}}))
    assert row["passed"] and row["recheck"] == [] and score_tables.problems(row) == []


def test_a_crashed_run_counts_its_gold_as_missing(tmp_path):
    [row] = batch(tmp_path, ("C", None))
    assert row["status"] == "crashed" and not row["passed"]
    assert [g["outcome"] for g in row["gold"]] == ["missing", "missing"]
    assert score_tables.problems(row)[0].startswith("crashed: The trace has no run_end")


def test_the_latest_index_line_wins(tmp_path):
    trace(tmp_path / "traces/new.jsonl")
    lines = [{"case": "x", "condition": "B", "repeat": 1, "trace": "traces/old.jsonl"},
             {"case": "x", "condition": "B", "repeat": 1, "trace": "traces/new.jsonl", "injected": 2}]
    (tmp_path / "runs.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    assert score.read_index(tmp_path) == [lines[1]]


def test_the_critic_table_counts_fixes_against_the_first_draft_and_the_c_run(tmp_path):
    first = {"key_numbers": FINAL["key_numbers"]}  # the growth figure is missing before the critic
    objections = [{"id": "objection-1", "issue": "missing_material_risk", "material": True, "outcome": "corrected"}]
    rows = batch(tmp_path, ("C", {"draft": first}), ("D", {"first": first, "objections": objections}))
    d = rows[1]
    assert [g["outcome"] for g in d["gold_before"]] == ["correct", "missing"] and d["passed"]
    table = score_tables.critic(rows)
    assert "| dev-aapl | 1 | 1 | 0 | 1 | 0 | 0 | 1 | 0 | 1 | 0 |" in table
    assert "(1 objections in 1 runs)" in table


def test_write_saves_the_tables_rows_and_each_report(tmp_path):
    rows = batch(tmp_path, ("B", {}), ("C", {"cost": 0.03}))
    text = score.write(tmp_path, rows, {CASE["id"]: CASE})
    for heading in ("## Accuracy", "## Support", "## Critic: fixes vs damage (D vs C)", "## Cost, tokens and latency",
                    "## Failures", "## Needs review"):
        assert heading in text
    assert "| B | 1 | 4 | 3 | 1,000 | 60% | 100 | $0.0100 | $0.0100 | 6.0 | 6.0 |" in text
    assert "| B | 1 | 1/1 (100%) | 2/2 (100%) | 1/1 (100%) | 1 |" in text
    assert "- Must mention: The fiscal year ends 27 September 2025." in text and "reports/dev-aapl--C1.md" in text
    assert (tmp_path / "scores.md").read_text(encoding="utf-8") == text
    assert len(json.loads((tmp_path / "scores.json").read_text(encoding="utf-8"))) == 2
    assert (tmp_path / "reports" / "dev-aapl--B1.md").read_text(encoding="utf-8") == "# B\n"


def test_score_main_needs_a_batch_folder(tmp_path, capsys):
    assert score.main([str(tmp_path)]) == 2
    assert "no runs.jsonl" in capsys.readouterr().err


def test_typed_numbers_count_as_answering_so_they_fail_not_available(tmp_path, monkeypatch):
    # Codex review: a report that typed its figures instead of using placeholders counted as not answering.
    monkeypatch.setitem(CASE, "expected", {"behaviour": "not_available"})
    monkeypatch.setitem(CASE, "gold", [])
    draft = {"summary": [{"text": "QZXV made $12 billion last year.", "citations": ["fact-rev25"]}]}
    [row] = batch(tmp_path, ("B", {"draft": draft}))
    assert row["answered"] and not row["behaviour_ok"] and not row["passed"]


def test_a_typed_count_in_the_limitations_is_no_answer(tmp_path, monkeypatch):
    monkeypatch.setitem(CASE, "expected", {"behaviour": "not_available"})
    monkeypatch.setitem(CASE, "gold", [])
    draft = {"summary": [{"text": "No SEC filer has that ticker.", "citations": ["fact-rev25"]}],
             "limitations": ["Searched 2 lists of tickers."]}
    [row] = batch(tmp_path, ("B", {"draft": draft}))
    assert not row["answered"] and row["passed"]


def test_an_unresolved_placeholder_needs_review(tmp_path):
    draft = {**FINAL, "bull_case": [{"text": "Margins reached {calc:calc-gone}.", "citations": ["fact-rev25"]}]}
    [row] = batch(tmp_path, ("B", {"draft": draft}))
    assert "Unresolved placeholder in bull_case[0]: {calc:calc-gone}" in row["review"]


def test_a_value_of_another_metric_never_counts():
    # Codex review: only value and period end were compared, so total assets equal to revenue counted as revenue.
    assets = {**FY25, "id": "fact-assets", "metric": "total_assets", "start": None}
    assert score.judge(CASE["gold"][0], 320193, [assets], RECORDS)["outcome"] == "missing"
    income = {"fact-rev25": {**FY25, "metric": "net_income"}, "fact-rev24": {**FY24, "metric": "net_income"}}
    assert score.judge(CASE["gold"][1], 320193, [GROWTH], income)["outcome"] == "missing"


def test_gold_in_the_filed_currency_matches_a_converted_figures_filed_value():
    # TSMC's 2023 revenue: gold in NT$ millions, the record converted to USD and keeping the NT$ it was filed in.
    gold = {"name": "net_revenue_2023", "metric": "revenue", "value": 2161735.8, "unit": "TWD millions",
            "fiscal_period": "FY2023", "period_end": date(2023, 12, 31)}
    tsm = {"id": "fact-tsm", "kind": "fact", "cik": "0001046179", "metric": "revenue", "unit": "USD",
           "value": "69381000000", "reported_value": "2161735800000", "reported_unit": "TWD",
           "start": "2023-01-01", "end": "2023-12-31"}
    assert score.judge(gold, 1046179, [tsm], {"fact-tsm": tsm})["outcome"] == "correct"
    dollars = {**gold, "value": 2161735.8, "unit": "USD millions"}  # the NT$ number labelled as dollars
    assert score.judge(dollars, 1046179, [tsm], {"fact-tsm": tsm})["outcome"] == "missing"


def test_an_interim_value_is_not_the_annual_gold():
    judged = score.judge(CASE["gold"][0], 320193, [{**FY25, "start": "2025-06-29"}], RECORDS)
    assert judged["outcome"] == "needs review" and "interim" in judged["note"]


def test_a_missing_cik_needs_review_not_correct():
    for cik, record in ((None, FY25), (320193, {**FY25, "cik": None})):
        judged = score.judge(CASE["gold"][0], cik, [record], RECORDS)
        assert judged["outcome"] == "needs review" and "CIK" in judged["note"]


def test_a_metric_no_tool_measures_or_no_metric_needs_review():
    cogs = score.judge({**CASE["gold"][0], "metric": "cost_of_goods_sold"}, 320193, [FY25], RECORDS)
    assert cogs["outcome"] == "needs review" and "cost_of_goods_sold" in cogs["note"]
    unnamed = {k: v for k, v in CASE["gold"][0].items() if k != "metric"}
    assert score.judge(unnamed, 320193, [FY25], RECORDS)["outcome"] == "needs review"


def test_a_number_whose_period_kind_is_unknown_needs_review():
    # Second review: an FCF calc's period kind wasn't read, so quarterly FCF passed as the annual gold.
    gold = {"name": "fcf_fy2025", "metric": "fcf", "ticker": "AAPL", "value": 98767, "unit": "USD millions",
            "fiscal_period": "FY2025", "period_end": date(2025, 9, 27)}
    ocf = {**FY25, "id": "fact-ocf", "metric": "operating_cash_flow", "value": "111482000000"}
    capex = {**FY25, "id": "fact-capex", "metric": "capex", "value": "12715000000"}
    fcf = {"id": "calc-fcf", "kind": "calc", "cik": "0000320193", "formula": "fcf", "unit": "USD", "value": "98767000000",
           "inputs": {"operating_cash_flow": "fact-ocf", "capex": "fact-capex"}, "start": FY25["start"], "end": FY25["end"]}
    records = {r["id"]: r for r in (ocf, capex, fcf)}
    assert score.judge(gold, 320193, [fcf], records)["outcome"] == "correct"
    quarter = score.judge(gold, 320193, [fcf], {**records, "fact-ocf": {**ocf, "start": "2025-06-29"}})
    assert quarter["outcome"] == "needs review" and "interim" in quarter["note"]
    unknown = score.judge(gold, 320193, [fcf], {"calc-fcf": fcf})  # its inputs aren't in the trace
    assert unknown["outcome"] == "needs review" and "can't be told" in unknown["note"]


def test_numbers_only_in_the_limitations_are_not_the_answer(tmp_path):
    # Second review: a figure placed only in the limitations counted as the report's answer.
    draft = {"summary": [{"text": "Apple's revenue could not be confirmed.", "citations": ["fact-rev25"]}],
             "limitations": ["Revenue of {fact:fact-rev25} for fiscal 2025 was not checked against the filing."]}
    [row] = batch(tmp_path, ("B", {"draft": draft}))
    assert row["gold"][0]["outcome"] == "missing" and not row["answered"]
