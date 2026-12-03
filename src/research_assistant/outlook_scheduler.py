"""Prospective XNYS Outlook logging owned by the application host."""
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import cache
from pathlib import Path
from threading import Event, Lock, Thread
from zoneinfo import ZoneInfo

import exchange_calendars as xcals

from . import config
from .contracts import OutlookOutcome
from .data import prices
from .data.errors import DataError
from .data.sec import SecClient
from .data.universe import load
from .store import Store
from .tools.get_outlook import GetOutlookInput, run as get_outlook
from .tools.get_prices import GetPricesInput, run as get_prices
from .tools.result import ToolContext, make_id

LOG = logging.getLogger(__name__)


class OutlookScheduler:
    def __init__(self, store: Store, root: Path):
        self.store = store
        self.root = root
        self.stop = Event()
        self.thread: Thread | None = None
        self._lock = Lock()
        self.calendar = xcals.get_calendar("XNYS")
        self.tz = ZoneInfo("America/New_York")

    def start(self):
        if not config.OUTLOOK_LIVE_LOG_ENABLED or self.thread is not None:
            return
        self.thread = Thread(target=self._loop, name="outlook-live-log", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=5)

    def _loop(self):
        while not self.stop.wait(config.OUTLOOK_SCHEDULER_POLL_SECONDS):
            try:
                self.run_once()
            except Exception:
                LOG.exception("Outlook poll failed")

    def _context(self, cutoff: datetime) -> ToolContext:
        sec = SecClient(cache_dir=self.root / "sec_cache")
        return ToolContext(cutoff=cutoff, sec=sec, cache_dir=self.root)

    def run_once(self, now: datetime | None = None):
        with self._lock:
            now = now or datetime.now(timezone.utc)
            try:
                self._issue_forecasts(now)
            finally:
                self.resolve_outcomes(now)

    def _issue_forecasts(self, now: datetime):
        anchor = now.astimezone(self.tz).date().isoformat()
        if not self.calendar.is_session(anchor):
            return
        close = self.calendar.session_close(anchor).to_pydatetime()
        cutoff = close - timedelta(minutes=config.OUTLOOK_LOG_BEFORE_CLOSE_MINUTES)
        if not cutoff <= now < close:
            return

        universe_name = config.OUTLOOK_LIVE_UNIVERSE
        logged = {
            entry.payload["ticker"] for entry in self.store.outlook_log()
            if entry.kind == "record" and entry.payload.get("anchor_date") == anchor
            and entry.payload.get("universe") == universe_name and "ticker" in entry.payload
        }
        universe = load(universe_name)
        previous = self.calendar.previous_session(anchor).date()
        context = self._context(cutoff)
        new_records = []
        for member in universe.members:
            if member.ticker in logged:
                continue
            try:
                result = get_outlook(GetOutlookInput(ticker=member.ticker, end=previous), context)
            except DataError as exc:
                LOG.warning("Outlook unavailable for %s on %s: %s", member.ticker, anchor, exc)
                continue
            if result.status != "ok":
                continue
            for record_id in result.ids:
                record = context.records[record_id]
                horizon = record["inputs"]["horizon"]
                new_records.append({
                    **record,
                    "id": make_id("outlook-live", universe_name, anchor, member.ticker, horizon, record["formula"]),
                    "universe": universe_name,
                    "universe_source": universe.source,
                    "universe_as_of": universe.as_of,
                    "anchor_date": anchor,
                    "anchor_status": "pending",
                    "horizon_sessions": horizon,
                })
            logged.add(member.ticker)
        self.store.append_outlook_records(new_records)

    def resolve_outcomes(self, now: datetime | None = None):
        now = now or datetime.now(timezone.utc)
        entries = self.store.outlook_log()
        observed = {entry.payload["forecast_id"] for entry in entries if entry.kind == "outcome"}
        context = self._context(now)

        @cache
        def closes(ticker: str, start: date, end: date) -> dict[str, float] | None:
            result = get_prices(GetPricesInput(ticker=ticker, start=start, end=end), context)
            if result.status != "ok":
                return None
            return {row["date"]: row["adj_close"] for row in context.records[result.ids[0]]["rows"]}

        outcomes = []
        last_known = prices.last_known_day(now)
        for entry in entries:
            payload = entry.payload
            if entry.kind != "record" or payload.get("anchor_status") != "pending" or payload["id"] in observed:
                continue
            try:
                anchor = date.fromisoformat(payload["anchor_date"])
                horizon = int(payload["horizon_sessions"])
                ticker = payload["ticker"]
            except (KeyError, TypeError, ValueError):
                continue
            if horizon < 1 or not self.calendar.is_session(anchor.isoformat()):
                continue
            end = self.calendar.session_offset(anchor.isoformat(), horizon).date()
            if end > last_known:
                continue

            stock = closes(ticker, anchor, end)
            benchmark = closes("SPY", anchor, end)
            start_key, end_key = anchor.isoformat(), end.isoformat()
            fields = {"forecast_id": payload["id"], "resolved_at": now}
            if stock is None or benchmark is None:
                outcome = OutlookOutcome(
                    **fields, status="unresolved", note="Stock or SPY prices were unavailable when this window ended.",
                )
            elif any(series.get(start_key, 0) <= 0 for series in (stock, benchmark)):
                outcome = OutlookOutcome(**fields, status="missed", note="The anchor close was missing or unmeasurable.")
            elif any(series.get(end_key, 0) <= 0 for series in (stock, benchmark)):
                outcome = OutlookOutcome(**fields, status="missed", note="The window-end close was missing or unmeasurable.")
            else:
                stock_actual = stock[end_key] / stock[start_key] - 1
                bench_actual = benchmark[end_key] / benchmark[start_key] - 1
                outcome = OutlookOutcome(**fields, status="resolved", actual=Decimal(str(stock_actual)),
                                         benchmark_actual=Decimal(str(bench_actual)))
            outcomes.append(outcome)
        self.store.append_outlook_outcomes(outcomes)
