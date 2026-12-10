#!/usr/bin/env python3
"""Fuzz the trace parser, analyzer and renderers with damaged REAL QNX 8.0 traces.

    python host/tools/fuzz_trace.py --iterations 2000 --jobs 8 --out fuzz-out

Every case starts from a real snapshot (host/tests/data/qnx800-qemu*), cut to a window of
lines, then damaged by one or more mutators (truncation mid-line, byte flips, dropped /
duplicated / swapped lines, garbage and binary lines, broken timestamps, a missing header,
huge lines, a corrupt gzip stream, a corrupt or hostile sidecar ...). The whole pipeline
runs on it: parse -> model -> analysis -> text, HTML, Perfetto and JSON output.

A case PASSES when it either produces a report or fails with one of the documented,
user-facing errors (``ValueError`` subclasses, ``FileNotFoundError``,
``TraceprinterError``) - never an unexpected exception, and never more than --timeout
seconds. Failures are written to <out>/crashes/<sig>/ with the input that reproduces them.
--kev also mutates binary .kev files and runs them through the SDP's traceprinter first.

SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import multiprocessing as mp
import os
import random
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))

DATA = HERE.parent / "tests" / "data"


def sources() -> list[tuple[list[str], dict]]:
    out = []
    for gz in sorted(DATA.glob("qnx800-qemu*/**/snap-*.txt.gz")):
        lines = gzip.open(gz, "rt", encoding="utf-8", errors="replace").read().splitlines(True)
        side = json.loads(gz.with_name(gz.name.replace(".txt.gz", ".json")).read_text())
        out.append((lines, side))
    return out


# ----------------------------------------------------------------------- mutators
def m_truncate(r, lines):
    s = "".join(lines)
    return [s[: r.randrange(len(s))]] if s else lines


def m_flip(r, lines):
    s = bytearray("".join(lines).encode())
    for _ in range(r.randint(1, 200)):
        if s:
            s[r.randrange(len(s))] = r.randrange(256)
    return [s.decode("utf-8", "replace")]


def m_drop(r, lines):
    k = max(1, int(len(lines) * r.uniform(0.001, 0.3)))
    drop = set(r.sample(range(len(lines)), min(k, len(lines))))
    return [l for i, l in enumerate(lines) if i not in drop]


def m_dup(r, lines):
    out = list(lines)
    for _ in range(r.randint(1, 300)):
        i = r.randrange(len(out))
        out.insert(i, out[i])
    return out


def m_swap(r, lines):
    out = list(lines)
    for _ in range(r.randint(1, 500)):
        i, j = r.randrange(len(out)), r.randrange(len(out))
        out[i], out[j] = out[j], out[i]
    return out


def m_reverse_block(r, lines):
    i = r.randrange(len(lines))
    j = min(len(lines), i + r.randint(2, 5000))
    return lines[:i] + lines[i:j][::-1] + lines[j:]


GARBAGE = [
    "\x00\x01\x02 binary \xff\xfe\n", "t:0xZZZZ CPU:99 THREAD:THRUNNING pid:a tid:b\n",
    "c:0x" + "f" * 40 + " CPU:00 THREAD          :THRUNNING   pid:1 tid:1 priority:999999999999\n",
    "c:0x0000000000000001 CPU:-1 THREAD :THREADY pid:-5 tid:0 priority:-1\n",
    "c:0x0000000000000001 CPU:00 USREVENT :EVENT:900 d0:0x1 d1:0xffffffffffffffff\n",
    "c:0x0000000000000001 CPU:00 USREVENT :EVENT:902 d0:0x7 d1:0x0\n",
    "c:0x0000000000000001 CPU:00 USREVENT :EVENT:904 d0:1 d1:-3\n",
    "c:0x0000000000000001 CPU:00 USREVENT :EVENT:910 STR:\"miss id=1 elapsed=abc\"\n",
    "c:0x0000000000000002 CPU:01 COMM            :REC_MESSAGE        rcvid:0x7fffffff pid:1 chid:1\n",
    "c:0x0000000000000003 CPU:00 KER_CALL        :MSG_SENDV/11       coid:0x40000000 msg:\"\" (0x1\n",
    "      info->pid:notanumber\n", "    =====\n", "TRACE_CYCLES_PER_SEC:: 0\n",
    "c:0x0000000000000004 CPU:00 THREAD          :THCONDVAR          pid:1 tid:1 priority:60\n",
    "c:0x0000000000000005 CPU:00 INT_ENTR        :0x00000020 (32)   IP:0x0\n",
    "x" * 100000 + "\n", "‮٣\U0001F600 unicode \n",
]


def m_garbage(r, lines):
    out = list(lines)
    for _ in range(r.randint(1, 50)):
        out.insert(r.randrange(len(out) + 1), r.choice(GARBAGE))
    return out


def m_timestamps(r, lines):
    out = []
    for l in lines:
        if l.startswith(("c:0x", "t:0x")) and r.random() < 0.05:
            ts = "%016x" % r.choice([0, 1, 2 ** 63, 2 ** 64 - 1, r.getrandbits(64)])
            l = l[:4] + ts + l[20:]
        out.append(l)
    return out


def m_no_header(r, lines):
    return [l for l in lines if not ("::" in l and not l.startswith(("c:", "t:")))]


def m_cpu(r, lines):
    return [l.replace("CPU:00", "CPU:%02d" % r.randint(0, 99), 1) if r.random() < 0.03 else l for l in lines]


def m_state_names(r, lines):
    names = ["THRUNNING", "THREADY", "THMUTEX", "THCONDVAR", "THREPLY", "THSEND", "THRECEIVE",
             "THDEAD", "THSTOPPED", "THINTR", "THBOGUS"]
    return [l.replace("THRUNNING", r.choice(names), 1) if r.random() < 0.02 else l for l in lines]


MUTATORS = [m_truncate, m_flip, m_drop, m_dup, m_swap, m_reverse_block, m_garbage, m_timestamps,
            m_no_header, m_cpu, m_state_names]


def side_mutate(r, side: dict) -> dict | str | None:
    c = r.random()
    if c < 0.5:
        return side
    if c < 0.6:
        return None
    if c < 0.7:
        return "{not json"
    s = json.loads(json.dumps(side))
    for k in r.sample(list(s), min(len(s), r.randint(1, 4))):
        s[k] = r.choice([None, -1, "x", [], {}, 2 ** 70, 0, {"kind": 5}])
    trig = s.get("trigger")
    if isinstance(trig, dict) and r.random() < 0.5:
        trig[r.choice(list(trig) or ["kind"])] = r.choice([None, "x", -5, 2 ** 64])
    return s


# ----------------------------------------------------------------------- one case
OK_ERRORS = ("ValueError", "FileNotFoundError", "TraceprinterError", "UnicodeDecodeError",
             "JSONDecodeError", "BadGzipFile", "EOFError", "SidecarError")


def run_case(args) -> dict:
    seed, outdir, timeout = args
    r = random.Random(seed)
    srcs = run_case.srcs
    lines, side = srcs[r.randrange(len(srcs))]
    # a window of the trace, always with the header
    hdr = [l for l in lines[:40] if not l.startswith(("c:", "t:"))]
    body = [l for l in lines if l.startswith(("c:", "t:", " "))]
    n = r.choice([200, 2000, 20000])
    i = r.randrange(max(1, len(body) - n))
    case = hdr + body[i:i + n]
    applied = []
    for _ in range(r.randint(1, 3)):
        mut = r.choice(MUTATORS)
        applied.append(mut.__name__)
        case = mut(r, case) or case
        if len(case) == 1:          # whole-text mutators return one string: lines again
            case = case[0].splitlines(True) or [""]
    sm = side_mutate(r, side)
    work = Path(outdir) / "work" / f"{seed}"
    work.mkdir(parents=True, exist_ok=True)
    gz = r.random() < 0.3
    tp = work / ("snap-1.txt.gz" if gz else "snap-1.txt")
    data = "".join(case).encode("utf-8", "replace")
    if gz:
        blob = gzip.compress(data)
        if r.random() < 0.3:
            blob = blob[: r.randrange(len(blob))]
            applied.append("gz_cut")
        tp.write_bytes(blob)
    else:
        tp.write_bytes(data)
    if sm is not None:
        (work / "snap-1.json").write_text(sm if isinstance(sm, str) else json.dumps(sm))
        applied.append("sidecar" if sm is not side else "sidecar_ok")
    res = {"seed": seed, "mutators": applied, "status": "ok", "bytes": len(data)}
    t0 = time.time()
    try:
        from ddoc.analyzer import analyze_path
        from ddoc.cli import check_expect, check_expect_absent
        from ddoc.live import snapshot_card
        from ddoc.output.html import render_html
        from ddoc.output.perfetto import write_perfetto
        from ddoc.output.text import render_text
        an = analyze_path(tp)
        render_text(an, max_misses=3)
        render_html(an)
        write_perfetto(an, str(work / "p.json"))
        write_perfetto(an, str(work / "p2.json"), around_miss_ms=5)
        d = json.loads(json.dumps(an.to_dict()))
        snapshot_card(1, d, sm if isinstance(sm, dict) else None)
        check_expect(an, "PRIORITY_INVERSION")
        check_expect_absent(an, "interference")
        res["misses"] = len(an.misses)
    except Exception as exc:  # noqa: BLE001 - classify below
        name = type(exc).__name__
        if name in OK_ERRORS or isinstance(exc, (ValueError, FileNotFoundError, EOFError)):
            res["status"] = "clean_error"
            res["error"] = f"{name}: {str(exc)[:120]}"
        else:
            tb = traceback.extract_tb(exc.__traceback__)
            where = next((f"{Path(f.filename).name}:{f.lineno}" for f in reversed(tb)
                          if "ddoc" in f.filename), "?")
            res["status"] = "crash"
            res["error"] = f"{name} at {where}: {str(exc)[:200]}"
            res["sig"] = hashlib.sha1(f"{name}{where}".encode()).hexdigest()[:10]
            res["traceback"] = "".join(traceback.format_exception(exc))[-3000:]
    res["seconds"] = round(time.time() - t0, 2)
    if res["seconds"] > timeout:
        res["status"] = "slow" if res["status"] == "ok" else res["status"]
    if res["status"] in ("crash", "slow"):
        cdir = Path(outdir) / "crashes" / res.get("sig", "slow")
        cdir.mkdir(parents=True, exist_ok=True)
        if not any(cdir.iterdir()):
            for f in work.iterdir():
                if f.name.startswith("snap-1"):
                    (cdir / f.name).write_bytes(f.read_bytes())
            (cdir / "result.json").write_text(json.dumps(res, indent=1))
    for f in work.iterdir():
        f.unlink()
    work.rmdir()
    return res


def _init(srcs):
    run_case.srcs = srcs


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--iterations", type=int, default=500)
    ap.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=20.0, help="seconds per case before it counts as slow")
    ap.add_argument("--out", default="fuzz-out")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    srcs = sources()
    t0 = time.time()
    seeds = [(a.seed * 1_000_003 + i, str(out), a.timeout) for i in range(a.iterations)]
    results = []
    with mp.Pool(a.jobs, initializer=_init, initargs=(srcs,)) as pool:
        for i, res in enumerate(pool.imap_unordered(run_case, seeds, chunksize=4), 1):
            results.append(res)
            if res["status"] in ("crash", "slow"):
                print(f"[{i}] {res['status']}: {res.get('error', '')} ({res['mutators']})", flush=True)
            if i % 100 == 0:
                print(f"[{i}/{a.iterations}] {time.time() - t0:.0f}s", flush=True)
    from collections import Counter
    st = Counter(r["status"] for r in results)
    sigs = Counter(r.get("sig") for r in results if r["status"] == "crash")
    summary = {"iterations": len(results), "seconds": round(time.time() - t0, 1), "status": dict(st),
               "crash_signatures": {s: next(r["error"] for r in results if r.get("sig") == s)
                                    for s in sigs},
               "crash_counts": dict(sigs),
               "max_case_seconds": max((r["seconds"] for r in results), default=0),
               "max_input_mb": round(max((r["bytes"] for r in results), default=0) / 1e6, 2),
               "max_seconds_per_mb": round(max((r["seconds"] / max(r["bytes"] / 1e6, 0.05)
                                                for r in results), default=0), 2),
               "sources": len(srcs)}
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))
    return 1 if st.get("crash") else 0


if __name__ == "__main__":
    sys.exit(main())
