# SPDX-License-Identifier: MIT
"""The kernel's own mutex owner record (KER_CALL SYNC_MUTEX_LOCK ``owner``) cross-checked
against the owner ddoc infers from the thread that woke the waiter."""

import collections
from pathlib import Path

import pytest

from ddoc.analyzer import Analyzer, analyze, analyze_path, owner_check_line
from ddoc.ipc import reconstruct
from ddoc.model import TraceModel, decode_sync_owner
from ddoc.output.text import render_text
from ddoc.synth import generate
from ddoc.traceprinter import parse_text

DATA = Path(__file__).parent / "data"
QEMU = DATA / "qnx800-qemu"


# --- decoding ---------------------------------------------------------------------
@pytest.mark.parametrize("word,pid,tid,waiting", [
    (270008322, 6688792, 2, False),       # 0x10180002 av_fusion/fusion-worker, at lock
    (-1877475326, 6688792, 2, True),      # 0x90180002 the same thread, at unlock with a waiter
    (0x60160002, 6610966, 2, False),
    (0xE0160001 - (1 << 32), 6610966, 1, True),
    (0xD0130008 - (1 << 32), 282643, 8, True),
    (0x50130008, 282643, 8, False),
    (0x800D0010 - (1 << 32), 163853, 16, True),
    (0xE0160001, 6610966, 1, True),       # the same word printed unsigned
])
def test_decode_owner_word(word, pid, tid, waiting):
    assert decode_sync_owner(word) == (pid & 0x7FFF, tid, waiting)


@pytest.mark.parametrize("word", [
    0, -1, -4, -5,                        # free, initializer, semaphore, condvar markers
    0x7FFF0000, 0x80000000,               # tid 0
    1 << 32, -(1 << 31) - 1, 1 << 80,     # not a 32-bit word
    "0x10180002", "garbage", None, 1.5, True, b"\x01",
])
def test_decode_owner_word_no_thread(word):
    assert decode_sync_owner(word) is None


# --- hand-made traces ----------------------------------------------------------------
HDR = "TRACE_CYCLES_PER_SEC:: 1000000000\nTRACE_CPU_NUM:: 1\n -- KERNEL EVENTS -- \n"


def _trace(owner_line: str | None, extra_pid: int | None = None) -> str:
    """waiter 100:1 (prio 60) locks a mutex held by holder 200:1 (prio 20), blocks, and
    is woken when the holder unlocks it."""
    ev = []

    def e(t, cls, rest):
        ev.append(f"t:0x{t:010x} CPU:00 {cls:<16}:{rest}")
    e(0x1000, "THREAD", "THRUNNING          pid:200 tid:1 priority:20 policy:1")
    if extra_pid is not None:
        e(0x1100, "THREAD", f"THREADY            pid:{extra_pid} tid:1 priority:10 policy:1")
    e(0x2000, "THREAD", "THRUNNING          pid:100 tid:1 priority:60 policy:1")
    e(0x3000, "KER_CALL", "SYNC_MUTEX_LOCK/80")
    ev.append("                    sync_p:0x0000001c80a51000")
    if owner_line is not None:
        ev.append(f"                     {owner_line}")
    e(0x4000, "THREAD", "THMUTEX            pid:100 tid:1 priority:60 policy:1")
    e(0x4100, "THREAD", "THRUNNING          pid:200 tid:1 priority:20 policy:1")
    e(0x9000, "KER_CALL", "SYNC_MUTEX_UNLOCK/81")
    ev.append("                    sync_p:0x0000001c80a51000")
    e(0x9100, "THREAD", "THREADY            pid:100 tid:1 priority:60 policy:1")
    e(0x9200, "THREAD", "THRUNNING          pid:100 tid:1 priority:60 policy:1")
    return HDR + "\n".join(ev) + "\n"


def _check(text: str):
    m = TraceModel(parse_text(text))
    waiter, holder = (100, 1), (200, 1)
    assert m.wakers[(waiter, 0x9100)] == holder
    return Analyzer(m, reconstruct(m))._owner_check(waiter, 0x4000, holder)


def test_handmade_owner_confirmed():
    assert _check(_trace(f"owner:{(200 << 16) | 1}")) == ("confirmed", (200, 1))


def test_handmade_owner_differs():
    # the kernel says thread 200:2 held the mutex when the wait began
    text = _trace(f"owner:{(200 << 16) | 2}").replace(
        "THRUNNING          pid:200 tid:1 priority:20 policy:1\n",
        "THRUNNING          pid:200 tid:1 priority:20 policy:1\n"
        "t:0x0000001001 CPU:00 THREAD          :THREADY            pid:200 tid:2 priority:20 policy:1\n", 1)
    assert _check(text) == ("differs", (200, 2))


def test_handmade_owner_unavailable_without_field():
    assert _check(_trace(None)) == ("unavailable", None)       # narrow-mode: no owner field


def test_handmade_owner_pid_collision_is_unresolved():
    # 200 and 200 + 0x8000 share the 15 pid bits the owner word keeps: no guess
    assert _check(_trace(f"owner:{(200 << 16) | 1}", extra_pid=200 + 0x8000)) == ("unresolved", None)


@pytest.mark.parametrize("owner", ["owner:-4", "owner:0", "owner:zzz", "owner:0xffffffffffffff",
                                   "owner:-99999999999", "owner:", 'owner:"x"', "owner:1_0"])
def test_handmade_garbage_owner_never_raises(owner):
    chk, k = _check(_trace(owner))
    assert chk in ("unresolved", "unavailable") and k is None
    an = analyze(TraceModel(parse_text(_trace(owner))))
    an.to_dict()
    render_text(an)


# --- committed QNX 8.0 fixtures -----------------------------------------------------
@pytest.fixture(scope="module")
def fixtures():
    return {str(p.relative_to(DATA).parent.as_posix()): analyze_path(p)
            for p in sorted(DATA.rglob("*.txt.gz"))}


def test_fixture_owner_words_name_one_known_thread(fixtures):
    """Every mutex owner word in the fixtures decodes to exactly one known thread or to no
    thread (0 / -1); at SYNC_MUTEX_UNLOCK it is always the unlocking thread itself."""
    seen = collections.Counter()
    for an in fixtures.values():
        m = an.model
        for ev in m.events:
            if ev.cls != "KER_CALL" or ev.name not in ("SYNC_MUTEX_LOCK", "SYNC_MUTEX_UNLOCK") \
                    or "owner" not in ev.args:
                continue
            w = ev.args["owner"]
            k = m.resolve_sync_owner(w)
            if decode_sync_owner(w) is None:
                assert w in (0, -1) and ev.name == "SYNC_MUTEX_LOCK"
                seen["no thread"] += 1
                continue
            assert k is not None, (ev.line, w)
            if ev.name == "SYNC_MUTEX_UNLOCK":
                assert k == ev.thread, (ev.line, w)
            seen[ev.name] += 1
    assert seen == {"SYNC_MUTEX_UNLOCK": 5619, "SYNC_MUTEX_LOCK": 2034, "no thread": 27}


EXPECTED_CHECKS = {
    #                                  confirmed differs unavailable unresolved
    "qnx800-qemu/pipeline":            (18, 0, 0, 0),
    "qnx800-qemu/condvar":             (0, 0, 52, 0),   # condvar waits re-acquiring the mutex
    "qnx800-qemu/condvar-ok":          (5, 0, 51, 0),
    "qnx800-qemu/healthy":             (0, 0, 0, 0),
    "qnx800-qemu/hol":                 (0, 0, 0, 0),
    "qnx800-qemu/inversion":           (0, 0, 0, 0),
    "qnx800-qemu/preempt":             (0, 0, 0, 0),
    "qnx800-qemu-smp4/inversion-unpinned": (0, 0, 0, 0),
}


@pytest.mark.parametrize("name", sorted(EXPECTED_CHECKS))
def test_fixture_owner_check_counts(fixtures, name):
    c = fixtures[name].mutex_owner_check()
    want = EXPECTED_CHECKS[name]
    assert (c["confirmed"], c["differs"], c["unavailable"], c["unresolved"]) == want
    assert c["waits"] == sum(want)
    assert fixtures[name].to_dict()["mutex_owner_check"] == c


def test_pipeline_mutex_inversion_confirmed(fixtures):
    an = fixtures["qnx800-qemu/pipeline"]
    top = an.primary.top
    assert top.kind == "PRIORITY_INVERSION" and "through a mutex" in top.explanation
    assert top.explanation.endswith("Owner confirmed by the kernel trace: SYNC_MUTEX_LOCK owner field.")
    assert ("mutex owner confirmed by the kernel trace: SYNC_MUTEX_LOCK owner field names "
            "av_fusion/fusion-worker[6688792:2] in 1 of 1 wait(s)") in top.evidence
    mutex_inv = [f for ja in an.misses for f in ja.findings
                 if f.kind == "PRIORITY_INVERSION" and "through a mutex" in f.explanation]
    assert len(mutex_inv) == 18
    assert all("Owner confirmed by the kernel trace" in f.explanation for f in mutex_inv)
    assert all(any(e.startswith("mutex owner confirmed by the kernel trace") for e in f.evidence)
               for f in mutex_inv)
    line = "mutex owner confirmed by the kernel trace in 18 of 18 mutex waits blamed " \
           "(SYNC_MUTEX_LOCK owner field)"
    assert owner_check_line(an.mutex_owner_check()) == line
    assert line in render_text(an)
    d = an.to_dict()
    nodes = [n for mi in d["misses"] for n in _walk(mi["blame"]) if n["kind"] == "blocked_on_mutex"]
    assert len(nodes) == 18 and all(n["kernel_owner"]["confirmed"] == 1 for n in nodes)


def _walk(n):
    yield n
    for c in n.get("children", []):
        yield from _walk(c)


def test_no_kernel_claim_without_owner_field(fixtures):
    for name in ("qnx800-qemu/condvar", "qnx800-qemu-smp4/inversion-unpinned"):
        an = fixtures[name]
        text = render_text(an, max_misses=50)
        assert "confirmed by the kernel trace" not in text
        assert all("confirmed by the kernel trace" not in f.explanation + "".join(f.evidence)
                   for ja in an.misses for f in ja.findings)
    line = owner_check_line(fixtures["qnx800-qemu/condvar"].mutex_owner_check())
    assert line.startswith("mutex owner inferred from the thread that released the mutex in 52 ")
    assert owner_check_line(fixtures["qnx800-qemu/hol"].mutex_owner_check()) is None


def test_synthetic_traces_have_no_owner_check():
    for scenario in ("inversion", "hol"):
        res = generate(scenario, seed=1, duration_ms=10)
        an = analyze(TraceModel(parse_text(res.text, source="synth")), res.sidecar)
        assert an.mutex_owner_check()["confirmed"] == 0
        assert "confirmed by the kernel trace" not in render_text(an)
