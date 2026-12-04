from datetime import date, datetime, timezone
from decimal import Decimal

import pandas as pd
import pytest

from research_assistant.contracts import EventRecord, OutlookOutcome
from research_assistant.data import events, prices_yfinance
from research_assistant.tools import get_events as get_events_module
from research_assistant.store import Store
from research_assistant.tools.get_events import GetEventsInput, run as get_events
from sec_files import make_context


def _event():
    observed = datetime(2026, 10, 31, 12, tzinfo=timezone.utc)
    return EventRecord(
        id="event-aapl-earnings",
        ticker="AAPL",
        event_type="earnings",
        event_date=date(2026, 11, 5),
        announced_at=observed,
        observed_at=observed,
        source="mock-calendar",
    )


def test_events_are_host_owned_and_cutoff_filtered(tmp_path):
    context = make_context(tmp_path)
    context.remember({"kind": "event", **_event().model_dump(mode="json")})
    result = get_events(GetEventsInput(ticker="AAPL"), context)
    assert result.status == "ok"
    assert result.ids == ["event-aapl-earnings"]

    context.remember({"kind": "event", **_event().model_copy(
        update={"id": "event-aapl-old", "event_date": date(2026, 10, 1)}
    ).model_dump(mode="json")})
    assert get_events(GetEventsInput(ticker="AAPL"), context).ids == ["event-aapl-earnings"]


def test_events_fetch_at_cutoff_and_store_option_market_view(tmp_path, monkeypatch):
    context = make_context(tmp_path)
    monkeypatch.setattr(events, "fetch", lambda *args, **kwargs: (
        [{"kind": "earnings", "date": "2026-11-05", "source": "finnhub",
          "status": "upcoming", "details": {}}],
        "finnhub", [],
    ))
    monkeypatch.setattr(get_events_module, "_add_typical_results_move",
                        lambda *args, **kwargs: None)
    monkeypatch.setattr(get_events_module, "_add_option_implied_range",
                        lambda *args, **kwargs: None)

    result = get_events(GetEventsInput(ticker="AAPL"), context)
    assert result.status == "ok"
    record = context.records[result.ids[0]]
    assert record["event_date"] == "2026-11-05"
    assert record["announced_at"] == "2026-11-01T00:00:00+00:00"
    assert record["observed_at"] == "2026-11-01T00:00:00+00:00"


@pytest.mark.parametrize("found_first", [True, False])
def test_typical_results_move_spans_the_day_after_each_results_8k(tmp_path, monkeypatch, found_first):
    # The fixture's Apple 8-Ks with item 2.02 were filed 2026-04-30 and 2026-07-30, after the close as usual.
    days = pd.to_datetime(["2026-04-29", "2026-04-30", "2026-05-01", "2026-07-29", "2026-07-30", "2026-07-31"])
    closes = [100.0, 100.0, 110.0, 200.0, 200.0, 190.0]
    frame = pd.DataFrame({"Close": closes, "Adj Close": closes, "Volume": [1.0] * 6, "Dividends": [0.0] * 6,
                          "Stock Splits": [0.0] * 6}, index=days)
    monkeypatch.setattr(prices_yfinance, "_history", lambda ticker, start, end: (frame, pd.Series(dtype=float)))
    context = make_context(tmp_path)
    if found_first:  # as find_company froze it: a list of tickers, not one
        context.remember({"id": "company-0000320193", "kind": "company", "cik": "0000320193", "tickers": ["AAPL"]})
    warnings = []
    get_events_module._add_typical_results_move("AAPL", [], context, warnings)
    record = next(r for r in context.records.values() if r.get("formula") == "typical_results_day_move")
    assert record["value"] == 0.075 and record["inputs"]["earnings_dates"] == ["2026-04-30", "2026-07-30"]
    assert not warnings
    from research_assistant.agents.evidence import SavedRun, _recompute_event_market_view
    replay = _recompute_event_market_view(record, SavedRun([], dict(context.records), {}, None, None))
    assert replay.data["value"] == record["value"]


def test_live_option_range_is_at_the_money_straddle(tmp_path, monkeypatch):
    context = make_context(tmp_path)
    adapter = events.ADAPTERS["yfinance"]
    monkeypatch.setattr(adapter, "option_expiries", lambda ticker: ["2026-11-06", "2026-12-18"])
    monkeypatch.setattr(adapter, "_option_snapshot", lambda ticker, expiry: {
        "spot": 100.0,
        "calls": [{"strike": 100.0, "bid": 8.0, "ask": 10.0, "lastPrice": 9.0}],
        "puts": [{"strike": 100.0, "bid": 7.0, "ask": 9.0, "lastPrice": 8.0}],
    })
    warnings = []
    get_events_module._add_option_implied_range("AAPL", [date(2026, 11, 5)], context, warnings)
    record = next(record for record in context.records.values()
                  if record.get("formula") == "option_implied_range")
    assert record["value"] == 0.17
    assert record["inputs"]["spot"] == 100.0


def test_outlook_log_is_hash_chained_and_outcomes_are_appended(tmp_path):
    store = Store(tmp_path)
    record = {"id": "risk-aapl-20", "ticker": "AAPL", "issued_at": "2026-11-01T12:00:00Z", "value": 0.2}
    first = store.append_outlook_record(record)
    assert first.previous_hash is None
    assert store.append_outlook_record(record).sequence == first.sequence
    with pytest.raises(Exception, match="immutable"):
        store.append_outlook_record({**record, "value": 0.3})

    outcome = OutlookOutcome(
        forecast_id=record["id"],
        resolved_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        status="resolved",
        actual=Decimal("0.18"),
    )
    second = store.append_outlook_outcome(outcome)
    assert second.previous_hash == first.hash
    assert [entry.kind for entry in store.outlook_log()] == ["record", "outcome"]


def test_outlook_scheduler_uses_exchange_session_before_close(tmp_path, monkeypatch):
    from research_assistant import outlook_scheduler
    from research_assistant.tools.result import ToolResult

    scheduler = outlook_scheduler.OutlookScheduler(Store(tmp_path), tmp_path)

    def fake_outlook(args, context):
        record = {
            "id": f"risk-{args.ticker}-{args.horizons[0]}",
            "kind": "calc",
            "formula": "outlook_own_return_low",
            "ticker": args.ticker,
            "value": -0.1,
            "inputs": {"horizon": args.horizons[0]},
            "issued_at": "2026-11-19T20:40:00Z",
        }
        context.remember(record)
        return ToolResult(status="ok", source="test", ids=[record["id"]])

    monkeypatch.setattr(outlook_scheduler, "get_outlook", fake_outlook)
    monkeypatch.setattr(outlook_scheduler, "get_prices",
                        lambda args, context: ToolResult(status="unavailable", source="test", warnings=["mock"]))
    now = datetime(2026, 11, 19, 20, 40, tzinfo=timezone.utc)  # 15:40 in New York
    scheduler.run_once(now)

    entries = scheduler.store.outlook_log()
    assert entries
    assert all(entry.payload["anchor_date"] == "2026-11-19" for entry in entries if entry.kind == "record")



def test_calendar_scan_survives_new_records_from_another_tool(tmp_path, monkeypatch):
    context = make_context(tmp_path)
    event = _event().model_dump(mode="json")
    context.remember({"kind": "event", **event})
    validate = EventRecord.model_validate

    def add_record_during_scan(data):
        context.remember({"id": "company-apple", "kind": "company"})
        return validate(data)

    monkeypatch.setattr(EventRecord, "model_validate", add_record_during_scan)
    assert get_events(GetEventsInput(ticker="AAPL"), context).ids == [event["id"]]


def test_market_view_ids_are_selected_from_one_snapshot(tmp_path):
    class SharedRecords(dict):
        def items(self):
            for item in super().items():
                yield item
                self["other-tool-result"] = {"kind": "company"}

    context = make_context(tmp_path)
    context.records = SharedRecords()
    context.remember({"kind": "event", **_event().model_dump(mode="json")})
    context.remember({"id": "event-option-range-test", "kind": "calc", "ticker": "AAPL",
                      "formula": "option_implied_range"})

    result = get_events(GetEventsInput(ticker="AAPL"), context)
    assert result.data["market_view_record_ids"] == ["event-option-range-test"]
    assert result.ids == ["event-aapl-earnings", "event-option-range-test"]
