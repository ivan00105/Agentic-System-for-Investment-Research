from datetime import datetime, timezone

from fake_llm import FakeClient, reply, tool_results
from sec_files import make_context

from research_assistant.agents import discover_spec
from research_assistant.agents.trace import Trace
from research_assistant.data import universe
from research_assistant.model_access import ModelSettings

SETTINGS = ModelSettings("openrouter", "OpenRouter", "fake-model", "key", "https://openrouter.ai/api/v1")
CUTOFF = datetime(2025, 6, 1, tzinfo=timezone.utc)
MARGIN = {"term": "high profit margins", "definition": "net margin above 20% (net_margin > 0.20)",
          "question": "What should count as a high profit margin?"}
VALUATION = {"term": "reasonable valuation", "definition": "price/earnings below 20 (pe < 20)",
             "question": "How cheap should the valuation be?"}
FILTERS = [{"metric": "net_margin", "op": ">", "value": 0.2}]
PRICE_CHECKS = [{"metric": "pe", "op": "<", "value": 20}]


def interpret(tmp_path, *script):
    path = tmp_path / "one.yaml"
    path.write_text('name: One\nsource: tests\nas_of: 2025-06-01\nnote: A test list.\ncompanies:\n'
                    '  - {ticker: "AAPL", cik: "0000320193", name: "Apple Inc."}\n', encoding="utf-8")
    client = FakeClient(*script)
    result = discover_spec.interpret("Find companies with high profit margins and a reasonable valuation.",
                                     universe.load(str(path)), client, SETTINGS,
                                     make_context(tmp_path, cutoff=CUTOFF), Trace.new(tmp_path / "traces"))
    return result, client


def submit(**fields):
    return reply(tool_calls=[("submit_screen_spec", fields)])


def test_a_retry_that_drops_the_filters_is_sent_back_until_the_terms_are_applied(tmp_path):
    # Live run 30 Nov 2026: the first spec missed rank_by, the retry sent only rank_by and the terms, and the
    # screen then ran with no filters, so every SEC filer passed.
    result, client = interpret(
        tmp_path,
        submit(filters=FILTERS, price_checks=PRICE_CHECKS),
        submit(rank_by="net_margin", terms=[MARGIN, VALUATION]),
        submit(rank_by="net_margin", filters=FILTERS, price_checks=PRICE_CHECKS, terms=[MARGIN, VALUATION]))
    first, second = tool_results(client.requests[2]["messages"])
    assert "rank_by: Field required" in first["warnings"][0]
    assert "with all of its arguments" in first["warnings"][-1]
    problem = second["warnings"][0]  # the ranking applies net margin, so only the valuation is missing
    assert "'reasonable valuation' (pe)" in problem and "high profit margins" not in problem
    assert [f.metric for f in result.spec.filters] == ["net_margin"]
    assert [c.metric for c in result.spec.price_checks] == ["pe"]


def test_terms_read_in_plain_words_or_metric_names():
    assert discover_spec.named_metrics("any year-over-year revenue increase (revenue_growth > 0)") == {"revenue_growth"}
    assert discover_spec.named_metrics("free cash flow margin of at least 15%") == {"fcf_margin"}
    assert discover_spec.named_metrics("annual revenue of at least $500 million") == {"revenue"}
    assert discover_spec.named_metrics("P/E below 15") == {"pe"}
    assert discover_spec.named_metrics("annualised volatility below 30%") == {"volatility"}
    assert discover_spec.named_metrics("SIC codes 357 and 7372") == set()


def test_a_term_used_only_for_the_ranking_counts_as_applied(tmp_path):
    top = {"term": "top", "definition": "ranked by operating margin, highest first", "question": "Rank by what?"}
    result, _ = interpret(tmp_path, submit(rank_by="operating_margin", terms=[top]))
    assert result.spec is not None and result.spec.filters == []


def test_a_spec_the_user_edits_is_not_checked_against_its_terms():
    spec = discover_spec.ScreenSpec(rank_by="net_margin", terms=[MARGIN])
    assert spec.filters == []
