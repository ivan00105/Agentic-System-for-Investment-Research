from fake_llm import FakeClient
from sec_files import make_context
from test_agent_discover import CUTOFF, SETTINGS, spec

from research_assistant import config
from research_assistant.agents import discover, saved
from research_assistant.agents.acceptance import Acceptance, Verdict
from research_assistant.agents.trace import Trace
from research_assistant.data.universe import Member, Universe
from research_assistant.tools.result import ToolResult


def test_cancel_drops_the_pending_wave_and_preserves_the_full_ranking(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "AGENT_WORKERS", 3)
    rows = [{"rank": i, "cik": f"{i:010d}", "name": f"Company {i}", "tickers": [], "values": {}}
            for i in range(1, 9)]
    monkeypatch.setattr(Acceptance, "call", lambda *args: ToolResult(status="ok", data={
        "counts": {"screened": 10, "eligible": 9}, "candidates": rows}, source="fake SEC frames"))
    monkeypatch.setattr(Acceptance, "check", lambda *args: Verdict("pass", []))
    declared = Universe("Test list", "tests", "2025-06-01", "",
                        tuple(Member(f"T{i}", row["cik"], row["name"]) for i, row in enumerate(rows)))
    context = make_context(tmp_path, cutoff=CUTOFF)
    seen = []

    def stop_after_first_check(event):
        seen.append(event["kind"])
        if event["kind"] == "candidate":
            context.stop.set()

    def unexpected_research(*args, **kwargs):
        raise AssertionError("Cancellation started another research run")

    trace = Trace.new(tmp_path / "traces", echo=stop_after_first_check)
    result = discover.run("Find three companies", FakeClient(spec(top_k=3)), SETTINGS, context, declared,
                          research=unexpected_research, condition="B", trace=trace)
    assert result.status == "stopped" and "research_start" not in seen
    assert result.counts["checked"] == 1 and result.counts["researched"] == 0
    assert result.notes == ["Cancelled after checking 1 of 8 ranked candidates and returning 0 of the 3 requested picks."]
    report = saved.report(trace.path)["discover"]
    assert report["top_k"] == 3
    assert [c["outcome"] for c in report["candidates"]] == ["checked only", *(["not reached"] * 7)]
