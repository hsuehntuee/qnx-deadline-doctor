# SPDX-License-Identifier: MIT
"""Snapshot files written by ddocd: ``snap-<seq>.kev`` + ``snap-<seq>.json`` sidecar.

Text conversions (``snap-<seq>.txt``, from traceprinter) are treated as equivalent to
the ``.kev``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

_SNAP_RE = re.compile(r"^snap-(\d+)\.(kev|txt|txt\.gz)$", re.I)
TRACE_SUFFIXES = (".kev", ".txt", ".gz")


@dataclass
class SnapshotFiles:
    seq: int | None
    trace: Path
    sidecar: Path | None

    def info(self) -> dict:
        d: dict = {"seq": self.seq, "trace": str(self.trace),
                   "sidecar": str(self.sidecar) if self.sidecar else None}
        if self.sidecar:
            try:
                side = load_sidecar(self.sidecar)
                d["trigger"] = side.get("trigger")
                d["time"] = side.get("time")
            except (OSError, ValueError):
                d["sidecar_error"] = "unreadable"
        return d


def load_sidecar(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: sidecar must be a JSON object")
    return normalize_sidecar(data)


_INT_FIELDS = ("seq", "post_ms", "ring_kbytes", "cycles_per_sec", "cpus")
_TRIGGER_INTS = ("deadline_id", "pid", "tid", "elapsed_us", "budget_us", "end_cycles")
_DEADLINE_INTS = ("id", "pid", "tid", "budget_us")


def _int_ok(v, positive: bool = False) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and (v > 0 if positive else v >= 0)         and v < 1 << 64


def normalize_sidecar(data: dict) -> dict:
    """Drop sidecar fields whose type is not what ddocd writes (a damaged or hand-edited
    file must degrade the report, never crash the analyzer). Unknown keys are kept."""
    out = dict(data)
    for k in _INT_FIELDS:
        if k in out and not _int_ok(out[k], positive=k in ("cycles_per_sec", "cpus")):
            del out[k]
    for k in ("time", "kev"):
        if k in out and not isinstance(out[k], str):
            del out[k]
    trig = out.get("trigger")
    if "trigger" in out and not isinstance(trig, dict):
        del out["trigger"]
    elif isinstance(trig, dict):
        trig = dict(trig)
        for k in _TRIGGER_INTS:
            if k in trig and not _int_ok(trig[k]):
                del trig[k]
        for k in ("kind", "name"):
            if k in trig and not isinstance(trig[k], str):
                del trig[k]
        out["trigger"] = trig
    dls = out.get("deadlines")
    if "deadlines" in out:
        if not isinstance(dls, list):
            del out["deadlines"]
        else:
            clean = []
            for d in dls:
                if not isinstance(d, dict):
                    continue
                d = {k: v for k, v in d.items()
                     if not (k in _DEADLINE_INTS and not _int_ok(v))
                     and not (k == "name" and not isinstance(v, str))}
                clean.append(d)
            out["deadlines"] = clean
    return out


def find_sidecar(trace: Path) -> Path | None:
    """``snap-3.kev`` / ``snap-3.txt`` -> ``snap-3.json`` if it exists and looks like a sidecar."""
    base = trace.with_suffix("") if trace.suffix.lower() == ".gz" else trace   # snap-3.txt.gz
    cand = base.with_suffix(".json")
    if cand == trace or not cand.exists():
        return None
    try:
        data = load_sidecar(cand)
    except (OSError, ValueError):
        return None
    return cand if "trigger" in data or "seq" in data else None


def list_snapshots(directory: str | Path) -> list[SnapshotFiles]:
    """List snapshots in a directory, newest sequence number first.

    When both ``snap-N.kev`` and ``snap-N.txt`` exist the text file is preferred
    (it does not need traceprinter on this machine).
    """
    d = Path(directory)
    if not d.is_dir():
        return []
    best: dict[str, Path] = {}
    for p in d.iterdir():
        if p.suffix.lower() not in TRACE_SUFFIXES or not p.is_file():
            continue
        stem = p.name.split(".")[0]
        if stem not in best or p.suffix.lower() in (".txt", ".gz"):
            best[stem] = p
    out = []
    for stem, p in best.items():
        m = _SNAP_RE.match(p.name)
        seq = int(m.group(1)) if m else None
        out.append(SnapshotFiles(seq, p, find_sidecar(p)))
    out.sort(key=lambda s: (s.seq is None, -(s.seq or 0), s.trace.name))
    return out
