# SPDX-License-Identifier: MIT
"""Regression tests for crashes found by host/tools/fuzz_trace.py (damaged real traces)."""

import gzip
import json
from pathlib import Path

import pytest

from ddoc.analyzer import analyze_path
from ddoc.output.html import render_html
from ddoc.output.perfetto import write_perfetto
from ddoc.output.text import render_text
from ddoc.snapshot import normalize_sidecar
from ddoc.traceprinter import parse_text

DATA = Path(__file__).parent / "data" / "qnx800-qemu"


def _window(tmp_path: Path, side: dict | str | None, n: int = 4000) -> Path:
    lines = gzip.open(DATA / "inversion" / "snap-1.txt.gz", "rt").read().splitlines(True)
    hdr = [l for l in lines[:40] if not l.startswith(("c:", "t:"))]
    body = [l for l in lines if l.startswith(("c:", "t:", " "))]
    p = tmp_path / "snap-1.txt"
    p.write_text("".join(hdr + body[20000:20000 + n]))
    if side is not None:
        (tmp_path / "snap-1.json").write_text(side if isinstance(side, str) else json.dumps(side))
    return p


def _all_outputs(an, tmp_path):
    render_text(an, max_misses=3)
    render_html(an)
    write_perfetto(an, str(tmp_path / "p.json"), around_miss_ms=5)
    json.dumps(an.to_dict())


@pytest.mark.parametrize("side", [
    {"seq": 1, "trigger": 7},                                   # fuzz: 'int' has no .get
    {"seq": 1, "deadlines": 3},                                 # fuzz: 'int' not iterable
    {"seq": 1, "deadlines": [5, {"id": "x", "name": 4}], "trigger": {"deadline_id": "1"}},
    {"seq": 1, "cycles_per_sec": 0, "cpus": -2},
    {"seq": 1, "cycles_per_sec": 2 ** 70, "trigger": {"kind": 5, "end_cycles": -1}},
    "{not json",
])
def test_hostile_sidecar_degrades(tmp_path, side):
    an = analyze_path(_window(tmp_path, side))
    _all_outputs(an, tmp_path)


def test_normalize_sidecar_keeps_good_fields():
    s = normalize_sidecar({"seq": 3, "cpus": 2, "time": "t", "trigger": {"kind": "miss", "pid": 5, "x": 1},
                           "deadlines": [{"id": 1, "name": "a", "budget_us": 800}], "extra": [1]})
    assert s["seq"] == 3 and s["trigger"] == {"kind": "miss", "pid": 5, "x": 1}
    assert s["deadlines"] == [{"id": 1, "name": "a", "budget_us": 800}] and s["extra"] == [1]


def test_zero_cycles_per_sec_header_is_ignored():
    """fuzz: ZeroDivisionError in parse_lines with `TRACE_CYCLES_PER_SEC:: 0`."""
    pt = parse_text("TRACE_CYCLES_PER_SEC:: 0\n -- KERNEL EVENTS -- \n"
                    "c:0x0000000000001000 CPU:00 THREAD          :THRUNNING          pid:1 tid:1 priority:10\n")
    assert pt.cycles_per_sec > 0 and pt.events


def test_latency_chart_with_zero_latencies(tmp_path):
    """fuzz: ZeroDivisionError in the HTML latency chart when every job took 0 us."""
    hdr = "TRACE_CYCLES_PER_SEC:: 1000000000\nTRACE_CPU_NUM:: 1\n -- KERNEL EVENTS -- \n"
    ev = []
    for i in range(3):
        t = 0x100000 + i * 0x1000
        ev.append(f"c:0x{t:016x} CPU:00 USREVENT        :EVENT:900 d0:0x1 d1:0x0\n")
        ev.append(f"c:0x{t:016x} CPU:00 USREVENT        :EVENT:901 d0:0x1 d1:0x0\n")
    p = tmp_path / "z.txt"
    p.write_text(hdr + "".join(ev))
    render_html(analyze_path(p))
