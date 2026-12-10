# SPDX-License-Identifier: MIT
"""Live mode: stream ddocd from the target, diagnose each snapshot as it lands, and
serve a dashboard on localhost.

    ddoc live --target root@127.0.0.1:2222        # then open http://127.0.0.1:8765

Data path (one ssh channel, no polling of the file system from the host)::

    target: ddocd --(/dev/ddoc + snap-N.{kev,json})--> ddoc_stream --stdout--+
    host:   ssh <--------------------------------------------------------------+
            -> FrameReader -> LiveState.on_status / on_file
            -> analysis worker (traceprinter + analyzer, one snapshot at a time)
            -> Server-Sent Events -> the dashboard (dashboard.html, no external assets)

The miss counters arrive every 200 ms (``S`` frames); a snapshot (``F`` frames) arrives as
soon as ddocd has written it, and its root-cause cards are on the dashboard after one
analysis (about 0.3-0.6 s for a 2 MB ring). ``now_cycles`` in the status lets the host map
the trigger's target timestamp to host time, so the dashboard shows the real
miss-to-diagnosis latency.

``--replay DIR`` drives the same pipeline from saved snapshots (no target): used by the
tests and for offline demos; the dashboard then says REPLAY.

Only the standard library is used.
"""

from __future__ import annotations

import json
import queue
import re
import shutil
import subprocess
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import BinaryIO

MAX_FRAME = 512 * 1024 * 1024
_NAME_RE = re.compile(r"^snap-(\d+)\.(kev|json)$")
_THREAD_RE = re.compile(r"^(?P<name>.*?)\[(?P<pid>\d+):(?P<tid>\d+)\]$")

KIND_TITLES = {
    "PRIORITY_INVERSION": "Priority inversion",
    "PREEMPTION": "Preemption",
    "HEAD_OF_LINE_BLOCKING": "Head-of-line blocking",
    "SYNC_CONTENTION": "Lock / condvar contention",
    "INTERRUPT_LOAD": "Interrupt load",
    "SELF_EXECUTION": "Own execution time",
    "SLOW_SERVER": "Slow server",
    "RELEASE_LATENCY": "Release latency",
    "UNCLASSIFIED": "Unclassified",
}
NODE_VERBS = {
    "blocked_on_mutex": "waits for mutex held by",
    "blocked_on_server": "waits for reply from",
    "send_wait": "waits to send to",
    "queued_behind": "queued behind",
    "preempted_by": "preempted by",
    "sync_wait": "waits on",
    "condvar_wait": "waits for signal from",
    "sem_wait": "waits for post from",
    "server_execution": "runs",
    "self_execution": "runs",
    "release_latency": "late release",
    "backlog": "backlog from previous job",
}


def via_of(chain: list[dict]) -> str:
    kinds = {n.get("kind") for n in chain}
    if "condvar_wait" in kinds:
        return "condvar"
    if "sem_wait" in kinds:
        return "semaphore"
    if "blocked_on_mutex" in kinds:
        return "mutex"
    if kinds & {"blocked_on_server", "send_wait", "queued_behind"}:
        return "message"
    return ""


def short_fix(kind: str, via: str, culprit: str | None) -> str:
    if kind == "PRIORITY_INVERSION":
        return {"mutex": "Use PTHREAD_PRIO_INHERIT on the mutex",
                "condvar": "Signal from a thread at the waiter's priority",
                "semaphore": "Post from a thread at the waiter's priority",
                "message": "Drop _NTO_CHF_FIXED_PRIORITY on the channel"}.get(via, "Restore priority inheritance")
    return {
        "PREEMPTION": f"Re-prioritize {culprit or 'the culprit'} or move it to another CPU",
        "HEAD_OF_LINE_BLOCKING": "Make the server multi-threaded or split long requests",
        "SLOW_SERVER": "Shorten the work done on the task's behalf",
        "SYNC_CONTENTION": "Shorten the critical section",
        "INTERRUPT_LOAD": "Move interrupt work off this CPU",
        "SELF_EXECUTION": "The task's own work exceeds its budget",
        "RELEASE_LATENCY": "Platform latency: include it in the budget",
    }.get(kind, "Open the full report")


class ProtocolError(RuntimeError):
    pass


# --------------------------------------------------------------------------- frames
@dataclass
class Frame:
    kind: str           # H S F E
    name: str
    data: bytes


def _read_exact(fh: BinaryIO, n: int) -> bytes:
    chunks, left = [], n
    while left > 0:
        b = fh.read(min(left, 1 << 20))
        if not b:
            raise ProtocolError(f"stream ended inside a frame ({n - left}/{n} bytes)")
        chunks.append(b)
        left -= len(b)
    return b"".join(chunks)


def read_frames(fh: BinaryIO) -> Iterator[Frame]:
    """Parse ddoc_stream's framing (see target/stream/ddoc_stream.c). Stops at EOF."""
    while True:
        line = fh.readline(1024)
        if not line:
            return
        if not line.endswith(b"\n"):
            raise ProtocolError(f"header line too long or truncated: {line[:80]!r}")
        parts = line.decode("ascii", "replace").split()
        if not parts:
            continue
        kind = parts[0]
        if kind == "H":
            yield Frame("H", " ".join(parts[1:]), b"")
            continue
        try:
            if kind in ("S", "E") and len(parts) == 2:
                name, n = "", int(parts[1])
            elif kind == "F" and len(parts) == 3:
                name, n = parts[1], int(parts[2])
                if not _NAME_RE.match(name):
                    raise ProtocolError(f"refusing file name {name!r}")
            else:
                raise ProtocolError(f"bad header {line[:80]!r}")
        except ValueError as exc:
            raise ProtocolError(f"bad length in {line[:80]!r}") from exc
        if not 0 <= n <= MAX_FRAME:
            raise ProtocolError(f"frame length {n} out of range")
        data = _read_exact(fh, n)
        if _read_exact(fh, 1) != b"\n":
            raise ProtocolError("frame not terminated by a newline")
        yield Frame(kind, name, data)


# --------------------------------------------------------------------------- cards
def short_thread(label: str | None) -> str:
    if not label:
        return "?"
    m = _THREAD_RE.match(label)
    return m.group("name") if m else label


def heavy_path(blame: dict, limit: int = 5) -> list[dict]:
    """The blame tree's heaviest root-to-leaf path: what the dashboard draws as a chain."""
    out: list[dict] = []
    node = blame
    while node.get("children") and len(out) < limit:
        child = max(node["children"], key=lambda c: c.get("us", 0.0))
        if child.get("us", 0.0) < 0.15 * node.get("us", 1.0):
            break
        out.append({
            "kind": child.get("kind"),
            "verb": NODE_VERBS.get(child.get("kind"), child.get("kind", "").replace("_", " ")),
            "thread": short_thread(child.get("thread")),
            "thread_full": child.get("thread"),
            "priority": child.get("priority"),
            "us": round(child.get("us", 0.0), 1),
            "state": child.get("state"),
        })
        node = child
    return out


def miss_card(m: dict) -> dict:
    fs = m.get("findings") or []
    top = fs[0] if fs else {}
    kind = top.get("kind", "UNCLASSIFIED")
    blame = m.get("blame") or {}
    chain = heavy_path(blame) if blame else []
    via = via_of(chain)
    culprit = short_thread((top.get("culprits") or [{}])[0].get("thread")) if top.get("culprits") else None
    return {
        "via": via,
        "short_fix": short_fix(kind, via, culprit),
        "task": m.get("name"),
        "thread": short_thread(m.get("thread")),
        "priority": m.get("priority"),
        "t_end_us": m.get("t_end_us"),
        "elapsed_us": m.get("elapsed_us"),
        "budget_us": m.get("budget_us"),
        "over_us": round((m.get("elapsed_us") or 0) - (m.get("budget_us") or 0), 1),
        "is_trigger": bool(m.get("is_trigger")),
        "kind": kind,
        "title": KIND_TITLES.get(kind, kind.title()),
        "confidence": top.get("confidence"),
        "pct": top.get("pct_of_elapsed"),
        "explanation": top.get("explanation", ""),
        "fix_hint": top.get("fix_hint", ""),
        "culprits": [{"thread": short_thread(c.get("thread")), "priority": c.get("priority"),
                      "us": c.get("us")} for c in top.get("culprits") or []][:3],
        "evidence": (top.get("evidence") or [])[:3],
        "chain": chain,
        "root": {"thread": short_thread(blame.get("thread")), "priority": blame.get("priority")},
    }


def snapshot_card(seq: int, analysis: dict, side: dict | None) -> dict:
    misses = analysis.get("misses") or []
    cards = [miss_card(m) for m in misses]
    kinds = Counter(c["kind"] for c in cards)
    trig = next((c for c in cards if c["is_trigger"]), cards[0] if cards else None)
    t0 = (trig or {}).get("t_end_us") or 0.0
    order = {k: i for i, k in enumerate(KIND_TITLES)}
    pts = [[round(((c.get("t_end_us") or t0) - t0) / 1e6, 6), round(c.get("elapsed_us") or 0, 1),
            order.get(c["kind"], len(order) - 1)] for c in cards]
    return {
        "pts": pts,
        "seq": seq,
        "time": (side or {}).get("time"),
        "trigger": (side or {}).get("trigger"),
        "n_misses": len(cards),
        "kinds": dict(kinds),
        "dominant": kinds.most_common(1)[0][0] if kinds else None,
        "headline": trig,
        "misses": cards[:12],
        "verdict": analysis.get("verdict"),
        "mutex_owner_check": analysis.get("mutex_owner_check"),
        "warnings": (analysis.get("warnings") or [])[:5],
        "report": f"/snap/{seq}/report.html",
        "perfetto": f"/snap/{seq}/perfetto.json",
    }


# --------------------------------------------------------------------------- state
class LiveState:
    """Everything the dashboard shows; thread-safe; pushes updates to SSE clients."""

    def __init__(self, outdir: Path, traceprinter: str | None = None, label: str = "",
                 replay: bool = False, around_ms: float = 40.0,
                 log: Callable[[str], None] | None = None) -> None:
        self.outdir = Path(outdir)
        self.outdir.mkdir(parents=True, exist_ok=True)
        self.traceprinter = traceprinter
        self.label = label
        self.replay = replay
        self.around_ms = around_ms
        self.log = log or (lambda s: None)
        self.lock = threading.Lock()
        self.clients: list[queue.Queue] = []
        self.t0 = time.time()
        self.samples: deque = deque(maxlen=3600)          # one per status frame
        self.cards: deque = deque(maxlen=300)             # analyzed snapshots, newest last
        self.events: deque = deque(maxlen=300)            # timeline annotations / log
        self.causes: Counter = Counter()
        self.status: dict = {}
        self.connected = False
        self.hello = ""
        self.prev: dict[tuple, tuple[int, int]] = {}
        self.win_seq: dict[tuple, int] = {}
        self.windows: deque = deque(maxlen=1200)          # per-report latency windows
        self.known: dict[tuple, dict] = {}
        self.offset: float | None = None                  # host_time - target_seconds (min)
        self.cps: int | None = None
        self.jobs: queue.Queue = queue.Queue()
        self.latencies: deque = deque(maxlen=200)
        self.totals = {"jobs": 0, "misses": 0, "snapshots": 0, "analyzed_misses": 0}
        self.worker = threading.Thread(target=self._work, name="ddoc-analyze", daemon=True)
        self.worker.start()

    # ---- publish
    def _push(self, event: str, data: dict) -> None:
        msg = f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()
        with self.lock:
            clients = list(self.clients)
        for q in clients:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=2000)
        with self.lock:
            self.clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.clients:
                self.clients.remove(q)

    def snapshot_state(self) -> dict:
        with self.lock:
            return {
                "label": self.label, "replay": self.replay, "connected": self.connected,
                "hello": self.hello, "t0": self.t0, "now": time.time(),
                "status": self.status, "samples": list(self.samples)[-900:],
                "windows": list(self.windows)[-600:],
                "cards": list(self.cards)[-60:], "events": list(self.events)[-100:],
                "causes": dict(self.causes), "totals": dict(self.totals),
                "latency": self._latency_summary(),
            }

    def _latency_summary(self) -> dict:
        lat = sorted(self.latencies)
        if not lat:
            return {}
        return {"n": len(lat), "median_s": round(lat[len(lat) // 2], 3), "max_s": round(lat[-1], 3)}

    def event(self, text: str, kind: str = "info", t: float | None = None) -> None:
        ev = {"t": t or time.time(), "kind": kind, "text": text}
        with self.lock:
            self.events.append(ev)
        self.log(f"[{kind}] {text}")
        self._push("event", ev)

    def set_connected(self, ok: bool, why: str = "") -> None:
        with self.lock:
            changed = self.connected != ok
            self.connected = ok
        if changed:
            self.event(("stream connected" if ok else "stream lost") + (f": {why}" if why else ""),
                       "conn" if ok else "warn")
        self._push("conn", {"connected": ok, "why": why})

    # ---- frames
    def on_frame(self, f: Frame, t: float | None = None) -> None:
        t = t or time.time()
        if f.kind == "H":
            with self.lock:
                self.hello = f.name
        elif f.kind == "S":
            self.on_status(f.data, t)
        elif f.kind == "F":
            self.on_file(f.name, f.data, t)
        elif f.kind == "E":
            self.event(f.data.decode("utf-8", "replace"), "warn", t)

    def on_status(self, data: bytes, t: float) -> None:
        if not data.strip():
            with self.lock:
                self.status = {"ddocd": False}
            self._push("status", {"t": t, "ddocd": False, "jobs": 0, "misses": 0})
            return
        try:
            st = json.loads(data)
        except ValueError:
            self.event("status: /dev/ddoc returned invalid JSON", "warn", t)
            return
        if not isinstance(st, dict):
            return
        cps = st.get("cycles_per_sec")
        now_c = st.get("now_cycles")
        if isinstance(cps, int) and cps > 0 and isinstance(now_c, int):
            off = t - now_c / cps
            with self.lock:
                self.cps = cps
                # the smallest offset is the sample with the least transport delay
                self.offset = off if self.offset is None or off < self.offset or off > self.offset + 5 else self.offset
        jobs = misses = 0
        per: list[dict] = []
        wins: list[dict] = []
        new_tasks, resets = [], []
        for d in st.get("deadlines") or []:
            if not isinstance(d, dict):
                continue
            key = (d.get("id"), d.get("pid"), d.get("name"))
            c, m = int(d.get("cycles") or 0), int(d.get("misses") or 0)
            pc, pm = self.prev.get(key, (None, None))
            if pc is None:
                if key not in self.known:
                    new_tasks.append(d)
                dc, dm = (0, 0) if not self.samples else (c, m)
            elif c < pc or m < pm:
                resets.append(d)
                dc, dm = c, m
            else:
                dc, dm = c - pc, m - pm
            self.prev[key] = (c, m)
            self.known[key] = d
            # per-report windows [seq, max_us, jobs, misses] (ddocd >= this round), oldest first
            ws = [w for w in d.get("windows") or [] if isinstance(w, list) and len(w) == 4]
            last = self.win_seq.get(key, -1)
            if ws and ws[-1][0] < last:        # counters were reset
                last = -1
            new = [w for w in ws if w[0] > last]
            if last < 0 and len(new) > 4 and self.samples:
                new = new[-4:]
            if ws:
                self.win_seq[key] = ws[-1][0]
            for i, w in enumerate(new):
                wins.append({"t": round(t - 0.25 * (len(new) - 1 - i), 3), "max_us": w[1], "jobs": w[2],
                             "misses": w[3], "budget_us": d.get("budget_us"), "name": d.get("name")})
            jobs += dc
            misses += dm
            per.append({"name": d.get("name"), "pid": d.get("pid"), "budget_us": d.get("budget_us"),
                        "cycles": c, "misses": m, "max_us": d.get("max_us"), "last_us": d.get("last_us"),
                        "active": d.get("active", True), "dc": dc, "dm": dm,
                        "hist": d.get("hist_log2_us") or []})
        sample = {"t": t, "jobs": jobs, "misses": misses, "armed": st.get("armed"), "win": wins,
                  "ring": (st.get("ring") or {}).get("state"), "snapshots": st.get("snapshots"),
                  "triggers": st.get("triggers"), "cpus": st.get("cpus"), "deadlines": per,
                  "last_error": st.get("last_error") or ""}
        with self.lock:
            self.status = st
            self.samples.append({"t": t, "jobs": jobs, "misses": misses})
            self.windows.extend(wins)
            self.totals["jobs"] += jobs
            self.totals["misses"] += misses
        for d in new_tasks:
            self.event(f"{d.get('name')} registered (pid {d.get('pid')}, budget {d.get('budget_us')} us)", "task", t)
        for d in resets:
            self.event(f"{d.get('name')} counters reset", "task", t)
        self._push("status", sample)

    def on_file(self, name: str, data: bytes, t: float) -> None:
        m = _NAME_RE.match(name)
        if not m:
            return
        path = self.outdir / name
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(data)
        tmp.replace(path)
        if m.group(2) == "json":
            self.jobs.put((int(m.group(1)), t))
            self._push("arrived", {"seq": int(m.group(1)), "t": t, "queue": self.jobs.qsize()})

    # ---- analysis
    def _work(self) -> None:
        while True:
            seq, t_arr = self.jobs.get()
            try:
                self._analyze(seq, t_arr)
            except Exception as exc:  # a bad snapshot must not stop live mode
                self.event(f"snap-{seq}: analysis failed: {exc}", "warn")

    def _trace_path(self, seq: int) -> Path:
        for suffix in (".kev", ".txt", ".txt.gz"):
            p = self.outdir / f"snap-{seq}{suffix}"
            if p.exists():
                return p
        raise FileNotFoundError(f"snap-{seq}: no trace file")

    def _analyze(self, seq: int, t_arr: float) -> None:
        from .analyzer import analyze_path
        from .output.html import render_html
        from .output.perfetto import write_perfetto

        from .snapshot import load_sidecar
        side_path = self.outdir / f"snap-{seq}.json"
        side = load_sidecar(side_path)
        t_a = time.time()
        an = analyze_path(self._trace_path(seq), sidecar=side_path, traceprinter=self.traceprinter)
        d = an.to_dict()
        t_b = time.time()
        card = snapshot_card(seq, d, side)
        t_c = time.time()
        # When did the trigger miss happen, in host time?  end_cycles is the target's
        # ClockCycles() at the end of the late job; offset maps target seconds -> host.
        trig = side.get("trigger") or {}
        lat = None
        with self.lock:
            off, cps = self.offset, self.cps or side.get("cycles_per_sec")
        if not self.replay and off is not None and isinstance(trig.get("end_cycles"), int) and cps:
            lat = t_c - (off + trig["end_cycles"] / cps)
            if not 0 <= lat < 120:
                lat = None
        card.update({
            "t_miss": t_c - lat if lat is not None else t_arr - 0.5,
            "t_arrived": t_arr, "t_ready": t_c, "analyze_s": round(t_b - t_a, 3),
            "latency_s": None if lat is None else round(lat, 3),
            "trace_bytes": self._trace_path(seq).stat().st_size,
        })
        with self.lock:
            self.cards.append(card)
            self.totals["snapshots"] += 1
            self.totals["analyzed_misses"] += card["n_misses"]
            for k, v in card["kinds"].items():
                self.causes[k] += v
            if lat is not None:
                self.latencies.append(lat)
            latency = self._latency_summary()
        # the card goes out first; the full report and the Perfetto file follow (~0.3 s)
        self._push("snapshot", {"card": card, "causes": dict(self.causes), "totals": dict(self.totals),
                                "latency": latency})
        sdir = self.outdir / f"snap-{seq}"
        sdir.mkdir(exist_ok=True)
        # written to a temporary name and renamed, so the HTTP server never serves half a file
        tmp = sdir / "report.html.part"
        tmp.write_text(render_html(an), encoding="utf-8")
        tmp.replace(sdir / "report.html")
        try:
            tmp = sdir / "perfetto.json.part"
            write_perfetto(an, str(tmp), around_miss_ms=self.around_ms if an.misses else None)
            tmp.replace(sdir / "perfetto.json")
        except Exception as exc:
            self.event(f"snap-{seq}: perfetto export failed: {exc}", "warn")
        self.log(f"snap-{seq}: {card['n_misses']} miss(es), dominant {card['dominant']}, "
                 f"analysis {card['analyze_s']} s" + (f", miss->card {lat:.2f} s" if lat is not None else "")
                 + f", report +{time.time() - t_c:.2f} s")


# --------------------------------------------------------------------------- sources
def run_ssh_source(state: LiveState, cmd: list[str], stop: threading.Event,
                   retry_s: float = 2.0) -> None:
    """Run the ssh command, feed its frames to ``state``; reconnect until ``stop``."""
    while not stop.is_set():
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, bufsize=0)
        except OSError as exc:
            state.set_connected(False, str(exc))
            stop.wait(retry_s)
            continue
        err_tail: list[str] = []

        def _drain_err() -> None:
            for line in proc.stderr:  # type: ignore[union-attr]
                err_tail.append(line.decode("utf-8", "replace").strip())
                del err_tail[:-5]
        threading.Thread(target=_drain_err, daemon=True).start()
        got_any = False
        try:
            for f in read_frames(proc.stdout):  # type: ignore[arg-type]
                if not got_any:
                    got_any = True
                    state.set_connected(True)
                state.on_frame(f)
                if stop.is_set():
                    break
        except ProtocolError as exc:
            state.event(f"stream protocol error: {exc}", "warn")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        why = "; ".join(e for e in err_tail if e) or f"ssh exited ({proc.returncode})"
        state.set_connected(False, why)
        stop.wait(retry_s)


def replay_frames(src: Path, period_s: float = 3.0, sample_s: float = 0.2, rate_hz: int = 1000,
                  state: dict | None = None) -> Iterator[tuple[float, Frame]]:
    """Synthesize a live stream from saved snapshots: (delay_before, frame) pairs.

    Status frames advance a 1 kHz deadline; each snapshot's misses are spread over the
    period before it is "written". ``state`` carries the counters and the snapshot number
    across loops, so a looping replay looks like one long run. Used by the tests and for
    demos without a target.
    """
    st = state if state is not None else {}
    st.setdefault("seq", 0)
    st.setdefault("counters", {})
    snaps = sorted((int(m.group(1)), p) for p in src.glob("snap-*.json")
                   if (m := re.match(r"snap-(\d+)\.json$", p.name)))
    if st["seq"] == 0:
        yield 0.0, Frame("H", f"ddoc-stream 1 {src} replay", b"")
    for seq0, side_p in snaps:
        side = json.loads(side_p.read_text(encoding="utf-8"))
        trace = next((src / f"snap-{seq0}{s}" for s in (".kev", ".txt.gz", ".txt")
                      if (src / f"snap-{seq0}{s}").exists()), None)
        if trace is None:
            continue
        dl = (side.get("deadlines") or [{}])[0]
        key = (dl.get("id", 1), dl.get("pid", 1), dl.get("name", "task"))
        cyc, mis = st["counters"].get(key, (0, 0))
        n_samples = max(1, int(period_s / sample_s))
        snap_misses = 20
        budget = dl.get("budget_us") or 800
        wins = st.setdefault("wins", [])
        for i in range(n_samples):
            cyc += int(rate_hz * sample_s)
            dm = snap_misses // n_samples + (1 if i < snap_misses % n_samples else 0)
            mis += dm
            seq = st["wseq"] = st.get("wseq", -1) + 1
            wins.append([seq, int(budget * (1.4 + 0.8 * ((i * 7) % 5) / 5) if dm else budget * 0.55),
                         int(rate_hz * sample_s), dm])
            del wins[:-32]
            status = {"armed": True, "ring": {"state": "recording"}, "snapshots": st["seq"],
                      "cpus": side.get("cpus"), "cycles_per_sec": side.get("cycles_per_sec"),
                      "deadlines": [{"id": key[0], "name": key[2], "pid": key[1],
                                     "budget_us": dl.get("budget_us"), "cycles": cyc, "misses": mis,
                                     "max_us": (side.get("trigger") or {}).get("elapsed_us"), "active": True,
                                 "windows": [list(w) for w in wins]}]}
            yield sample_s, Frame("S", "", json.dumps(status).encode())
        st["counters"][key] = (cyc, mis)
        st["seq"] += 1
        seq = st["seq"]
        if trace.suffix == ".kev":
            yield 0.0, Frame("F", f"snap-{seq}.kev", trace.read_bytes())
        else:  # a text trace (test fixtures): stored under the new number, read by the analyzer
            suffix = "".join(trace.suffixes)
            yield 0.0, Frame("T", f"snap-{seq}{suffix}", trace.read_bytes())
        yield 0.0, Frame("F", f"snap-{seq}.json", side_p.read_bytes())


def run_replay_source(state: LiveState, src: Path, stop: threading.Event, period_s: float = 3.0,
                      loop: bool = False) -> None:
    state.set_connected(True, "replay")
    rs: dict = {}
    while not stop.is_set():
        for delay, f in replay_frames(src, period_s, state=rs):
            if delay and stop.wait(delay):
                return
            if f.kind == "T":  # text trace for the replay: store it as-is
                (state.outdir / f.name).write_bytes(f.data)
                continue
            state.on_frame(f)
        if not loop:
            break
    state.event("replay finished", "info")


# --------------------------------------------------------------------------- http
def dashboard_html() -> str:
    return resources.files("ddoc").joinpath("dashboard.html").read_text(encoding="utf-8")


class _Handler(BaseHTTPRequestHandler):
    state: LiveState
    server_version = "ddoc-live"

    def log_message(self, fmt, *args):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        st = self.state
        if path in ("/", "/index.html"):
            return self._send(200, dashboard_html().encode(), "text/html; charset=utf-8")
        if path == "/api/state":
            return self._send(200, json.dumps(st.snapshot_state()).encode(), "application/json")
        if path == "/events":
            return self._sse()
        m = re.match(r"^/snap/(\d+)/(report\.html|perfetto\.json|trace)$", path)
        if m:
            seq, what = int(m.group(1)), m.group(2)
            if what == "trace":
                try:
                    p = st._trace_path(seq)
                except FileNotFoundError:
                    return self._send(404, b"not found", "text/plain")
                return self._send(200, p.read_bytes(), "application/octet-stream",
                                  {"Content-Disposition": f'attachment; filename="{p.name}"'})
            p = st.outdir / f"snap-{seq}" / what
            if not p.exists():
                return self._send(404, b"not analyzed yet", "text/plain")
            ctype = "text/html; charset=utf-8" if what.endswith(".html") else "application/json"
            return self._send(200, p.read_bytes(), ctype)
        return self._send(404, b"not found", "text/plain")

    def do_POST(self):
        # Annotations (e.g. "deploy: fault on" from a demo or CI script), as in Grafana.
        if self.path != "/api/annotate":
            return self._send(404, b"not found", "text/plain")
        n = int(self.headers.get("Content-Length") or 0)
        if n > 4096:
            return self._send(413, b"too large", "text/plain")
        raw = self.rfile.read(n)
        try:
            body = json.loads(raw or b"{}")
            text = str(body.get("text", ""))[:200]
            kind = str(body.get("kind", "note"))[:16]
        except (ValueError, AttributeError):
            text, kind = raw.decode("utf-8", "replace")[:200], "note"
        if not text:
            return self._send(400, b"text required", "text/plain")
        self.state.event(text, kind if kind in ("note", "fault", "fix", "deploy") else "note")
        return self._send(204, b"", "text/plain")

    def _sse(self):
        q = self.state.subscribe()
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            init = json.dumps(self.state.snapshot_state(), separators=(",", ":"))
            self.wfile.write(f"event: state\ndata: {init}\n\n".encode())
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=10)
                except queue.Empty:
                    msg = b": keep-alive\n\n"
                self.wfile.write(msg)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.state.unsubscribe(q)


def make_server(state: LiveState, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    handler = type("LiveHandler", (_Handler,), {"state": state})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def find_traceprinter() -> str | None:
    import os
    qh = os.environ.get("QNX_HOST")
    if qh and (Path(qh) / "usr" / "bin" / "traceprinter").exists():
        return str(Path(qh) / "usr" / "bin" / "traceprinter")
    return shutil.which("traceprinter")

