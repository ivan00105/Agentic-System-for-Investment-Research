"""Agent runs from the web page (PROJECT_GUIDE Phase 7): start a run of condition B, C or D, or a Discover run over a
declared universe, in the background; follow its progress, answer Discover's questions, cancel it and read its checked
report. Saved runs are the trace files in data/traces/ (agents/saved.py), so History also lists runs started from
the CLI."""
import threading
from dataclasses import replace
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from . import cli, config
from .agents import discover, preferences, saved
from .agents.discover_spec import ScreenSpec, unknown_fields
from .agents.trace import Trace
from .contracts import DomainError
from .data import universe as universes
from .data.errors import DataError
from .model_prefs import effective_model_settings
from .tools.result import ToolContext

router = APIRouter(prefix="/api/agent-runs")


class Universe(BaseModel):
    """Discover's universe: a bundled list by name, or the user's own tickers."""
    name: str | None = None
    tickers: list[str] | None = None

    @model_validator(mode="after")
    def _one(self):
        if (self.name is None) == (self.tickers is None):
            raise ValueError("give either a bundled universe name or a list of tickers")
        return self


class Question(BaseModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class FollowUp(Question):
    model_config = ConfigDict(extra="forbid")


class StartRun(Question):
    # Empty: config.WEB_RESEARCH_CONDITION, or config.WEB_DISCOVER_CONDITION for Discover.
    condition: Literal["B", "C", "D"] | None = None
    cutoff: date | None = None  # research as of the end of this day (UTC), as the CLI's --cutoff
    discover: Universe | None = None
    # Another model ID of the configured provider (Advanced options); empty: RESEARCH_MODEL.
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None
    # Optional default model source ID from /api/config.model_sources (overrides .env / saved default for this run).
    model_source: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None
    # Optional source ID for each agent role. Source IDs come from /api/config.model_sources.
    agent_models: dict[str, str] | None = None
    # Discover: wait for the user to check or edit the drafted spec, even when it has no vague terms.
    edit_spec: bool = False
    # Discover: how many to return, from the page's count box; sent apart so a hand-edited question can't lose it.
    top_k: int | None = Field(None, ge=1)
    # "Help me start": what matters most, horizon, comfort with price swings, sectors. Added to the question.
    preferences: str | None = None
    # The Discover run whose "Compare these" started this one; History nests it there.
    parent_run_id: Annotated[str, StringConstraints(pattern=saved.RUN_ID.pattern)] | None = None


class ModelPreferences(BaseModel):
    """Saved webapp defaults for the default model source and per-agent overrides."""
    default_source: str | None = None
    agent_models: dict[str, str] | None = None


class RunPatch(BaseModel):
    """History's rename and archive. A label of null or "" clears it."""
    label: Annotated[str, StringConstraints(strip_whitespace=True, max_length=config.RUN_LABEL_MAX)] | None = None
    archived: bool | None = None


class Answers(BaseModel):
    answers: dict[str, str]  # term -> the user's definition; "" accepts the proposal
    spec: dict | None = None  # the drafted spec as the user edited it; used as it is


class Pending:
    """A Discover run waiting for the user: answers to its vague-term questions, or an edited spec."""

    def __init__(self):
        self.answers: dict[str, str] = {}
        self.spec: ScreenSpec | None = None
        self.ready = threading.Event()


class AgentRuns:
    """The runs this server started, each on its own thread, with the flag that cancels it."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.active: dict[str, threading.Event] = {}
        self.waiting: dict[str, Pending] = {}
        self.workers: dict[str, threading.Thread] = {}
        self.closing = False
        self.lock = threading.Lock()

    def start(self, question: str, condition: str, settings, cutoff: datetime | None = None,
              universe: universes.Universe | None = None, edit_spec: bool = False, top_k: int | None = None,
              parent_run_id: str | None = None) -> str:
        trace, stop = Trace.new(self.folder, parent_run_id=parent_run_id), threading.Event()
        worker = threading.Thread(target=self._run, args=(question, condition, settings, trace, stop, cutoff, universe,
                                                          edit_spec, top_k), daemon=True)
        with self.lock:
            if self.closing:
                raise DomainError("The server is shutting down.", "shutting_down", 503)
            self.active[trace.run_id] = stop
            self.workers[trace.run_id] = worker
            try:
                worker.start()
            except Exception:
                del self.active[trace.run_id], self.workers[trace.run_id]
                raise
        return trace.run_id

    def _run(self, question: str, condition: str, settings, trace: Trace, stop: threading.Event,
             cutoff: datetime | None, universe: universes.Universe | None, edit_spec: bool, top_k: int | None):
        try:
            with cli.sec_client() as sec, cli.model_client(settings) as client:
                context = ToolContext(cutoff=cutoff or datetime.now(timezone.utc), sec=sec, stop=stop,
                                      historical=cutoff is not None)
                if universe:
                    waiter = Waiter(self, trace.run_id, stop, edit_spec)
                    discover.run(question, client, settings, context, universe, research=cli.CONDITIONS[condition],
                                 condition=cli.LABELS[condition], ask=waiter.ask, trace=trace, edit=waiter.edit,
                                 review=edit_spec, top_k=top_k)
                else:
                    cli.CONDITIONS[condition](question, client, settings, context, trace=trace)
        except Exception as exc:  # a bug must still end the trace, or the page would show the run going forever
            if not trace.seq:
                trace.write("run_start", question=question, condition=cli.LABELS[condition])
            trace.write("run_end", status="failed", error=f"{type(exc).__name__}: {exc}", totals=dict(trace.totals))
        finally:
            with self.lock:
                del self.active[trace.run_id], self.workers[trace.run_id]
                self.waiting.pop(trace.run_id, None)

    def answer(self, run_id: str, answers: dict[str, str], spec: ScreenSpec | None = None) -> bool:
        with self.lock:
            pending = self.waiting.pop(run_id, None)
            if pending:
                pending.answers, pending.spec = answers, spec
                pending.ready.set()
        return pending is not None

    def cancel(self, run_id: str) -> bool:
        with self.lock:  # under the lock, so a waiting run can't register its questions again after this
            stop = self.active.get(run_id)
            if stop:
                stop.set()
                if pending := self.waiting.pop(run_id, None):
                    pending.ready.set()
        return stop is not None

    def stop_all(self):
        with self.lock:
            self.closing = True
            for stop in self.active.values():
                stop.set()
            for pending in self.waiting.values():
                pending.ready.set()
            self.waiting.clear()
            workers = list(self.workers.values())
        for worker in workers:
            worker.join()

    def path(self, run_id: str) -> Path:
        return self.folder / f"{run_id}.jsonl"

    def view(self, run_id: str) -> dict:
        """A run's summary. Its status comes from run_end once written, else running, stopping or incomplete."""
        active, path = self._active(), self.path(run_id)
        found = (saved.summary(path, saved.labels(self.folder).get(run_id))
                 if saved.RUN_ID.fullmatch(run_id) and path.is_file() else None)
        if found is None and run_id not in active:
            raise DomainError("No saved agent run has that ID.", "not_found", 404)
        return _status(found or {"run_id": run_id, "status": None}, active)  # a run so new it has no event yet

    def history(self, archived: bool = False) -> list[dict]:
        active = self._active()
        return [_status(found | {"children": [_status(child, active) for child in found["children"]]}, active)
                for found in saved.runs(self.folder, archived)]

    def delete(self, run_id: str, children: bool) -> list[str]:
        """Remove a saved run, and with `children` the runs it started. A run still going here is refused."""
        going = self.view(run_id)["status"] in ("running", "stopping", "waiting")  # also a pick of a running parent
        found = next((run for run in saved.tree(self.folder) if run["run_id"] == run_id), None)
        run_ids = [run_id, *(child["run_id"] for child in found["children"] if children)] if found else [run_id]
        with self.lock:
            if going or any(i in self.active or i in self.waiting for i in run_ids):
                raise DomainError("This run is still going. Cancel it and wait for it to stop, then delete it.",
                                  "running", 409)
            saved.delete(self.folder, run_ids)
        return run_ids

    def _active(self) -> dict[str, threading.Event | None]:
        # Read before the trace: a run writes run_end before it leaves `active`, so it never looks incomplete.
        with self.lock:
            return {**self.active, **dict.fromkeys(self.waiting)}  # None marks a run waiting for answers


class Waiter:
    """Discover's `ask` and `edit` for one run: it waits until the page sends one reply (the answers to all its
    questions, perhaps with an edited spec), or until it is cancelled. `review`: wait even when nothing is asked."""

    def __init__(self, runs: AgentRuns, run_id: str, stop: threading.Event, review: bool = False):
        self.runs, self.run_id, self.stop, self.pending, self.review = runs, run_id, stop, Pending(), review

    def _wait(self) -> bool:
        with self.runs.lock:
            if self.stop.is_set():
                return False
            if not self.pending.ready.is_set():
                self.runs.waiting[self.run_id] = self.pending
        self.pending.ready.wait()
        return not self.stop.is_set()

    def ask(self, term) -> str | None:
        return self.pending.answers.get(term.term) if self._wait() else None  # None if unanswered: assumed

    def edit(self, spec: ScreenSpec) -> ScreenSpec | None:
        """The spec the page sent with its answers, used whenever there is one (live check 5 Nov 2026: an edit sent to
        a run started without review was dropped). Nothing asked and no review: no wait, no edit."""
        if not (self.review or self.pending.ready.is_set()):
            return None
        return self.pending.spec if self._wait() else None


def _status(found: dict, active: dict[str, threading.Event | None]) -> dict:
    if found["status"] is None:
        run_id, parent = found["run_id"], found.get("parent_run_id")
        if run_id not in active and parent in active:  # a Discover pick runs on its parent's thread
            found["status"] = "stopping" if active[parent] and active[parent].is_set() else "running"
            return found
        # incomplete: no run_end and not running here (a CLI run still going, or a server stopped mid-run)
        found["status"] = ("incomplete" if run_id not in active else "waiting" if active[run_id] is None
                           else "stopping" if active[run_id].is_set() else "running")
    return found


def runs(request: Request) -> AgentRuns:
    return request.app.state.agent_runs


def _model_settings(agent_runs: AgentRuns, **overrides):
    settings = effective_model_settings(agent_runs.folder.parent, **overrides)
    if not settings.configured:  # degrade, never crash: say what to set
        raise DomainError(settings.error or "Model access is not configured: set OPENROUTER_API_KEY + OPENROUTER_MODEL, "
                          "OPENAI_API_KEY + OPENAI_MODEL, or RESEARCH_MODEL_PROVIDER, RESEARCH_MODEL and the provider's "
                          "API key in .env (see .env.example).",
                          "model_not_configured", 409)
    return replace(settings, client_factory=cli.model_client)


@router.post("", status_code=202)
def start(body: StartRun, request: Request):
    agent_runs = runs(request)
    settings = _model_settings(agent_runs, default_source=body.model_source, model=body.model,
                               agent_models=body.agent_models)
    if body.discover and body.cutoff:  # REFERENCE §4 rule 9
        raise DomainError("Discover runs on current data only, so it takes no cutoff.", "discover_cutoff", 422)
    declared = None
    if body.discover:
        try:
            with cli.sec_client() as sec:
                declared = (universes.load(body.discover.name, sec) if body.discover.name
                            else universes.from_tickers(sec, body.discover.tickers))
        except (universes.UniverseError, DataError) as exc:
            raise DomainError(str(exc), "bad_universe", 422) from exc
    condition = body.condition or (config.WEB_DISCOVER_CONDITION if declared else config.WEB_RESEARCH_CONDITION)
    cutoff = datetime.combine(body.cutoff, time.max, timezone.utc) if body.cutoff else None
    question = preferences.attach(body.question, body.preferences)
    return agent_runs.view(agent_runs.start(question, condition, settings, cutoff, declared,
                                            body.edit_spec and declared is not None, body.top_k, body.parent_run_id))


@router.post("/{run_id}/follow-up", status_code=202)
def follow_up(run_id: str, body: FollowUp, request: Request):
    agent_runs = runs(request)
    parent = agent_runs.view(run_id)
    condition = next((key for key, label in cli.LABELS.items() if label == parent.get("condition")), None)
    if parent["status"] != "finished" or condition is None or not parent.get("cutoff"):
        raise DomainError("Follow-ups need a finished research report with a recorded evidence cutoff.",
                          "no_follow_up", 409)
    try:
        cutoff = datetime.fromisoformat(parent["cutoff"])
        if cutoff.tzinfo is None:
            raise ValueError("Cutoff lacks a time zone")
    except ValueError:
        raise DomainError("This report has no valid evidence cutoff with a time zone.", "no_follow_up", 409) from None
    try:
        report = saved.report(agent_runs.path(run_id))
    except FileNotFoundError:
        raise DomainError("No saved agent run has that ID.", "not_found", 404) from None
    if not report or not report["sections"]:
        raise DomainError("This run has no checked report to follow up on.", "no_follow_up", 409)
    question = saved.follow_up_brief(body.question, parent, report)
    settings = _model_settings(agent_runs)
    return agent_runs.view(agent_runs.start(question, condition, settings, cutoff, parent_run_id=run_id))


@router.get("")
def history(request: Request, archived: bool = False):
    return {"items": runs(request).history(archived)}


@router.patch("/{run_id}")
def update(run_id: str, body: RunPatch, request: Request):
    """Rename or archive a saved run. Labels live in labels.json beside the traces, which stay untouched."""
    runs(request).view(run_id)
    try:
        saved.mark(runs(request).folder, run_id, body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise DomainError(f"Nothing was changed: {saved.LABELS} in the traces folder isn't valid JSON. Fix or delete "
                          "it, then retry.", "bad_labels", 409) from exc
    return runs(request).view(run_id)


@router.delete("/{run_id}")
def delete(run_id: str, request: Request, children: bool = False):
    """Delete a saved run's trace, and with ?children=true the runs it started. This can't be undone."""
    return {"deleted": runs(request).delete(run_id, children)}


@router.get("/{run_id}")
def progress(run_id: str, request: Request):
    view, path = runs(request).view(run_id), runs(request).path(run_id)
    questions = saved.questions(path) if view["status"] == "waiting" else None
    return {**view, "progress": saved.progress(path) if path.is_file() else [], "questions": questions}


@router.post("/{run_id}/answers")
def answer(run_id: str, body: Answers, request: Request):
    """Discover's answers to its vague-term questions: text sets a term, "" accepts its proposal. An edited spec
    replaces the draft as it is, so a field it doesn't know is an error, not dropped."""
    if body.spec is not None and (unknown := unknown_fields(body.spec)):
        raise DomainError(f"The edited spec has fields the screen doesn't know, so they would be ignored: "
                          f"{', '.join(unknown)}. Spec fields: {', '.join(ScreenSpec.model_fields)}.", "bad_spec", 422)
    try:
        spec = ScreenSpec.model_validate(body.spec) if body.spec is not None else None
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'spec'}: {e['msg']}" for e in exc.errors())
        raise DomainError(f"The edited spec isn't valid: {problems}", "bad_spec", 422) from exc
    if not runs(request).answer(run_id, body.answers, spec):
        raise DomainError("This run is not waiting for answers.", "not_waiting", 409)
    return runs(request).view(run_id)


@router.post("/{run_id}/cancel")
def cancel(run_id: str, request: Request):
    if not runs(request).cancel(run_id):
        raise DomainError("This run is not running here, so there is nothing to cancel.", "not_running", 409)
    return runs(request).view(run_id)


@router.get("/{run_id}/records/{record_id}")
def record(run_id: str, record_id: str, request: Request):
    """One cited record for the evidence panel, read from the run's frozen evidence (no data call)."""
    runs(request).view(run_id)
    found = saved.record(runs(request).path(run_id), record_id) if runs(request).path(run_id).is_file() else None
    if found is None:
        raise DomainError("This run holds no record with that ID.", "not_found", 404)
    return found


@router.get("/{run_id}/report")
def report(run_id: str, request: Request):
    view = runs(request).view(run_id)
    if view["status"] in ("running", "stopping", "waiting", "incomplete"):
        raise DomainError("This run has no report yet: it is still running, or it stopped without writing one.",
                          "no_report", 409)
    return {**view, **saved.report(runs(request).path(run_id))}
