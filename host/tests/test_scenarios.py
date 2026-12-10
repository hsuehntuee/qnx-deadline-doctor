# SPDX-License-Identifier: MIT
import json

import pytest

from ddoc import cli
from ddoc.analyzer import analyze
from ddoc.model import TraceModel
from ddoc.output.html import render_html
from ddoc.output.perfetto import render_perfetto
from ddoc.output.text import render_text
from ddoc.synth import SCENARIOS, generate
from ddoc.traceprinter import parse_text

EXPECTED_TOP = {
    "inversion": "PRIORITY_INVERSION",
    "hol": "HEAD_OF_LINE_BLOCKING",
    "preempt": "PREEMPTION",
}


def run(scenario, **kw):
    res = generate(scenario, **kw)
    an = analyze(TraceModel(parse_text(res.text, source=f"synth-{scenario}")), res.sidecar)
    return res, an


@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("seed", [1, 7])
def test_scenario_top_finding(scenario, seed):
    res, an = run(scenario, seed=seed)
    assert an.model.synthetic and "synth" in an.model.synthetic
    assert an.jobs, "no jobs reconstructed"
    if scenario == "healthy":
        assert not an.misses
        assert res.sidecar["trigger"]["kind"] == "manual"
        assert an.primary is None
        assert all(j.elapsed_us < 500 for j in an.jobs)
        return
    assert an.primary is not None and an.primary.is_trigger
    top = an.primary.top
    assert top is not None and top.kind == EXPECTED_TOP[scenario]
    assert top.confidence == "high"
    # the blame tree accounts for the whole job window
    assert an.primary.blame.ns == an.primary.job.elapsed_ns
    # reported elapsed (from the user event) agrees with the trace-derived window
    assert abs(an.primary.job.elapsed_us - an.primary.job.reported_elapsed_us) <= 1.0


def test_inversion_details():
    _, an = run("inversion")
    ja = an.primary
    inv = ja.top
    assert an.model.short(inv.culprits[0].thread) == "hog"
    assert inv.culprits[0].priority == 30
    assert any("_NTO_CHF_FIXED_PRIORITY" in e for e in inv.evidence)
    servers = [n for n, _ in ja.blame.walk() if n.kind == "blocked_on_server"]
    assert servers and an.model.short(servers[0].thread) == "sensor_srv"


def test_hol_blames_bulk_client():
    _, an = run("hol")
    top = an.primary.top
    assert an.model.short(top.culprits[0].thread) == "bulk_client"
    assert any(n.kind == "queued_behind" for n, _ in an.primary.blame.walk())


def test_preempt_blames_high_priority_hog():
    _, an = run("preempt")
    top = an.primary.top
    assert an.model.short(top.culprits[0].thread) == "hog" and top.culprits[0].priority == 70


def test_short_timestamps_with_wraparound():
    res, an = run("inversion", timestamp="short", start_cycles=(1 << 32) - 24_000_000)
    assert an.model.parsed.timestamp_bits == 32
    assert an.primary.top.kind == "PRIORITY_INVERSION"
    # the sidecar's 64-bit end_cycles still selects the trigger modulo 2^32
    assert an.primary.is_trigger


def test_trigger_without_sidecar_uses_snapshot_marker():
    res = generate("hol")
    an = analyze(TraceModel(parse_text(res.text)))
    assert an.primary is not None and an.primary is an.misses[0]
    assert an.snapshots


def test_outputs_render():
    _, an = run("inversion")
    text = render_text(an)
    assert "PRIORITY_INVERSION" in text and "SYNTHETIC" in text
    text.encode("ascii")  # terminal report stays ASCII-only (Windows consoles)
    page = render_html(an)
    assert page.startswith("<!doctype html>") and "<svg" in page and "PRIORITY_INVERSION" in page
    assert "http://" not in page.replace("http://www.w3.org", "")  # no external assets
    assert "prefers-color-scheme:dark" in page
    json.dumps(an.to_dict())  # JSON-serialisable


def test_html_renders_for_all_scenarios():
    for sc in SCENARIOS:
        _, an = run(sc)
        assert "</html>" in render_html(an)
        assert render_text(an)


def test_perfetto_json_valid_with_flows():
    _, an = run("hol")
    doc = json.loads(json.dumps(render_perfetto(an)))
    evs = doc["traceEvents"]
    phases = {e["ph"] for e in evs}
    assert {"M", "X", "i", "s", "f"} <= phases
    starts = {e["id"] for e in evs if e["ph"] == "s"}
    finishes = {e["id"] for e in evs if e["ph"] == "f"}
    assert starts and starts == finishes
    for e in evs:
        assert isinstance(e["pid"], int)
        if e["ph"] == "X":
            assert e["dur"] >= 0 and e["ts"] >= 0
    names = {e["args"]["name"] for e in evs if e["ph"] == "M" and e["name"] == "thread_name"}
    assert any(n.startswith("sensor_srv") for n in names)
    assert any(e["ph"] == "i" and e["name"] == "ddoc MISS" for e in evs)


def test_cli_end_to_end(tmp_path, capsys):
    trace = tmp_path / "snap-1.txt"
    side = tmp_path / "snap-1.json"
    assert cli.main(["synth", "inversion", "-o", str(trace), "--sidecar", str(side)]) == 0
    html_out, pf_out = tmp_path / "r.html", tmp_path / "r.json"
    rc = cli.main(["analyze", str(trace), "--html", str(html_out), "--perfetto", str(pf_out),
                   "--fail-on-miss"])
    assert rc == cli.EXIT_MISS
    out = capsys.readouterr().out
    assert "Snapshot : seq 1" in out  # sidecar auto-detected
    assert "PRIORITY_INVERSION" in out
    assert html_out.read_text(encoding="utf-8").count("<svg") >= 2
    assert json.loads(pf_out.read_text(encoding="utf-8"))["traceEvents"]
    assert cli.main(["analyze", str(trace), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["misses"][0]["findings"][0]["kind"] == "PRIORITY_INVERSION"
    assert data["trace"]["synthetic"]


def test_cli_errors(tmp_path, capsys):
    assert cli.main(["analyze", str(tmp_path / "missing.txt")]) == cli.EXIT_ERROR
    assert "no such file" in capsys.readouterr().err
    kev = tmp_path / "snap-2.kev"
    kev.write_bytes(b"\x00\x01binary")
    rc = cli.main(["analyze", str(kev), "--traceprinter", str(tmp_path / "nope")])
    assert rc == cli.EXIT_ERROR
    assert "traceprinter not found" in capsys.readouterr().err
    assert cli.main(["synth", "bogus"]) == cli.EXIT_ERROR
    assert cli.main([]) == cli.EXIT_USAGE


def test_trace_without_ddoc_events_warns():
    text = ("  TRACE_CYCLES_PER_SEC:: 1000000000\n"
            "c:0x0000000000000000 CPU:00 THREAD  :THRUNNING     pid:9 tid:1 priority:10\n"
            "c:0x0000000000001000 CPU:00 THREAD  :THREADY       pid:9 tid:1 priority:10\n")
    an = analyze(TraceModel(parse_text(text)))
    assert not an.jobs and any("libddoc" in w for w in an.warnings)
    assert "No deadline jobs" in render_text(an)
    assert "</html>" in render_html(an)


CONTRACT_TRACE = """  TRACE_CYCLES_PER_SEC:: 1000000000
c:0x0000000000000000 CPU:00 THREAD  :THRUNNING     pid:300 tid:4 priority:50
c:0x0000000000000100 CPU:00 USREVENT:EVENT:900, d0:0x40012301 d1:0x00000064
c:0x0000000000030000 CPU:00 USREVENT:EVENT:902, d0:0x40012301 d1:0x000000c4
c:0x0000000000030000 CPU:00 THREAD  :THRECEIVE     pid:300 tid:4 priority:50
c:0x0000000000030000 CPU:00 THREAD  :THRUNNING     pid:77 tid:2 priority:21
c:0x0000000000031000 CPU:00 USREVENT:EVENT:910 STR:"id=1073816321 name=loop budget_us=100 pid=300 tid=4"
c:0x0000000000031000 CPU:00 USREVENT:EVENT:903, d0:0x00000004 d1:0x40012301
"""


def test_register_from_ddocd_context_and_opaque_ids():
    # 910 is re-emitted by ddocd (pid 77): pid/tid must come from the string, not the emitter
    an = analyze(TraceModel(parse_text(CONTRACT_TRACE)))
    d = an.deadlines[0x40012301]
    assert d.thread == (300, 4) and d.name == "loop" and d.budget_us == 100
    assert len(an.deadlines) == 1
    assert an.primary is not None and an.primary.job.missed and an.primary.is_trigger
    assert "0x40012301" in render_text(an)


def test_sidecar_cycles_per_sec_fallback_and_deadlines(tmp_path):
    text = CONTRACT_TRACE.replace("  TRACE_CYCLES_PER_SEC:: 1000000000\n", "")
    trace = tmp_path / "snap-4.txt"
    trace.write_text(text, encoding="utf-8")
    (tmp_path / "snap-4.json").write_text(json.dumps({
        "seq": 4, "kev": "snap-4.kev", "post_ms": 20, "ring_kbytes": 8192,
        "cycles_per_sec": 2_000_000_000, "cpus": 2,
        "deadlines": [{"id": 0x40012301, "name": "loop", "pid": 300, "tid": 4, "budget_us": 100}],
        "trigger": {"kind": "miss", "deadline_id": 0x40012301, "end_cycles": 0x30000},
        "time": "2026-12-01T00:00:00Z"}), encoding="utf-8")
    from ddoc.analyzer import analyze_path
    an = analyze_path(trace)
    assert an.model.cycles_per_sec == 2_000_000_000 and an.model.cpu_count == 2
    assert an.primary.job.elapsed_ns == (0x30000 - 0x100) // 2
    assert not any("assuming 1 cycle" in w for w in an.warnings)


def test_manual_snapshot_sidecar_does_not_claim_a_trigger():
    res = generate("inversion")
    side = dict(res.sidecar, trigger={"kind": "manual"})
    an = analyze(TraceModel(parse_text(res.text)), side)
    assert an.misses and an.primary is an.misses[0] and not an.primary.is_trigger
    assert "trigger=manual" in render_text(an)
