"""The parallel path (config.AGENT_WORKERS > 1): a step's tool calls, the analysts it asks and Discover's picks run
at once, and every result comes back in the order asked. Each test meets at a Barrier, so it passes only if the work
really runs at the same time."""
import json
import re
import threading
import time

import pytest
import test_agent_discover as discover_tests
import test_agent_team as team_tests
from fake_llm import FakeClient, RoutedClient, reply, tool_results
from pydantic import BaseModel
from sec_files import make_context
from test_agent_loop import FINISH, events

from research_assistant import config
from research_assistant.agents import discover, single_agent, team
from research_assistant.agents.loop import at_once, create, run_loop
from research_assistant.agents.trace import Trace
from research_assistant.tools.result import Tool, ToolResult

declared = discover_tests.declared  # the five-company universe


@pytest.fixture
def workers(monkeypatch):
    monkeypatch.setattr(config, "AGENT_WORKERS", 3)


class Item(BaseModel):
    n: int


def item_tool(name, run):
    return Tool(name, f"Test tool {name}.", Item, run, name)


def run_step(tmp_path, tools, calls, *rest, max_steps=5):
    """One model step asking for `calls` (name, n) with only `tools`, run as the coordinator; then `rest`."""
    trace, messages = Trace(tmp_path / "trace.jsonl", "run-1"), [{"role": "user", "content": "?"}]
    client = FakeClient(reply(tool_calls=[(name, {"n": n}) for name, n in calls]), *rest)
    with trace.acting_as("coordinator"):
        result = run_loop(client, "fake-model", {}, messages, make_context(tmp_path), FINISH, trace, tool_names=[],
                          extra_tools=tools, max_steps=max_steps)
    return result, client, messages, trace


def test_a_steps_calls_to_different_tools_run_at_once_and_are_answered_in_the_order_asked(tmp_path, workers):
    met = threading.Barrier(3, timeout=10)

    def meeting(name, delay):
        def run(args, context):
            met.wait()
            time.sleep(delay)  # the first asked finishes last
            return ToolResult(status="ok", data={"n": args.n}, source=name)
        return item_tool(name, run)

    tools = (meeting("slow", 0.2), meeting("mid", 0.1), meeting("fast", 0))
    # The step guard still applies: one step, then the call that must hand in an answer.
    result, client, messages, trace = run_step(tmp_path, tools, [("slow", 1), ("mid", 2), ("fast", 3)],
                                               reply(tool_calls=[("submit_answer", {"cik": "1"})]), max_steps=1)
    assert result.status == "stopped_at_limit" and result.output.cik == "1" and len(client.requests) == 2
    assert [(r["source"], r["status"]) for r in tool_results(messages)] == [("slow", "ok"), ("mid", "ok"), ("fast", "ok")]
    logged = [e for e in events(trace) if e["kind"] == "tool_call"]
    assert [(e["name"], e["agent"], e["arguments"]["n"]) for e in logged] == [
        ("slow", "coordinator", 1), ("mid", "coordinator", 2), ("fast", "coordinator", 3)]
    slow, _, fast = logged
    assert slow["started_at"] <= fast["at"] < slow["at"]
    assert slow["duration_ms"] > fast["duration_ms"]


def test_calls_to_one_tool_run_in_order_so_a_repeat_is_still_skipped(tmp_path, workers):
    order = []

    def note(args, context):
        order.append(args.n)
        return ToolResult(status="ok", data={"n": args.n}, source="note")

    tools = (item_tool("note", note), item_tool("other", note))
    result, _, messages, trace = run_step(tmp_path, tools, [("note", 1), ("other", 9), ("note", 2), ("note", 1)],
                                          reply(tool_calls=[("submit_answer", {"cik": "1"})]))
    assert result.status == "finished" and sorted(order) == [1, 2, 9] and order.index(1) < order.index(2)
    repeat = [e for e in events(trace) if e["kind"] == "tool_call"][3]
    assert repeat["repeat_of"] == 1 and "same arguments as step 1" in repeat["result"]["warnings"][-1]
    assert [r["data"]["n"] for r in tool_results(messages)] == [1, 9, 2, 1]


def test_a_cancel_during_a_parallel_step_skips_later_calls_and_makes_no_further_model_call(tmp_path, workers):
    met, released = threading.Barrier(2, timeout=10), threading.Event()

    def wait(args, context):
        met.wait()  # the first wait call is running when the cancel comes
        released.wait(10)
        return ToolResult(status="ok", data={"n": args.n}, source="wait")

    def cancel(args, context):
        met.wait()
        context.stop.set()  # the user cancels while the step's tools run
        released.set()
        return ToolResult(status="ok", source="cancel")

    tools = (item_tool("wait", wait), item_tool("cancel", cancel))
    result, client, messages, trace = run_step(tmp_path, tools, [("wait", 1), ("cancel", 0), ("wait", 2)])
    assert result.status == "stopped" and result.steps == 1 and len(client.requests) == 1
    answers = tool_results(messages)
    assert [r["status"] for r in answers] == ["ok", "ok", "unavailable"]
    assert answers[2]["warnings"] == ["Not run: the run was cancelled."]
    assert [e["kind"] for e in events(trace)] == ["model_call", "tool_call", "tool_call", "tool_call", "cancelled"]


def test_a_ctrl_c_while_waiting_tells_the_other_workers_to_stop(workers):
    stop = threading.Event()

    def interrupted():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        at_once([interrupted, lambda: stop.wait(10)], stop)  # the second job ends only once stop is set
    assert stop.is_set()


def test_one_worker_runs_every_call_on_the_loops_own_thread_as_before(tmp_path):
    assert config.AGENT_WORKERS == 1  # tests/conftest.py
    threads = []

    def where(args, context):
        threads.append(threading.current_thread())
        return ToolResult(status="ok", data={"n": args.n}, source="where")

    tools = (item_tool("a", where), item_tool("b", where))
    result, _, _, trace = run_step(tmp_path, tools, [("a", 1), ("b", 2)],
                                   reply(tool_calls=[("submit_answer", {"cik": "1"})]))
    assert result.status == "finished" and threads == [threading.current_thread()] * 2
    assert [e["kind"] for e in events(trace)] == ["model_call", "tool_call", "tool_call", "model_call", "finish"]


def test_analysts_asked_in_one_step_work_at_once_and_hand_in_the_same_report(tmp_path, monkeypatch):
    t = team_tests

    def coordinator():
        return [t.PLAN, t.calls(("find_company", {"query": "AAPL"})), t.calls(
            ("ask_fundamentals", {"task": t.FUNDAMENTALS_TASK}), ("ask_filings", {"task": t.FILINGS_TASK})),
            t.coordinator_merge, t.resubmit]

    def fundamentals():
        return [t.fundamentals_financials, t.fundamentals_margin, t.fundamentals_submit]

    def filings():
        return [t.calls(("get_financials", {"cik": "320193"})),
                t.calls(("list_filings", {"cik": "320193", "forms": ["8-K"]})), t.filings_submit]

    def claims(result):
        return [(key, c.id, c.version, c.text, c.citations, c.status)
                for key, items in result.report.sections.items() for c in items]

    def run(folder, client):
        result = team.run(t.QUESTION, client, t.SETTINGS, make_context(tmp_path / folder),
                          trace_dir=tmp_path / folder / "traces")
        return result, [json.loads(line) for line in result.trace_path.read_text(encoding="utf-8").splitlines()]

    one, before = run("one", FakeClient(*coordinator()[:3], *fundamentals(), *filings(), *coordinator()[3:]))

    monkeypatch.setattr(config, "AGENT_WORKERS", 3)
    met = threading.Barrier(2, timeout=10)

    def meet(step):  # each analyst's first model call waits here for the other's
        def answer(messages):
            met.wait()
            return step(messages) if callable(step) else step
        return answer

    def role(request):
        tools = {tool["function"]["name"] for tool in request.get("tools") or []}
        return "filings" if "list_filings" in tools else "fundamentals" if "submit_findings" in tools else "coordinator"

    first, second = fundamentals(), filings()
    three, after = run("three", RoutedClient(role, coordinator=coordinator(), fundamentals=[meet(first[0]), *first[1:]],
                                             filings=[meet(second[0]), *second[1:]]))
    assert three.status == one.status == "finished" and claims(three) == claims(one) and not three.report.flags
    assert [e["seq"] for e in after] == list(range(1, len(after) + 1))

    def by_role(logged):
        return sorted((e["agent"], e["name"], e["result"]["status"]) for e in logged if e["kind"] == "tool_call")

    assert by_role(after) == by_role(before) and after[-1]["by_agent"] == before[-1]["by_agent"]
    asked = [e["name"] for e in after if e["kind"] == "tool_call" and e["agent"] == "coordinator"]
    assert asked == ["find_company", "ask_fundamentals", "ask_filings"]  # answered in the order asked
    assert f"- fundamentals analyst (finished, 3 model calls, 2 findings): {t.FUNDAMENTALS_TASK}" in three.markdown


def test_picks_are_researched_at_once_and_replaced_as_they_are_one_by_one(tmp_path, declared, monkeypatch):
    d = discover_tests

    def shortlist(workers):
        monkeypatch.setattr(config, "AGENT_WORKERS", workers)
        met = threading.Barrier(min(workers, 2), timeout=10)

        def pick(question, client, settings, context, trace):
            met.wait()
            cik = re.search(r"CIK (\d+)", question)[1]
            if cik == d.MEMBERS["AAPL"]:
                raise RuntimeError("boom")
            ticker = next(t for t, c in d.MEMBERS.items() if c == cik)
            return single_agent.run(question, FakeClient(*d.research(ticker, cik)), settings, context, trace=trace)

        client = FakeClient(d.spec(rank_by="revenue", filters=[{"metric": "revenue", "op": ">", "value": 0}], top_k=2))
        result = discover.run("Find big companies.", client, d.SETTINGS, make_context(tmp_path, cutoff=d.CUTOFF),
                              declared, research=pick, condition="B", trace_dir=tmp_path / f"traces-{workers}")
        logged = [json.loads(line) for line in result.trace_path.read_text(encoding="utf-8").splitlines()]
        return result, [(e["kind"], e["cik"]) for e in logged if e["kind"].startswith("research_")]

    one, _ = shortlist(1)
    three, research = shortlist(3)
    outcomes = [(c.cik, c.outcome) for c in three.candidates]
    assert outcomes == [(c.cik, c.outcome) for c in one.candidates] and three.counts == one.counts
    apple, jpm = d.MEMBERS["AAPL"], d.MEMBERS["JPM"]
    assert (apple, "research failed") in outcomes and (jpm, "picked") in outcomes
    # Both started before either ended, and they are recorded in rank order.
    assert research == [("research_start", apple), ("research_start", jpm), ("research_end", apple),
                        ("research_end", jpm)]



def test_nested_pools_share_model_call_slots_across_clients(workers):
    stop = threading.Event()
    width = 3
    total = width ** 2
    first_wave = threading.Barrier(width, timeout=10)
    lock = threading.Lock()
    active = high_water = started = 0

    def answer(messages):
        nonlocal active, high_water, started
        with lock:
            started += 1
            first = started <= width
            active += 1
            high_water = max(high_water, active)
        try:
            if first:
                first_wave.wait()
            time.sleep(0.05)
            return reply(messages[0]["content"])
        finally:
            with lock:
                active -= 1

    def branch(index):
        client = FakeClient(*([answer] * width))

        def ask(step):
            return create(client, messages=[{"role": "user", "content": f"{index}:{step}"}]).choices[0].message.content

        return at_once([lambda step=step: ask(step) for step in range(width)], stop)

    results = at_once([lambda index=index: branch(index) for index in range(width)], stop)
    assert results == [[f"{i}:{j}" for j in range(width)] for i in range(width)]
    assert started == total and high_water == width
