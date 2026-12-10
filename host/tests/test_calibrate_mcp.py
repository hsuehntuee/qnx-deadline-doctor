# SPDX-License-Identifier: MIT
"""``ddoc calibrate`` checks and an end-to-end MCP session over stdio."""

import asyncio
import importlib.util
import json
import sys

import pytest

from ddoc.analyzer import analyze
from ddoc.calibrate import FAIL, PASS, WARN, calibrate
from ddoc.cli import main
from ddoc.model import TraceModel
from ddoc.synth import generate
from ddoc.traceprinter import parse_text


def _cal(text: str):
    return calibrate(analyze(TraceModel(parse_text(text))))


def _status(cal, ids: str) -> str:
    return next(c.status for c in cal.checks if c.ids == ids)


def test_calibrate_synthetic_trace_passes_but_is_flagged():
    cal = _cal(generate("inversion").text)
    assert _status(cal, "-") == WARN  # synthetic origin is never hidden
    for ids in ("A6", "A11", "A12", "A13", "A16-A19", "A22/A24", "A23/A25"):
        assert _status(cal, ids) == PASS, ids
    assert cal.worst == WARN
    assert ("COMM", "SND_PULSE_EXE") in {(c, n) for c, n, _ in cal.unmapped}


def test_calibrate_reports_missing_priorities_and_user_events():
    text = ("TRACE_CYCLES_PER_SEC:: 1000000000\n"
            "TRACE_CPU_NUM:: 1\n"
            "c:0x0000000000001000 CPU:00 THREAD  :THRUNNING     pid:7 tid:1\n"
            "c:0x0000000000002000 CPU:00 THREAD  :THREADY       pid:7 tid:1\n"
            "c:0x0000000000002000 CPU:00 THREAD  :THRUNNING     pid:8 tid:1\n"
            "c:0x0000000000003000 CPU:00 USRMYSTERY:EVENT_900 01 02\n")
    cal = _cal(text)
    assert _status(cal, "A12") == FAIL
    assert _status(cal, "A22/A24") == FAIL  # a user event, but no code 900 decoded
    assert cal.worst == FAIL
    assert any("class COMM" in c.title for c in cal.checks)


def test_calibrate_unparseable_output_fails(tmp_path, capsys):
    p = tmp_path / "weird.txt"
    p.write_text("TRACE_CYCLES_PER_SEC:: 1000\n[0.001] cpu0 thread 7/1 running\n", encoding="utf-8")
    assert main(["calibrate", str(p)]) == 1
    out = capsys.readouterr().out
    assert "[FAIL] A6" in out and "cpu0 thread 7/1 running" in out


def test_calibrate_cli_json(tmp_path, capsys):
    p = tmp_path / "s.txt"
    p.write_text(generate("hol").text, encoding="utf-8")
    assert main(["calibrate", str(p), "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["worst"] == WARN and d["histogram"] and d["checks"]


@pytest.mark.skipif(importlib.util.find_spec("mcp") is None, reason="optional mcp package not installed")
def test_mcp_server_over_stdio(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    res = generate("inversion")
    (tmp_path / "snap-1.txt").write_text(res.text, encoding="utf-8")
    (tmp_path / "snap-1.json").write_text(json.dumps(res.sidecar), encoding="utf-8")
    params = StdioServerParameters(command=sys.executable,
                                   args=["-m", "ddoc", "mcp", "--snap-dir", str(tmp_path)])

    async def session():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                names = {t.name for t in (await s.list_tools()).tools}
                assert names == {"list_snapshots", "analyze_snapshot", "thread_timeline",
                                 "ipc_transactions", "explain_finding"}
                snaps = await s.call_tool("list_snapshots", {})
                assert "snap-1" in snaps.content[0].text
                an = await s.call_tool("analyze_snapshot", {"path": "snap-1", "include_blame_tree": False})
                body = json.loads(an.content[0].text)
                assert body["misses"][0]["findings"][0]["kind"] == "PRIORITY_INVERSION"
                tl = await s.call_tool("thread_timeline", {"path": "snap-1", "thread": "sensor_srv",
                                                           "limit": 5})
                assert "RUNNING" in tl.content[0].text or "RECEIVE" in tl.content[0].text
                bad = await s.call_tool("thread_timeline", {"path": "snap-1", "thread": "nope"})
                assert getattr(bad, "is_error", None) or getattr(bad, "isError", None)
                assert "known threads" in bad.content[0].text

    asyncio.run(asyncio.wait_for(session(), timeout=60))


@pytest.mark.parametrize("scenario,expect", [("healthy", "none"), ("inversion", "PRIORITY_INVERSION"),
                                             ("hol", "HEAD_OF_LINE_BLOCKING"), ("preempt", "PREEMPTION")])
def test_analyze_expect(tmp_path, capsys, scenario, expect):
    p = tmp_path / "s.txt"
    p.write_text(generate(scenario).text, encoding="utf-8")
    assert main(["analyze", str(p), "--expect", expect]) == 0
    wrong = "PREEMPTION" if expect != "PREEMPTION" else "none"
    assert main(["analyze", str(p), "--expect", wrong]) == 4
    assert "FAIL" in capsys.readouterr().err
    assert main(["analyze", str(p), "--expect", "bogus"]) == 1
