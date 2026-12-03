from datetime import datetime, timezone

import pytest

from research_assistant import outlook_scheduler
from research_assistant.data.errors import DataError
from research_assistant.data.universe import Member, Universe
from research_assistant.store import Store
from research_assistant.tools.result import ToolResult


@pytest.mark.parametrize(("polled_at", "scheduled_cutoff"), [
    ("2026-11-19T20:40:00+00:00", "2026-11-19T20:30:00+00:00"),
    ("2026-11-27T17:40:00+00:00", "2026-11-27T17:30:00+00:00"),  # early close
])
def test_second_poll_does_not_replace_forecasts_for_same_anchor(tmp_path, monkeypatch, polled_at, scheduled_cutoff):
    scheduler = outlook_scheduler.OutlookScheduler(Store(tmp_path), tmp_path)
    monkeypatch.setattr(outlook_scheduler, "load", lambda name: Universe(
        name, "test", "2026-11-01", "", (Member("AAPL", "0000320193", "Apple"),),
    ))
    calls = []

    def fake_outlook(args, context):
        calls.append(context.cutoff)
        record_id = context.remember({
            "id": "forecast-aapl-20",
            "ticker": args.ticker,
            "formula": "outlook_own_return_low",
            "issued_at": context.cutoff.isoformat(),
            "inputs": {"horizon": 20},
        })
        return ToolResult(status="ok", ids=[record_id], source="test")

    monkeypatch.setattr(outlook_scheduler, "get_outlook", fake_outlook)
    now = datetime.fromisoformat(polled_at)

    scheduler.run_once(now)
    first = scheduler.store.outlook_log()
    scheduler.run_once(now.replace(minute=45))

    assert len(first) == 1
    assert first[0].payload["issued_at"] == scheduled_cutoff
    assert scheduler.store.outlook_log() == first
    assert len(calls) == 1

    scheduler.run_once(datetime(2026, 11, 30, 20, 40, tzinfo=timezone.utc))
    earlier, later = scheduler.store.outlook_log()
    assert earlier == first[0]
    assert later.payload["anchor_date"] == "2026-11-30"
    assert later.payload["id"] != earlier.payload["id"]


def test_provider_failure_does_not_block_other_tickers(tmp_path, monkeypatch, caplog):
    scheduler = outlook_scheduler.OutlookScheduler(Store(tmp_path), tmp_path)
    monkeypatch.setattr(outlook_scheduler, "load", lambda name: Universe(
        name, "test", "2026-11-01", "",
        (Member("MSFT", "0000789019", "Microsoft"), Member("AAPL", "0000320193", "Apple")),
    ))

    def fake_outlook(args, context):
        if args.ticker == "MSFT":
            raise DataError("mock provider outage", "network")
        record_id = context.remember({
            "id": "forecast-aapl-5", "ticker": args.ticker,
            "formula": "outlook_own_return_low", "inputs": {"horizon": 5},
        })
        return ToolResult(status="ok", ids=[record_id], source="test")

    monkeypatch.setattr(outlook_scheduler, "get_outlook", fake_outlook)
    scheduler.run_once(datetime(2026, 11, 19, 20, 40, tzinfo=timezone.utc))

    assert [entry.payload["ticker"] for entry in scheduler.store.outlook_log()] == ["AAPL"]
    assert "mock provider outage" in caplog.text


def test_ended_window_is_resolved_once(tmp_path, monkeypatch):
    scheduler = outlook_scheduler.OutlookScheduler(Store(tmp_path), tmp_path)
    scheduler.store.append_outlook_record({
        "id": "forecast-aapl-5", "ticker": "AAPL", "anchor_date": "2026-11-18",
        "anchor_status": "pending", "horizon_sessions": 5,
    })

    def fake_prices(args, context):
        record_id = context.remember({
            "id": f"price-{args.ticker}",
            "rows": [
                {"date": "2026-11-18", "adj_close": 100},
                {"date": "2026-11-25", "adj_close": 120 if args.ticker == "AAPL" else 100},
            ],
        })
        return ToolResult(status="ok", ids=[record_id], source="test")

    monkeypatch.setattr(outlook_scheduler, "get_prices", fake_prices)
    now = datetime(2026, 11, 26, 13, tzinfo=timezone.utc)
    scheduler.resolve_outcomes(now)
    entries = scheduler.store.outlook_log()
    scheduler.resolve_outcomes(now.replace(minute=5))

    assert [entry.kind for entry in entries] == ["record", "outcome"]
    assert entries[1].payload["status"] == "resolved"
    assert float(entries[1].payload["actual"]) == 120 / 100 - 1
    assert scheduler.store.outlook_log() == entries


def test_poll_resolves_previous_windows_outside_issue_window(tmp_path, monkeypatch):
    scheduler = outlook_scheduler.OutlookScheduler(Store(tmp_path), tmp_path)
    now = datetime(2026, 11, 26, 13, tzinfo=timezone.utc)  # Thanksgiving; no XNYS session
    polls = []
    monkeypatch.setattr(scheduler, "resolve_outcomes", polls.append)

    scheduler.run_once(now)

    assert polls == [now]


def test_log_warns_when_poll_fails(tmp_path, monkeypatch, caplog):
    scheduler = outlook_scheduler.OutlookScheduler(Store(tmp_path), tmp_path)
    waits = iter([False, True])
    monkeypatch.setattr(scheduler.stop, "wait", lambda seconds: next(waits))

    def fail():
        raise OSError("mock disk error")

    monkeypatch.setattr(scheduler, "run_once", fail)
    scheduler._loop()

    assert "Outlook poll failed" in caplog.text
    assert "mock disk error" in caplog.text
