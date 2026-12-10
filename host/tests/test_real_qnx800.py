# SPDX-License-Identifier: MIT
"""Regression tests on REAL QNX 8.0 kernel traces.

host/tests/data/qnx800-qemu/<scenario>/snap-1.txt.gz are snapshots that ddocd froze on
QNX SDP 8.0 (8.0.0, x86_64, 2 vCPUs, QEMU/KVM under WSL2) while run_demo.sh ran each
demo scenario on 2026-11-24, converted with the SDP's traceprinter (default format) and
gzipped. The .json files are the sidecars ddocd wrote.
"""

import collections
from pathlib import Path

import pytest

from ddoc.analyzer import INTERFERENCE_KINDS, analyze_path
from ddoc.calibrate import FAIL, PASS, calibrate
from ddoc.semantics import Kind
from ddoc.traceprinter import parse_text

DATA = Path(__file__).parent / "data" / "qnx800-qemu"
EXPECTED = {
    "inversion": "PRIORITY_INVERSION",
    "hol": "HEAD_OF_LINE_BLOCKING",
    "preempt": "PREEMPTION",
}


@pytest.fixture(scope="module")
def analyses():
    return {s: analyze_path(DATA / s / "snap-1.txt.gz") for s in ("healthy", *EXPECTED)}


@pytest.mark.parametrize("scenario,kind", sorted(EXPECTED.items()))
def test_real_trace_trigger_diagnosis(analyses, scenario, kind):
    an = analyses[scenario]
    assert an.model.synthetic is None                      # a real capture
    assert an.model.parsed.header["TRACE_SYS_RELEASE"] == "8.0.0"
    assert an.primary is not None and an.primary.is_trigger  # sidecar end_cycles matched
    assert an.primary.top.kind == kind
    assert an.primary.top.confidence == "high"


@pytest.mark.parametrize("scenario,kind", sorted(EXPECTED.items()))
def test_real_trace_every_miss_agrees(analyses, scenario, kind):
    tops = collections.Counter(ja.top.kind for ja in analyses[scenario].misses if ja.top)
    assert tops.most_common(1)[0][0] == kind
    assert tops[kind] == sum(tops.values())


def test_real_trace_details(analyses):
    inv = analyses["inversion"].primary.top
    assert inv.culprits[0].priority == 30                    # hog
    assert any("_NTO_CHF_FIXED_PRIORITY" in e for e in inv.evidence)
    hol = analyses["hol"].primary.top
    assert "bulk_client" in analyses["hol"].model.short(hol.culprits[0].thread)
    pre = analyses["preempt"].primary.top
    assert pre.culprits[0].priority == 70


def test_real_trace_healthy_has_no_interference(analyses):
    an = analyses["healthy"]
    assert all(ja.top.kind not in INTERFERENCE_KINDS for ja in an.misses if ja.top)
    st = an.stats[0]
    assert st.jobs > 100 and st.misses / st.jobs < 0.02


def test_real_trace_calibration_has_no_fail(analyses):
    cal = calibrate(analyses["inversion"])
    status = {c.ids: c.status for c in cal.checks}
    assert cal.worst != FAIL
    for ids in ("A4", "A5", "A6", "A6/A7", "A11", "A12", "A13", "A14", "A16-A19", "A21",
                "A22/A24", "A23/A25"):
        assert status[ids] == PASS, ids


# --- individual lines copied from real QNX 8.0.0 traceprinter output ---------------
HDR = "TRACE_CYCLES_PER_SEC:: 2987933125\nTRACE_CPU_NUM:: 2\n -- KERNEL EVENTS -- \n"


def test_qnx800_wide_t_timestamps_are_not_32bit():
    pt = parse_text(HDR + "t:0x45e8f96d4d CPU:00 THREAD          :THRUNNING          "
                          "pid:1462294 tid:2 priority:40 policy:1\n")
    assert pt.timestamp_bits == 64 and pt.events[0].cycles == 0x45E8F96D4D
    assert pt.events[0].args["priority"] == 40


def test_qnx800_new_states_and_events():
    pt = parse_text(HDR + (
        "t:0x45ef3f1ec9 CPU:00 THREAD          :THMUON_MUTEX       pid:1 tid:9 priority:10 policy:2\n"
        "t:0x45eed51adb CPU:01 COMM            :MSG_ERROR          tid:1 pid:1429525\n"
        "t:0x45e9a775ed CPU:00 INTERRUPT       :INT_DELIVER       intr_id:0x80010000(2147549184)\n"
        "t:0x45e9a92803 CPU:00 THREAD          :THINTR             pid:1 tid:5 priority:254 policy:8\n"))
    ev = {e.name: e for e in pt.events}           # events are re-sorted by timestamp
    muon, err, deliver, intr = ev["THMUON_MUTEX"], ev["MSG_ERROR"], ev["INT_DELIVER"], ev["THINTR"]
    assert muon.kind is Kind.THREAD_STATE and muon.sem.state == "MUON_MUTEX"
    assert err.kind is Kind.IPC_REPLY and err.args["pid"] == 1429525
    assert deliver.kind is Kind.INT_DELIVER
    assert intr.sem.state == "INTR"


def test_qnx800_continuation_lines_and_string_user_event():
    pt = parse_text(HDR + (
        "t:0x45e9e4250d CPU:00 KER_CALL        :TIMER_TIMEOUT/75  \n"
        "                        id:2\n"
        "       event->sigev_notify:0\n"
        "event->sigev_notify_function_p:0x00000000\n"
        "                     msg[0]:\"\" (0x00000000 0x00100000 0x000000cb)\n"
        "t:0x4609330e41 CPU:00 USREVENT        :EVENT:910          "
        "STR:\"id=1 name=ctrl_loop budget_us=500 pid=1544218 tid=1\", d0:0x313d6469 d1:0x6d616e20\n"
        "t:0x46098deb23 CPU:00 USREVENT        :EVENT:900         , d0:0x00000001 d1:0x000001f4\n"))
    assert pt.lines_unparsed == 0
    kc, reg, beg = pt.events
    assert kc.args["kcall"] == 75 and kc.args["id"] == 2
    assert reg.code == 910 and reg.args["str"].startswith("id=1 name=ctrl_loop")
    assert "d0" not in reg.args                     # raw payload words are not data
    assert (beg.code, beg.args["d0"], beg.args["d1"]) == (900, 1, 500)


def test_perfetto_around_miss_is_small_and_consistent(tmp_path, analyses):
    import json
    from ddoc.output.perfetto import write_perfetto
    full, focus = tmp_path / "full.json", tmp_path / "focus.json"
    write_perfetto(analyses["inversion"], str(full))
    write_perfetto(analyses["inversion"], str(focus), around_miss_ms=1)
    assert focus.stat().st_size < full.stat().st_size / 5
    ev = json.loads(focus.read_text())["traceEvents"]
    names = [e["args"]["name"] for e in ev if e.get("name") == "process_name"]
    assert any("LATE TASK" in n and "ctrl_loop" in n for n in names)
    assert any("in blame chain" in n and "hog" in n for n in names)
    flows = [e for e in ev if e.get("ph") in ("s", "f")]
    ids = [e["id"] for e in flows]
    assert flows and all(ids.count(i) == 2 for i in ids)        # no dangling arrow ends
    misses = [e for e in ev if e.get("ph") == "X" and e["name"].startswith("MISS:")]
    assert misses and len({e["tid"] for e in misses}) >= 1


def test_mcp_ipc_window_filter(tmp_path):
    import shutil
    from ddoc.mcp_server import DdocTools
    shutil.copy(DATA / "inversion" / "snap-1.txt.gz", tmp_path / "snap-1.txt.gz")
    shutil.copy(DATA / "inversion" / "snap-1.json", tmp_path / "snap-1.json")
    t = DdocTools(tmp_path)
    allx = t.ipc_transactions("snap-1.txt.gz", thread="ctrl_loop", limit=1000)
    win = t.ipc_transactions("snap-1.txt.gz", thread="ctrl_loop", start_ms=202.0, end_ms=204.1)
    assert 0 < len(win) < len(allx)
    assert win[0]["server_label"].startswith("sensor_srv") and win[0]["send_blocked_us"] > 1000


def test_real_pipeline_mutex_inversion():
    """AV pipeline on QNX 8.0: world-model mutex created with PTHREAD_PRIO_NONE."""
    an = analyze_path(DATA / "pipeline" / "snap-2.txt.gz")
    top = an.primary.top
    assert an.primary.is_trigger and top.kind == "PRIORITY_INVERSION" and top.confidence == "high"
    assert "mutex held by av_fusion/fusion-worker" in top.explanation
    assert top.culprits[0].priority == 30                            # the diagnostics burst
    assert any("PTHREAD_PRIO_NONE" in e for e in top.evidence)
    holders = [n for n, _ in an.primary.blame.walk() if n.kind == "blocked_on_mutex"]
    assert holders and an.model.short(holders[0].thread) == "av_fusion/fusion-worker"
    tops = collections.Counter(ja.top.kind for ja in an.misses if ja.top)
    assert tops["PRIORITY_INVERSION"] >= 0.95 * sum(tops.values())


def test_mutex_owner_is_the_waker():
    """The thread running when a MUTEX waiter becomes READY is the lock owner."""
    text = HDR + (
        "c:0x0000000000001000 CPU:00 THREAD          :THRUNNING          pid:10 tid:2 priority:20 policy:1\n"
        "c:0x0000000000002000 CPU:00 THREAD          :THREADY            pid:10 tid:2 priority:20 policy:1\n"
        "c:0x0000000000002000 CPU:00 THREAD          :THRUNNING          pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000002100 CPU:00 THREAD          :THMUTEX            pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000002100 CPU:00 THREAD          :THRUNNING          pid:30 tid:1 priority:30 policy:1\n"
        "c:0x0000000000009000 CPU:00 THREAD          :THNANOSLEEP        pid:30 tid:1 priority:30 policy:1\n"
        "c:0x0000000000009000 CPU:00 THREAD          :THRUNNING          pid:10 tid:2 priority:20 policy:1\n"
        "c:0x0000000000009100 CPU:00 THREAD          :THREADY            pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000009100 CPU:00 THREAD          :THREADY            pid:10 tid:2 priority:20 policy:1\n"
        "c:0x0000000000009100 CPU:00 THREAD          :THRUNNING          pid:20 tid:1 priority:60 policy:1\n")
    from ddoc.analyzer import Analyzer
    from ddoc.ipc import reconstruct
    from ddoc.model import TraceModel
    m = TraceModel(parse_text(text))
    wait = next(iv for iv in m.timeline((20, 1)).items if iv.state == "MUTEX")
    assert m.wakers[((20, 1), wait.end)] == (10, 2)
    a = Analyzer(m, reconstruct(m))
    nodes = a.blame((20, 1), wait.start, wait.end)
    mut = [n for n in nodes if n.kind == "blocked_on_mutex"][0]
    assert mut.thread == (10, 2)
    kinds = {c.kind: c for c in mut.children}
    assert kinds["preempted_by"].thread == (30, 1)                   # holder preempted by prio 30


def test_real_smp4_unpinned_inversion():
    """4 vCPUs, nothing pinned, four hogs: the late task migrates across all CPUs."""
    an = analyze_path(Path(__file__).parent / "data" / "qnx800-qemu-smp4" / "inversion-unpinned" / "snap-2.txt.gz")
    assert an.model.cpu_count == 4
    late = an.primary.thread
    assert len({iv.cpu for iv in an.model.timeline(late).items if iv.state == "RUNNING"}) >= 2
    assert an.primary.top.kind == "PRIORITY_INVERSION"
    tops = collections.Counter(ja.top.kind for ja in an.misses if ja.top)
    assert tops["PRIORITY_INVERSION"] >= 0.9 * sum(tops.values())


def test_migrating_thread_blames_lowest_priority_runner():
    """A READY thread that runs on CPU 0 and 1 is kept off the CPU by the lowest-priority
    running thread among them (prio 30 on CPU 1), not by whatever runs on the CPU where its
    READY was logged (prio 70 on CPU 0)."""
    t = HDR + "".join(
        f"c:0x{c:016x} CPU:{cpu:02d} THREAD          :{st:<18} pid:{pid} tid:1 priority:{p} policy:1\n"
        for c, cpu, st, pid, p in [
            (0x010000000, 0, "THRUNNING", 5, 60), (0x100001000, 1, "THRUNNING", 6, 30),
            (0x140000000, 0, "THREADY", 5, 60), (0x140000000, 0, "THRUNNING", 7, 70),
            (0x180000000, 1, "THREADY", 6, 30), (0x180000000, 1, "THRUNNING", 5, 60),
            (0x1c0000000, 1, "THREADY", 5, 60), (0x1c0000000, 1, "THRUNNING", 6, 30),
        ])
    from ddoc.analyzer import Analyzer
    from ddoc.ipc import reconstruct
    from ddoc.model import TraceModel
    m = TraceModel(parse_text(t))
    ready = next(iv for iv in m.timeline((5, 1)).items if iv.state == "READY" and iv.cpu == 0)
    assert m.cpus_used((5, 1), ready.start, ready.end) == {0, 1}
    nodes = Analyzer(m, reconstruct(m)).blame((5, 1), ready.start, ready.end)
    pre = [n for n in nodes if n.kind == "preempted_by"]
    assert pre and pre[0].thread == (6, 1) and pre[0].priority == 30


def test_cli_check_judges_all_snapshots(capsys):
    from ddoc.cli import main
    d = DATA / "pipeline"
    assert main(["check", str(d), "--expect", "PRIORITY_INVERSION"]) == 0
    assert main(["check", str(d), "--expect", "PREEMPTION"]) == 4
    assert main(["check", str(d), "--expect-absent", "interference"]) == 4
    assert main(["check", str(DATA / "healthy"), "--expect-absent", "interference"]) == 0
    out = capsys.readouterr().out
    assert "snap-2.txt.gz" in out and "expect PRIORITY_INVERSION: PASS" in out


def test_real_condvar_inversion():
    """cv_offload on QNX 8.0: the planner (60) waits on a condvar for a prio-20 worker
    that a prio-30 hog preempts. The signaller is found and blamed through the condvar."""
    an = analyze_path(DATA / "condvar" / "snap-3.txt.gz")
    tops = collections.Counter(ja.top.kind for ja in an.misses if ja.top)
    assert tops["PRIORITY_INVERSION"] >= 0.9 * sum(tops.values())
    pi = next(ja for ja in an.misses if ja.top and ja.top.kind == "PRIORITY_INVERSION")
    assert "condition variable" in pi.top.explanation and "path-worker" in pi.top.explanation
    assert pi.top.culprits[0].priority == 30
    assert "no owner" in pi.top.fix_hint
    cv = [n for n, _ in pi.blame.walk() if n.kind == "condvar_wait"]
    assert cv and an.model.short(cv[0].thread) == "cv_offload/path-worker"
    assert any(c.kind == "preempted_by" for c in cv[0].children)


def test_real_condvar_ok_has_no_interference():
    """Same program with the worker at the planner's priority: no other thread is blamed."""
    an = analyze_path(DATA / "condvar-ok" / "snap-4.txt.gz")
    assert not [ja for ja in an.misses if ja.top and ja.top.kind in INTERFERENCE_KINDS]


def test_condvar_signaller_is_the_waker():
    """CONDVAR -> MUTEX (re-acquire) or -> READY: the thread on the CPU then signalled it."""
    text = HDR + (
        "c:0x0000000000001000 CPU:00 THREAD          :THRUNNING          pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000001100 CPU:00 THREAD          :THCONDVAR          pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000001100 CPU:00 THREAD          :THRUNNING          pid:30 tid:1 priority:30 policy:1\n"
        "c:0x0000000000005000 CPU:00 THREAD          :THNANOSLEEP        pid:30 tid:1 priority:30 policy:1\n"
        "c:0x0000000000005000 CPU:00 THREAD          :THRUNNING          pid:20 tid:2 priority:20 policy:1\n"
        "c:0x0000000000006000 CPU:00 THREAD          :THMUTEX            pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000006100 CPU:00 THREAD          :THREADY            pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000006100 CPU:00 THREAD          :THREADY            pid:20 tid:2 priority:20 policy:1\n"
        "c:0x0000000000006100 CPU:00 THREAD          :THRUNNING          pid:20 tid:1 priority:60 policy:1\n")
    from ddoc.analyzer import Analyzer
    from ddoc.ipc import reconstruct
    from ddoc.model import TraceModel
    m = TraceModel(parse_text(text))
    wait = next(iv for iv in m.timeline((20, 1)).items if iv.state == "CONDVAR")
    assert m.wakers[((20, 1), wait.end)] == (20, 2)
    nodes = Analyzer(m, reconstruct(m)).blame((20, 1), wait.start, wait.end)
    cv = [n for n in nodes if n.kind == "condvar_wait"]
    assert cv and cv[0].thread == (20, 2)


def test_split_condvar_wait_still_finds_the_signaller():
    """Fresh-clone run: one CONDVAR wait recorded as two intervals (the waiter migrated CPUs);
    the signaller is logged only at the end of the second one."""
    text = HDR + (
        "c:0x0000000000001000 CPU:00 THREAD          :THRUNNING          pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000001100 CPU:00 THREAD          :THCONDVAR          pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000001100 CPU:00 THREAD          :THRUNNING          pid:20 tid:2 priority:20 policy:1\n"
        "c:0x0000000000003000 CPU:01 THREAD          :THCONDVAR          pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000006000 CPU:00 THREAD          :THMUTEX            pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000006100 CPU:00 THREAD          :THREADY            pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000006100 CPU:00 THREAD          :THREADY            pid:20 tid:2 priority:20 policy:1\n"
        "c:0x0000000000006100 CPU:00 THREAD          :THRUNNING          pid:20 tid:1 priority:60 policy:1\n")
    from ddoc.analyzer import Analyzer
    from ddoc.ipc import reconstruct
    from ddoc.model import TraceModel
    m = TraceModel(parse_text(text))
    first = next(iv for iv in m.timeline((20, 1)).items if iv.state == "CONDVAR")
    assert m.timeline((20, 1)).run_end(first) > first.end
    nodes = Analyzer(m, reconstruct(m)).blame((20, 1), first.start, first.end)
    assert [n.thread for n in nodes if n.kind == "condvar_wait"] == [(20, 2)]


def test_lower_priority_runner_is_platform_latency_not_preemption():
    """A prio-60 task READY while only prio-21 threads run is not preempted by them."""
    from ddoc.analyzer import BlameNode, Job
    from ddoc.ipc import reconstruct
    from ddoc.model import TraceModel
    from ddoc.analyzer import Analyzer
    m = TraceModel(parse_text(HDR + "c:0x0000000000001000 CPU:00 THREAD          :THRUNNING          pid:20 tid:1 priority:60 policy:1\n"))
    root = BlameNode("job", ns=100_000, thread=(20, 1))
    root.add(BlameNode("preempted_by", ns=60_000, depth=0, thread=(9, 1), priority=21,
                       victim=(20, 1), victim_priority=60))
    root.add(BlameNode("self_execution", ns=40_000, depth=0, thread=(20, 1), priority=60))
    job = Job(deadline_id=1, thread=(20, 1), t_begin=0, t_end=100_000, budget_us=50,
              end_cycles=0, reported_elapsed_us=100, missed=True)
    findings, _ = Analyzer(m, reconstruct(m)).classify(root, (20, 1), 60, job)
    kinds = [f.kind for f in findings]
    assert "PREEMPTION" not in kinds and kinds[0] == "RELEASE_LATENCY"


def test_semaphore_poster_is_not_called_an_owner():
    """A semaphore has no owner: the waker is its poster, reported as sem_wait, not a mutex."""
    text = HDR + (
        "c:0x0000000000001000 CPU:00 THREAD          :THRUNNING          pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000001100 CPU:00 THREAD          :THSEM              pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000001100 CPU:00 THREAD          :THRUNNING          pid:20 tid:2 priority:20 policy:1\n"
        "c:0x0000000000004000 CPU:00 THREAD          :THREADY            pid:20 tid:1 priority:60 policy:1\n"
        "c:0x0000000000004000 CPU:00 THREAD          :THREADY            pid:20 tid:2 priority:20 policy:1\n"
        "c:0x0000000000004000 CPU:00 THREAD          :THRUNNING          pid:20 tid:1 priority:60 policy:1\n")
    from ddoc.analyzer import Analyzer
    from ddoc.ipc import reconstruct
    from ddoc.model import TraceModel
    m = TraceModel(parse_text(text))
    wait = next(iv for iv in m.timeline((20, 1)).items if iv.state == "SEM")
    nodes = Analyzer(m, reconstruct(m)).blame((20, 1), wait.start, wait.end)
    assert [n.kind for n in nodes] == ["sem_wait"] and nodes[0].thread == (20, 2)
