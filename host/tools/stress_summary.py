#!/usr/bin/env python3
"""Summarize a qemu/stress.sh run directory as Markdown (stdout).

Reads ``analysis/snap-N.json.gz`` (``ddoc analyze --json`` of every long-run snapshot),
``status.log`` (``cat /dev/ddoc`` + ``pidin mem`` samples every 30 s), ``unpinned/*.log``
and ``suite-SUMMARY.md``.

SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import gzip
import json
import re
import sys
from collections import Counter
from pathlib import Path


def load_status(path: Path) -> list[dict]:
    samples, cur = [], None
    if not path.exists():
        return samples
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"^=== t=(\d+)s", line)
        if m:
            cur = {"t": int(m.group(1)), "mem": [], "raw": []}
            samples.append(cur)
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("{") and "ring" in s:
            try:
                cur["ddoc"] = json.loads(s)
            except ValueError:
                cur["bad_json"] = True
        elif "ddocd" in s or "tracelogger" in s:
            cur["mem"].append(s)
        else:
            cur["raw"].append(s)
    return samples


def main(out: Path) -> int:
    p = print
    p(f"# Stress run `{out.name}`\n")
    info = out / "pidin-info.txt"
    if info.exists():
        p("```\n" + info.read_text(encoding="utf-8", errors="replace").strip() + "\n```\n")

    suite = out / "suite-SUMMARY.md"
    if suite.exists():
        rows = [l for l in suite.read_text(encoding="utf-8", errors="replace").splitlines()
                if l.startswith("|") and ("PASS" in l or "FAIL" in l or "WARN" in l)]
        p("## 1. Suite (all six scenarios, actors pinned)\n")
        p("| stage / scenario | result | note |\n|---|---|---|")
        for r in rows:
            p(r)
        p("")

    p("## 2. Unpinned (nothing pinned, one diagnostics hog per vCPU)\n")
    for log in sorted((out / "unpinned").glob("*.log")):
        txt = log.read_text(encoding="utf-8", errors="replace")
        res = re.search(r"^RESULT.*$", txt, re.M)
        exp = re.findall(r"^expect.*$", txt, re.M)
        p(f"- **{log.stem}**: `{res.group(0) if res else 'no RESULT'}`"
          + (f"; {exp[-1]}" if exp else ""))
    p("")

    p("## 3. Long run\n")
    tgt = out / "long-target.out"
    if tgt.exists():
        m = re.search(r"^RESULT.*$", tgt.read_text(encoding="utf-8", errors="replace"), re.M)
        d = re.search(r"done: cycles=(\d+) misses=(\d+)", tgt.read_text(encoding="utf-8", errors="replace"))
        p(f"- target: `{m.group(0) if m else 'no RESULT line'}`")
        if d:
            c, mi = int(d.group(1)), int(d.group(2))
            p(f"- control loop: {c} jobs, {mi} misses ({100.0 * mi / max(c, 1):.2f}%)")
    files = sorted((out / "analysis").glob("snap-*.json.gz"), key=lambda f: int(re.findall(r"\d+", f.name)[0]))
    tops, culprits, per_snap_dom = Counter(), Counter(), Counter()
    n_ok = n_bad = n_miss = 0
    for f in files:
        try:
            with gzip.open(f, "rt", encoding="utf-8") as fh:
                a = json.load(fh)
        except (OSError, ValueError):
            n_bad += 1
            continue
        n_ok += 1
        snap_tops = Counter()
        for m in a.get("misses") or []:
            n_miss += 1
            fs = m.get("findings") or []
            k = fs[0]["kind"] if fs else "NONE"
            tops[k] += 1
            snap_tops[k] += 1
            if fs and fs[0].get("culprits"):
                who = fs[0]["culprits"][0].get("thread")
                culprits[re.sub(r"\[.*", "", who) if who else "(no thread: timer/platform)"] += 1
        if snap_tops:
            per_snap_dom[snap_tops.most_common(1)[0][0]] += 1
    p(f"- snapshots analyzed: {n_ok} (unreadable/failed: {n_bad}); misses analyzed: {n_miss}")
    if n_miss:
        p("\n| top finding | misses | share |\n|---|---|---|")
        for k, v in tops.most_common():
            p(f"| {k} | {v} | {100.0 * v / n_miss:.1f}% |")
        p("\n| dominant cause of a snapshot | snapshots |\n|---|---|")
        for k, v in per_snap_dom.most_common():
            p(f"| {k} | {v} |")
        p("\nTop culprits: " + ", ".join(f"{k} ({v})" for k, v in culprits.most_common(5)))
    errs = out / "analysis" / "errors.log"
    if errs.exists() and errs.stat().st_size:
        p("\nAnalyzer stderr (first lines):\n```\n" + "\n".join(errs.read_text(errors="replace").splitlines()[:10]) + "\n```")

    samples = load_status(out / "status.log")
    if samples:
        p("\n### ddocd over time\n")
        p("| t (s) | ring | snapshots | triggers | dropped | failed | misses (task) | ddocd/tracelogger mem lines |")
        p("|---|---|---|---|---|---|---|---|")
        step = max(1, len(samples) // 12)
        for s in samples[::step] + ([samples[-1]] if (len(samples) - 1) % step else []):
            d = s.get("ddoc") or {}
            ms = sum(int(x.get("misses", 0)) for x in d.get("deadlines") or [] if isinstance(x, dict))
            mem = " / ".join(s["mem"][:2]).replace("|", "/")
            p(f"| {s['t']} | {(d.get('ring') or {}).get('state', '?')} | {d.get('snapshots', '?')} | "
              f"{d.get('triggers', '?')} | {d.get('dropped_triggers', '?')} | {d.get('failed_snapshots', '?')} | "
              f"{ms} | `{mem[:120]}` |")
        bad = [s["t"] for s in samples if s.get("bad_json") or "ddoc" not in s]
        if bad:
            p(f"\nSamples without a valid /dev/ddoc document: {bad[:20]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
