# SPDX-License-Identifier: MIT
"""host/tools/repeat_summary.py: parsing of qemu/repeat.sh logs and the aggregates."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("repeat_summary", ROOT / "host" / "tools" / "repeat_summary.py")
rs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rs)

PIPELINE = """\
+ ssh -i ~/.ssh/id_ed25519 -o Port=2224 root@127.0.0.1 S=pipeline; rm -rf /tmp/ddoc/$S; cd ddoc && ./run_demo.sh -s -t 10 -d /tmp/ddoc/$S $S
av_control: done: cycles=10000 misses=2500 (25.00%) max=9000us budget=800us
RESULT scenario=pipeline misses=2500 new_snapshots=2 ring=recording
+ env PYTHONPATH=/r/host/src python3 -m ddoc analyze /r/snaps/pipeline/snap-1.kev --html /r/snaps/pipeline/snap-1.html
snap-1.kev is not a check line here
+ env PYTHONPATH=/r/host/src python3 -m ddoc check /r/snaps/pipeline --expect PRIORITY_INVERSION
snap-1.kev               4 misses  PRIORITY_INVERSION 4
snap-2.kev              51 misses  PRIORITY_INVERSION 40, RELEASE_LATENCY 10, SLOW_SERVER 1
expect PRIORITY_INVERSION: PASS (PRIORITY_INVERSION in 44/55 misses; 2 snapshot(s))
"""

PIPELINE_FAIL = """\
av_control: done: cycles=10000 misses=2000 (20.00%) max=9000us budget=800us
+ env PYTHONPATH=/r/host/src python3 -m ddoc check /r/snaps/pipeline --expect PRIORITY_INVERSION
snap-1.kev              10 misses  RELEASE_LATENCY 6, PRIORITY_INVERSION 4
expect PRIORITY_INVERSION: FAIL (RELEASE_LATENCY in 6/10 misses; 1 snapshot(s))
"""

HEALTHY = """\
ctrl_loop: done: cycles=10000 misses=40 (0.40%) max=3000us budget=800us
+ env PYTHONPATH=/r/host/src python3 -m ddoc check /r/snaps/healthy --expect-absent interference
snap-1.kev               3 misses  RELEASE_LATENCY 3
snap-2.kev              10 misses  RELEASE_LATENCY 8, SLOW_SERVER 1
expect absent interference: PASS (13 miss(es); top findings: RELEASE_LATENCY x11, SLOW_SERVER x1)
"""

HEALTHY_BLAME = """\
ctrl_loop: done: cycles=10000 misses=60 (0.60%) max=3000us budget=800us
+ env PYTHONPATH=/r/host/src python3 -m ddoc check /r/snaps/healthy --expect-absent interference
snap-1.kev              20 misses  RELEASE_LATENCY 18, PREEMPTION 2
expect absent interference: FAIL (20 miss(es); top findings: PREEMPTION x2, RELEASE_LATENCY x18)
"""


@pytest.fixture()
def campaign(tmp_path):
    r1, r2 = tmp_path / "run-01", tmp_path / "run-02"
    for d in (r1, r2):
        d.mkdir()
    (r1 / "scenario-pipeline.log").write_text(PIPELINE, encoding="utf-8")
    (r1 / "scenario-healthy.log").write_text(HEALTHY, encoding="utf-8")
    (r2 / "scenario-pipeline.log").write_text(PIPELINE_FAIL, encoding="utf-8")
    (r2 / "scenario-healthy.log").write_text(HEALTHY_BLAME, encoding="utf-8")
    (r1 / "host-load.txt").write_text(
        "2026-12-10T17:00:00+08:00 healthy start load average: 0.20, 0.30, 0.40\n"
        "2026-12-10T17:00:30+08:00 healthy end load average: 0.90, 0.40, 0.40\n"
        "2026-12-10T17:00:30+08:00 healthy wincpu mean=31.5 max=60.0 n=15\n"
        "2026-12-10T17:00:31+08:00 pipeline start load average: 0.50, 0.30, 0.40\n", encoding="utf-8")
    (r2 / "host-load.txt").write_text(
        "2026-12-10T17:10:00+08:00 healthy start load average: 2.50, 1.00, 0.40\n"
        "2026-12-10T17:10:20+08:00 healthy FOREIGN_QEMU: another qemu-system was running\n", encoding="utf-8")
    (r1 / "gates.txt").write_text("pipeline: [bringup]   -> PASS RESULT ...\n"
                                  "healthy: [bringup]   -> PASS RESULT ...\n", encoding="utf-8")
    return tmp_path


def test_parse_fault_log(tmp_path):
    p = tmp_path / "scenario-pipeline.log"
    p.write_text(PIPELINE, encoding="utf-8")
    r = rs.parse_log(p)
    assert (r["cycles"], r["misses"]) == (10000, 2500)
    assert (r["mode"], r["expect"]) == ("expect", "PRIORITY_INVERSION")
    assert r["snapshots"] == 2 and r["analyzed"] == 55   # the analyze section is not counted
    assert (r["expected_hits"], r["with_finding"]) == (44, 55)
    assert r["gate"] and r["consistent"]


def test_failed_gate_still_counts_expected_cause(tmp_path):
    p = tmp_path / "scenario-pipeline.log"
    p.write_text(PIPELINE_FAIL, encoding="utf-8")
    r = rs.parse_log(p)
    assert not r["gate"]
    assert (r["expected_hits"], r["with_finding"]) == (4, 10)


def test_healthy_gate_rules(tmp_path):
    p = tmp_path / "scenario-healthy.log"
    p.write_text(HEALTHY_BLAME, encoding="utf-8")
    r = rs.parse_log(p)
    assert (r["blamed"], r["analyzed"]) == (2, 20) and not r["gate"]
    # over 2 % late jobs fails even when nothing is blamed
    p.write_text(HEALTHY.replace("misses=40 (0.40%)", "misses=300 (3.00%)"), encoding="utf-8")
    assert not rs.parse_log(p)["gate"]


def test_aggregate_and_render(campaign, capsys):
    out = campaign / "s.json"
    assert rs.main([str(campaign), "--json", str(out)]) == 0
    txt = capsys.readouterr().out
    agg = json.loads(out.read_text(encoding="utf-8"))["scenarios"]
    p = agg["pipeline"]
    assert p["runs"] == 2 and p["gate_pass"] == 1 and p["failed_runs"] == ["run-02"]
    assert p["expected_pooled"] == {"hits": 48, "analyzed": 65, "share": 48 / 65}
    assert p["late_rate"]["min"] == 0.2 and p["late_rate"]["max"] == 0.25
    assert p["late_pooled"]["misses"] == 4500
    h = agg["healthy"]
    assert h["false_blame_pooled"] == {"blamed": 2, "analyzed": 33, "rate": 2 / 33}
    assert h["runs_with_false_blame"] == 1 and h["gate_pass"] == 1
    assert h["bringup_gate_mismatch"] == []
    assert "48/65 (73.8%)" in txt and "2/33 (6.1%)" in txt
    assert "Gates: 2/4 scenario runs PASS" in txt
    assert "FOREIGN_QEMU" in txt and "median 0.50" in txt
    assert "Windows total CPU % during each scenario run (mean of 2 s samples): min 31.5" in txt


def test_reproduces_fresh_clone_run():
    d = ROOT / "docs" / "results" / "2vcpu-fresh-clone"
    if not d.is_dir():
        pytest.skip("no committed fresh-clone logs")
    agg = rs.aggregate(rs.collect(d))
    want = {"pipeline": (170, 208), "inversion": (193, 211), "hol": (206, 214),
            "preempt": (193, 209), "condvar": (198, 212)}
    for s, (x, y) in want.items():
        assert (agg[s]["expected_pooled"]["hits"], agg[s]["expected_pooled"]["analyzed"]) == (x, y), s
    late = {s: round(100 * a["late_pooled"]["rate"], 2) for s, a in agg.items()}
    assert late == {"pipeline": 27.80, "inversion": 27.36, "hol": 29.19, "preempt": 8.79,
                    "condvar": 25.08, "healthy": 0.39, "pipeline-ok": 0.91, "condvar-ok": 0.91}
    assert all(a["gate_pass"] == 1 for a in agg.values())
    assert all(a["false_blame_pooled"]["blamed"] == 0 for a in agg.values() if a["mode"] == "absent")


def test_owner_check_line_is_pooled(tmp_path):
    log = PIPELINE.replace(
        "expect PRIORITY_INVERSION: PASS",
        "mutex owner confirmed by the kernel trace in 43 of 44 mutex waits blamed "
        "(SYNC_MUTEX_LOCK owner field); 1 differs\nexpect PRIORITY_INVERSION: PASS")
    for run in ("run-01", "run-02"):
        d = tmp_path / run
        d.mkdir()
        (d / "scenario-pipeline.log").write_text(log, encoding="utf-8")
    rows = rs.collect(tmp_path)
    assert rows[0]["owner_check"] == {"confirmed": 43, "waits": 44, "differs": 1}
    agg = rs.aggregate(rows)
    assert agg["pipeline"]["owner_check_pooled"] == {"confirmed": 86, "waits": 88, "differs": 2}
    assert "in 86 of 88 mutex waits blamed, 2 differ" in rs.render(tmp_path, rows, agg)
