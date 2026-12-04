import json
import sys
import threading

import pytest

from research_assistant.agents.trace import Trace

USAGE = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}


def run_together(*targets):
    threads = [threading.Thread(target=target) for target in targets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)


def test_roles_writing_at_once_keep_their_own_role_and_a_unique_seq_in_file_order(tmp_path):
    trace = Trace(tmp_path / "trace.jsonl", "run-1")
    roles = ["fundamentals", "market", "filings", None]  # None: a thread with no role, e.g. the host
    start = threading.Barrier(len(roles), timeout=10)

    def writer(role):
        def write():
            with trace.acting_as(role):
                start.wait()  # every writer is inside its role before any writes
                for i in range(200):
                    trace.write("model_call", who=role, i=i, usage=USAGE)
                    trace.write("tool_call", who=role, i=i)
        return write

    run_together(*(writer(role) for role in roles))
    logged = [json.loads(line) for line in trace.path.read_text(encoding="utf-8").splitlines()]
    assert [e["seq"] for e in logged] == list(range(1, 1601)) and trace.seq == 1600
    assert all(e.get("agent") == e["who"] for e in logged)
    for role in roles:  # each role's events stay in its own order
        assert [e["i"] for e in logged if e["who"] == role and e["kind"] == "tool_call"] == list(range(200))
    assert set(trace.by_agent) == {"fundamentals", "market", "filings"}
    assert all(t["model_calls"] == 200 and t["tool_calls"] == 200 and t["total_tokens"] == 1000
               for t in trace.by_agent.values())
    assert trace.totals["model_calls"] == 800 and trace.totals["total_tokens"] == 4000
    assert trace.agent is None  # a role set in another thread never shows here


def test_a_role_nests_and_is_restored_per_thread(tmp_path):
    trace = Trace(tmp_path / "trace.jsonl", "run-1")
    inside, seen = threading.Event(), []

    def analyst():
        with trace.acting_as("fundamentals"):
            inside.set()
            seen.append(trace.agent)

    with trace.acting_as("coordinator"):
        run_together(analyst)
        assert inside.is_set() and seen == ["fundamentals"] and trace.agent == "coordinator"
        with trace.acting_as(None):
            assert trace.write("note")["kind"] == "note" and trace.agent is None
    assert trace.agent is None


@pytest.fixture
def fast_switching():
    """Switch threads often, so reading a dict while another thread fills it fails if it isn't safe."""
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    yield
    sys.setswitchinterval(interval)


def test_records_added_by_other_threads_are_frozen_once_without_a_crash(tmp_path, fast_switching):
    trace, records = Trace(tmp_path / "trace.jsonl", "run-1"), {}
    frozen, problems = [], []

    def add(prefix):
        def run():
            for i in range(3000):
                records[f"{prefix}-{i}"] = {"id": f"{prefix}-{i}"}
        return run

    def freeze():
        try:
            for _ in range(300):
                frozen.append(trace.new_records(records))
        except RuntimeError as exc:  # "dictionary changed size during iteration"
            problems.append(exc)

    run_together(add("fact"), add("calc"), freeze, freeze)
    frozen.append(trace.new_records(records))
    assert not problems
    keys = [key for batch in frozen for key in batch]
    assert sorted(keys) == sorted(records) and len(keys) == 6000  # every record once, none twice



def test_run_duration_uses_monotonic_time_from_run_start(tmp_path, monkeypatch):
    from research_assistant.agents import trace as trace_module

    ticks = iter([400, 412.5])
    monkeypatch.setattr(trace_module, "monotonic", lambda: next(ticks), raising=False)
    trace = Trace(tmp_path / "trace.jsonl", "run-1")
    trace.write("run_start")
    trace.write("note")
    end = trace.write("run_end")
    assert end["duration_ms"] == 12_500
