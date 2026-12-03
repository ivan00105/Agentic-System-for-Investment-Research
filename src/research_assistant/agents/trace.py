"""An append-only JSONL trace of one agent run: every model call, tool call, result and token count."""
import json
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Callable
from uuid import uuid4

from .. import config

USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")


def _zero() -> dict:
    # cached_tokens and cost stay None unless the provider reports them (OpenRouter does in `usage`).
    return {"model_calls": 0, "tool_calls": 0, **dict.fromkeys(USAGE_FIELDS, 0), "cached_tokens": None, "cost": None}


@contextmanager
def operation_timing():
    """Capture wall timestamps and elapsed time where the operation runs, even if its event is appended later."""
    timing = {"started_at": datetime.now(timezone.utc).isoformat()}
    start = monotonic()
    try:
        yield timing
    finally:
        timing.update(at=datetime.now(timezone.utc).isoformat(), duration_ms=(monotonic() - start) * 1000)


class Trace:
    """Each event is written and closed at once, so a crash or a cancelled run still leaves its trace.

    Events hold the model's visible text and tool calls, never its hidden reasoning (REFERENCE §2). Analysts running
    at once (loop.py) share one trace: writes take a lock, and each thread keeps its own role."""

    def __init__(self, path: Path, run_id: str, echo: Callable[[dict], None] | None = None,
                 parent_run_id: str | None = None):
        self.path, self.run_id, self.echo = Path(path), run_id, echo
        self.parent_run_id = parent_run_id  # the run that started this one (a Discover pick, "Compare these")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.seq = 0
        self.totals = _zero()
        # Hosts that served the model calls (OpenRouter may fall back between them), so a fallback is never silent.
        self.hosts: list[str] = []
        self.frozen: dict[str, dict] = {}  # records already saved in this trace, by ID
        self.by_agent: dict[str, dict] = {}  # totals per role
        self._started: float | None = None
        self._lock = threading.Lock()  # one writer at a time, so seq is unique and in file order
        self._role = threading.local()  # the role writing events now, per thread (see acting_as)

    @classmethod
    def new(cls, folder: Path | None = None, echo: Callable[[dict], None] | None = None,
            parent_run_id: str | None = None) -> "Trace":
        run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:6]
        return cls((folder or config.trace_dir()) / f"{run_id}.jsonl", run_id, echo, parent_run_id)

    @property
    def agent(self) -> str | None:
        """The role writing events in this thread now, if any."""
        return getattr(self._role, "agent", None)

    @contextmanager
    def acting_as(self, agent: str | None):
        """Tag every event this thread writes inside with the role that wrote it, so the trace shows who did what.
        Nests: an analyst asked by the coordinator tags its own events, then the coordinator's resume."""
        outer, self._role.agent = self.agent, agent
        try:
            yield
        finally:
            self._role.agent = outer

    def write(self, kind: str, **fields) -> dict:
        """Append one event. An event with `usage` is a model call and counts toward the totals."""
        agent = self.agent
        with self._lock:
            self.seq += 1
            event = {"seq": self.seq, "at": datetime.now(timezone.utc).isoformat(), "kind": kind,
                     **({"agent": agent} if agent else {}), **fields}
            if kind == "run_start":
                self._started = monotonic()
                if self.parent_run_id:
                    event["parent_run_id"] = self.parent_run_id
            if kind == "run_end" and self._started is not None:
                event["duration_ms"] = (monotonic() - self._started) * 1000
            if "usage" in fields:
                self._count(fields["usage"] or {}, agent)
                if fields.get("provider") and fields["provider"] not in self.hosts:
                    self.hosts.append(fields["provider"])
            if kind == "tool_call":
                for totals in self._tallies(agent):
                    totals["tool_calls"] += 1
            with self.path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(event, default=str, ensure_ascii=False) + "\n")
            if self.echo:
                self.echo(event)
        return event

    def new_records(self, records: dict[str, dict]) -> dict[str, dict]:
        """The records not yet saved in this trace (or changed since), marked as saved. Each tool call writes
        these in full, so the trace freezes the run's evidence once (evidence.py reads it back). A record another
        thread's tool added meanwhile may land in this event instead of its own; evidence.py reads them all."""
        with self._lock:
            new = {key: record for key, record in records.copy().items() if self.frozen.get(key) != record}
            self.frozen.update(new)
        return new

    def _tallies(self, agent: str | None) -> list[dict]:
        return [self.totals] + ([self.by_agent.setdefault(agent, _zero())] if agent else [])

    def _count(self, usage: dict, agent: str | None):
        for totals in self._tallies(agent):
            totals["model_calls"] += 1
            for name in USAGE_FIELDS:
                if isinstance(usage.get(name), int):
                    totals[name] += usage[name]
            # Prompt tokens the host served from its prompt cache, billed at a fraction of the input price.
            cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
            if isinstance(cached, int):
                totals["cached_tokens"] = (totals["cached_tokens"] or 0) + cached
            if isinstance(usage.get("cost"), (int, float)):
                totals["cost"] = round((totals["cost"] or 0) + usage["cost"], 8)
