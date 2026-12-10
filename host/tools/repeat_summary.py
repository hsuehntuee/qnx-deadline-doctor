#!/usr/bin/env python3
"""Summarize a qemu/repeat.sh campaign (N runs of each demo scenario) as a plain-text table.

Reads ``DIR/run-NN/scenario-S.log`` (one ``bringup.sh --only scenarios`` call each: the
target's ``done: cycles=... misses=...`` line, then ``ddoc check``'s per-snapshot lines and
its ``expect ...`` verdict), ``DIR/run-NN/host-load.txt`` and ``DIR/run-NN/gates.txt``.
A directory with ``scenario-*.log`` directly in it (one bring-up) counts as a single run.

Per scenario it reports, as min / median / max over the runs plus a pooled total:

* late-job rate: misses / jobs of the deadline-monitored task (target counters);
* fault scenarios (``--expect KIND``): share of analyzed misses whose top finding is KIND;
* healthy scenarios (``--expect-absent interference``): analyzed misses whose top finding
  blames another thread (PREEMPTION, PRIORITY_INVERSION, HEAD_OF_LINE_BLOCKING,
  SYNC_CONTENTION), i.e. false blame;
* gate PASS count, recomputed from the log with bringup.sh's rules (fault: ``expect KIND:
  PASS``; healthy: under 2 % late jobs and ``expect absent interference: PASS``), and
  cross-checked against bringup.sh's own verdict in gates.txt when present.

    python3 host/tools/repeat_summary.py DIR [--json OUT.json]

SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from pathlib import Path

INTERFERENCE = ("PREEMPTION", "PRIORITY_INVERSION", "HEAD_OF_LINE_BLOCKING", "SYNC_CONTENTION")
# bringup.sh's expected() - only used when a log has no `ddoc check` line to read it from
EXPECTED = {
    "healthy": None, "inversion": "PRIORITY_INVERSION", "hol": "HEAD_OF_LINE_BLOCKING",
    "preempt": "PREEMPTION", "pipeline": "PRIORITY_INVERSION", "pipeline-ok": None,
    "condvar": "PRIORITY_INVERSION", "condvar-ok": None,
}
ORDER = ["healthy", "inversion", "hol", "preempt", "pipeline-ok", "pipeline", "condvar-ok", "condvar"]

RE_DONE = re.compile(r"done: cycles=(\d+) misses=(\d+)")
RE_CHECK = re.compile(r"^\+ .* -m ddoc check \S+ (--expect(?:-absent)?) (\S+)")
RE_SNAP = re.compile(r"^(snap-\S+)\s+(\d+) misses\b\s*(.*)$")
RE_KIND = re.compile(r"([A-Z][A-Z_]+) (\d+)")
RE_EXPECT = re.compile(r"^expect (absent )?(\S+): (PASS|FAIL) \((.*)\)\s*$")
RE_WINCPU = re.compile(r"wincpu mean=([\d.]+) max=([\d.]+)")
RE_LOAD = re.compile(r"load average: ([\d.]+),\s*([\d.]+),\s*([\d.]+)")
RE_VERDICT = re.compile(r"->\s+(PASS|FAIL)\b")
RE_DOMINANT = re.compile(r"^(\S+) in (\d+)/(\d+) misses")
RE_OWNER = re.compile(r"^mutex owner confirmed by the kernel trace in (\d+) of (\d+) mutex waits blamed")
RE_OWNER_DIFFERS = re.compile(r"(\d+) differs")


def parse_log(path: Path) -> dict:
    """One scenario run's log -> its numbers."""
    name = path.stem[len("scenario-"):] if path.stem.startswith("scenario-") else path.stem
    text = path.read_text(encoding="utf-8", errors="replace").splitlines()
    r: dict = {"scenario": name, "log": path.name, "cycles": None, "misses": None,
               "mode": None, "expect": None, "snapshots": 0, "analyzed": 0,
               "kinds": {}, "verdict_line": None, "check_pass": None}
    in_check = False
    for line in text:
        m = RE_DONE.search(line)
        if m:
            r["cycles"], r["misses"] = int(m.group(1)), int(m.group(2))
            continue
        m = RE_CHECK.match(line)
        if m:
            r["mode"] = "absent" if m.group(1) == "--expect-absent" else "expect"
            r["expect"] = m.group(2).upper()
            in_check = True
            continue
        if line.startswith("+ "):
            in_check = False
            continue
        if in_check:
            m = RE_SNAP.match(line)
            if m:
                r["snapshots"] += 1
                r["analyzed"] += int(m.group(2))
                for k, n in RE_KIND.findall(m.group(3)):
                    r["kinds"][k] = r["kinds"].get(k, 0) + int(n)
                continue
            m = RE_OWNER.match(line)
            if m:
                d = RE_OWNER_DIFFERS.search(line)
                r["owner_check"] = {"confirmed": int(m.group(1)), "waits": int(m.group(2)),
                                    "differs": int(d.group(1)) if d else 0}
                continue
            m = RE_EXPECT.match(line)
            if m:
                r["verdict_line"] = line.strip()
                r["check_pass"] = m.group(3) == "PASS"
                d = RE_DOMINANT.match(m.group(4))
                if d:
                    r["dominant"] = [d.group(1), int(d.group(2)), int(d.group(3))]
    if r["mode"] is None:   # no check ran (e.g. no snapshot): fall back to bringup's table
        exp = EXPECTED.get(name)
        r["mode"], r["expect"] = ("expect", exp) if exp else ("absent", "INTERFERENCE")
    r["late_rate"] = (r["misses"] / r["cycles"]) if r["cycles"] else None
    tops = sum(r["kinds"].values())
    r["with_finding"] = tops
    d = r.get("dominant")
    # the verdict's "KIND in X/Y" must agree with the per-snapshot lines it was computed from
    r["consistent"] = d is None or (d[2] == tops and r["kinds"].get(d[0], 0) == d[1])
    if r["mode"] == "expect":
        r["expected_hits"] = r["kinds"].get(r["expect"], 0)
        r["expected_share"] = (r["expected_hits"] / tops) if tops else None
        r["gate"] = bool(r["check_pass"])
    else:
        r["blamed"] = sum(r["kinds"].get(k, 0) for k in INTERFERENCE)
        r["false_blame_rate"] = (r["blamed"] / r["analyzed"]) if r["analyzed"] else None
        ok = bool(r["cycles"]) and r["misses"] * 50 <= r["cycles"]
        if r["check_pass"] is not None:
            ok = ok and r["check_pass"]
        r["gate"] = ok
    return r


def parse_load(path: Path) -> dict:
    """host-load.txt -> {scenario: {"start": load1, "end": load1, "notes": [...]}}."""
    out: dict = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        s = parts[1]
        m = RE_LOAD.search(line)
        w = RE_WINCPU.search(line)
        if w:
            d = out.setdefault(s, {"notes": []})
            d["wincpu_mean"], d["wincpu_max"] = float(w.group(1)), float(w.group(2))
        elif m and len(parts) > 2 and parts[2] in ("start", "end"):
            out.setdefault(s, {"notes": []})[parts[2]] = float(m.group(1))
        elif "INFRA" in line or "FOREIGN_QEMU" in line:
            out.setdefault(s if s in EXPECTED else "*", {"notes": []})["notes"].append(" ".join(parts[1:]))
        elif "paused" in line or "resumed" in line:
            out.setdefault("*", {"notes": []})["notes"].append(" ".join(parts[1:]))
    return out


def parse_gates(path: Path) -> dict:
    """gates.txt (bringup.sh's own '-> PASS/FAIL' lines) -> {scenario: bool}."""
    out = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s, _, rest = line.partition(":")
        m = RE_VERDICT.search(rest)
        if m:
            out[s.strip()] = m.group(1) == "PASS"
    return out


def collect(root: Path) -> list[dict]:
    runs = sorted(d for d in root.glob("run-*") if d.is_dir())
    if not runs and list(root.glob("scenario-*.log")):
        runs = [root]
    rows = []
    for d in runs:
        load, gates = parse_load(d / "host-load.txt"), parse_gates(d / "gates.txt")
        notes_all = load.get("*", {}).get("notes", [])
        for log in sorted(d.glob("scenario-*.log")):
            r = parse_log(log)
            r["run"] = d.name if d != root else root.name
            ld = load.get(r["scenario"], {})
            r["load1_start"], r["load1_end"] = ld.get("start"), ld.get("end")
            r["wincpu_mean"], r["wincpu_max"] = ld.get("wincpu_mean"), ld.get("wincpu_max")
            r["notes"] = list(ld.get("notes", [])) + ([f"campaign: {n}" for n in notes_all] if notes_all else [])
            r["bringup_gate"] = gates.get(r["scenario"])
            rows.append(r)
    return rows


def _mmm(xs: list) -> dict | None:
    xs = [x for x in xs if x is not None]
    if not xs:
        return None
    return {"min": min(xs), "median": statistics.median(xs), "max": max(xs), "n": len(xs)}


def aggregate(rows: list[dict]) -> dict:
    out: dict = {}
    names = [s for s in ORDER if any(r["scenario"] == s for r in rows)]
    names += sorted({r["scenario"] for r in rows} - set(names))
    for s in names:
        rs = [r for r in rows if r["scenario"] == s]
        cyc = sum(r["cycles"] or 0 for r in rs)
        mis = sum(r["misses"] or 0 for r in rs)
        a = {"scenario": s, "mode": rs[0]["mode"], "expect": rs[0]["expect"], "runs": len(rs),
             "gate_pass": sum(1 for r in rs if r["gate"]),
             "late_rate": _mmm([r["late_rate"] for r in rs]),
             "late_pooled": {"misses": mis, "jobs": cyc, "rate": (mis / cyc) if cyc else None},
             "bringup_gate_mismatch": [r["run"] for r in rs
                                       if r["bringup_gate"] is not None and r["bringup_gate"] != r["gate"]],
             "failed_runs": [r["run"] for r in rs if not r["gate"]],
             "inconsistent_logs": [r["run"] for r in rs if not r["consistent"]],
             "notes": {r["run"]: r["notes"] for r in rs if r["notes"]}}
        oc = [r["owner_check"] for r in rs if r.get("owner_check")]
        if oc:
            a["owner_check_pooled"] = {k: sum(o[k] for o in oc) for k in ("confirmed", "waits", "differs")}
        if a["mode"] == "expect":
            hits = sum(r["expected_hits"] for r in rs)
            tot = sum(r["with_finding"] for r in rs)
            a["expected_share"] = _mmm([r["expected_share"] for r in rs])
            a["expected_pooled"] = {"hits": hits, "analyzed": tot, "share": (hits / tot) if tot else None}
        else:
            bl = sum(r["blamed"] for r in rs)
            an = sum(r["analyzed"] for r in rs)
            a["false_blame_rate"] = _mmm([r["false_blame_rate"] for r in rs])
            a["false_blame_pooled"] = {"blamed": bl, "analyzed": an, "rate": (bl / an) if an else None}
            a["runs_with_false_blame"] = sum(1 for r in rs if r["blamed"])
            kinds: dict = {}
            for r in rs:
                for k, n in r["kinds"].items():
                    kinds[k] = kinds.get(k, 0) + n
            a["top_findings_pooled"] = dict(sorted(kinds.items(), key=lambda kv: -kv[1]))
        out[s] = a
    return out


def _pct(x, nd=1) -> str:
    return "-" if x is None else f"{100.0 * x:.{nd}f}"


def _trip(m, nd=1) -> str:
    return "-" if not m else f"{_pct(m['min'], nd)} / {_pct(m['median'], nd)} / {_pct(m['max'], nd)}"


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    w = [max(len(str(x)) for x in col) for col in zip(header, *rows)]
    fmt = "  ".join(f"{{:<{n}}}" for n in w)
    return [fmt.format(*r).rstrip() for r in [header, ["-" * n for n in w], *rows]]


def render(root: Path, rows: list[dict], agg: dict) -> str:
    L: list[str] = []
    nruns = len({r["run"] for r in rows})
    L.append(f"Deadline Doctor repeat campaign: {root.name} ({nruns} run(s), {len(rows)} scenario runs)")
    L.append("Percentages: min / median / max over the runs; 'pooled' sums the counts of all runs.")
    L.append("")
    fault = [a for a in agg.values() if a["mode"] == "expect"]
    ok = [a for a in agg.values() if a["mode"] != "expect"]
    if fault:
        L.append("Fault scenarios: share of analyzed misses whose top finding is the expected cause")
        L += _table(
            ["scenario", "expected cause", "runs", "gate PASS", "late jobs % (min/med/max)", "late pooled",
             "expected-cause share % (min/med/max)", "pooled"],
            [[a["scenario"], a["expect"], str(a["runs"]), f"{a['gate_pass']}/{a['runs']}",
              _trip(a["late_rate"], 2),
              f"{a['late_pooled']['misses']}/{a['late_pooled']['jobs']} ({_pct(a['late_pooled']['rate'], 2)}%)",
              _trip(a["expected_share"]),
              f"{a['expected_pooled']['hits']}/{a['expected_pooled']['analyzed']} "
              f"({_pct(a['expected_pooled']['share'])}%)"] for a in fault])
        L.append("")
    if ok:
        L.append("Healthy scenarios: analyzed misses blamed on another thread (false blame: PREEMPTION,")
        L.append("PRIORITY_INVERSION, HEAD_OF_LINE_BLOCKING or SYNC_CONTENTION as top finding)")
        L += _table(
            ["scenario", "runs", "gate PASS", "late jobs % (min/med/max)", "late pooled",
             "false blame % (min/med/max)", "pooled blamed/analyzed", "runs with any"],
            [[a["scenario"], str(a["runs"]), f"{a['gate_pass']}/{a['runs']}", _trip(a["late_rate"], 2),
              f"{a['late_pooled']['misses']}/{a['late_pooled']['jobs']} ({_pct(a['late_pooled']['rate'], 2)}%)",
              _trip(a["false_blame_rate"]),
              f"{a['false_blame_pooled']['blamed']}/{a['false_blame_pooled']['analyzed']} "
              f"({_pct(a['false_blame_pooled']['rate'])}%)",
              f"{a['runs_with_false_blame']}/{a['runs']}"] for a in ok])
        for a in ok:
            L.append(f"  {a['scenario']} top findings pooled: "
                     + (", ".join(f"{k} {n}" for k, n in a["top_findings_pooled"].items()) or "none"))
        L.append("")
    for a in agg.values():
        o = a.get("owner_check_pooled")
        if o:
            L.append(f"{a['scenario']}: mutex owner confirmed by the kernel trace in {o['confirmed']} of "
                     f"{o['waits']} mutex waits blamed, {o['differs']} differ (pooled)")
    tot = len(rows)
    passed = sum(1 for r in rows if r["gate"])
    L.append(f"Gates: {passed}/{tot} scenario runs PASS")
    for a in agg.values():
        if a["failed_runs"]:
            L.append(f"  {a['scenario']} FAIL in: {', '.join(a['failed_runs'])}")
        if a["inconsistent_logs"]:
            L.append(f"  WARNING {a['scenario']}: per-snapshot counts do not add up to the verdict line in "
                     f"{', '.join(a['inconsistent_logs'])}")
        if a["bringup_gate_mismatch"]:
            L.append(f"  WARNING {a['scenario']}: recomputed gate differs from bringup.sh's verdict in "
                     f"{', '.join(a['bringup_gate_mismatch'])}")
    loads = [r["load1_start"] for r in rows if r["load1_start"] is not None]
    if loads:
        L.append("")
        L.append(f"Host load (WSL 1-min load average at the start of each scenario run): "
                 f"min {min(loads):.2f}, median {statistics.median(loads):.2f}, max {max(loads):.2f}")
    wins = [r["wincpu_mean"] for r in rows if r.get("wincpu_mean") is not None]
    if wins:
        L.append(f"Windows total CPU % during each scenario run (mean of 2 s samples): "
                 f"min {min(wins):.1f}, median {statistics.median(wins):.1f}, max {max(wins):.1f}")
    if loads or wins:
        bad = [r for r in rows if not r["gate"]]
        if bad:
            L.append("  failed runs started at WSL load " + ", ".join(
                f"{r['run']}/{r['scenario']} {r['load1_start'] if r['load1_start'] is not None else '?'}"
                + (f" (Windows CPU {r['wincpu_mean']:.0f}%)" if r.get("wincpu_mean") is not None else "")
                for r in bad))
    notes, seen = [], set()
    for r in rows:
        for n in r["notes"]:
            key = (r["run"], n) if n.startswith("campaign: ") else (r["run"], r["scenario"], n)
            if key not in seen:
                seen.add(key)
                notes.append((r["run"], "" if n.startswith("campaign: ") else r["scenario"], n))
    if notes:
        L.append("")
        L.append("Infrastructure notes:")
        L += [f"  {run}{' ' + s if s else ''}: {n}" for run, s, n in notes]
    L.append("")
    L.append("Per run:")
    det = []
    for r in sorted(rows, key=lambda r: (r["run"], ORDER.index(r["scenario"]) if r["scenario"] in ORDER else 99)):
        if r["mode"] == "expect":
            diag = (f"{r['expected_hits']}/{r['with_finding']} {r['expect']}" if r["with_finding"]
                    else "no analyzed misses")
        else:
            diag = f"{r['blamed']}/{r['analyzed']} blamed another thread"
        det.append([r["run"], r["scenario"],
                    "-" if r["cycles"] is None else f"{r['misses']}/{r['cycles']}",
                    _pct(r["late_rate"], 2), diag, "PASS" if r["gate"] else "FAIL",
                    "-" if r["load1_start"] is None else f"{r['load1_start']:.2f}",
                    "-" if r.get("wincpu_mean") is None else f"{r['wincpu_mean']:.0f}"])
    L += _table(["run", "scenario", "late/jobs", "late %", "diagnosis", "gate", "load1", "win cpu %"], det)
    return "\n".join(L) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("dir", type=Path, help="qemu/repeat.sh results directory (run-NN/ inside)")
    ap.add_argument("--json", type=Path, metavar="OUT.json", help="also write the numbers as JSON")
    args = ap.parse_args(argv)
    rows = collect(args.dir)
    if not rows:
        print(f"no scenario-*.log under {args.dir}", file=sys.stderr)
        return 1
    agg = aggregate(rows)
    sys.stdout.write(render(args.dir, rows, agg))
    if args.json:
        args.json.write_text(json.dumps({"dir": args.dir.as_posix(), "scenarios": agg, "runs": rows},
                                        indent=1, sort_keys=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
