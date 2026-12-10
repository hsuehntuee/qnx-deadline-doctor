# SPDX-License-Identifier: MIT
"""Chrome Trace Event JSON, which ui.perfetto.dev (and chrome://tracing) open directly.

* one track per QNX thread (``pid``/``tid`` preserved; process/thread names as metadata),
  one complete (``X``) slice per state interval, with the priority in ``args``;
* a ``CPU`` pseudo-process with one track per CPU showing who ran and interrupt time;
* instant events for the Deadline Doctor markers (begin / end / MISS / snapshot);
* flow arrows for every IPC transaction: client send -> server receive, and
  server reply -> client wake-up;
* the analysis verdict and top findings in ``metadata`` and as a global instant event.
"""

from __future__ import annotations

import json

from ..analyzer import Analysis
from ..semantics import EV_CYCLE_BEGIN, EV_CYCLE_END, EV_MISS, EV_REGISTER, EV_SNAPSHOT, USER_EVENT_NAMES

CPU_PID = 0  # QNX has no pid 0 in user space; used for the CPU pseudo-process
#: Analysis slices (IPC round trips, missed jobs) go on a companion track per thread so
#: they never partially overlap the thread's state slices.
AUX_TID_OFFSET = 1_000_000
#: deadline-miss annotation tracks: two per thread, alternating, because a job released
#: while the previous (late) one still ran overlaps it and slices on one track must nest
MISS_TID_OFFSET = (2_000_000, 3_000_000)

#: Chrome trace "reserved" color names per state (honoured by chrome://tracing; Perfetto
#: colours slices by name).
_STATE_COLOR = {
    "RUNNING": "good",
    "READY": "terrible",
    "SEND": "bad",
    "REPLY": "olive",
    "RECEIVE": "grey",
    "NANOSLEEP": "grey",
    "MUTEX": "yellow",
    "CONDVAR": "yellow",
    "SEM": "yellow",
}


def render_perfetto(an: Analysis, include_blocked: bool = True) -> dict:
    m = an.model
    base = m.start_ns
    ev: list[dict] = []

    def us(t: int) -> float:
        return round((t - base) / 1000.0, 3)

    # ---------------------------------------------------------------- metadata
    pids = sorted({k[0] for k in m.threads})
    # the late task and its blame chain (server, preemptors, ...) go to the top of the UI
    chain_pids: list[int] = []
    prim = an.primary or (an.misses[0] if an.misses else None)
    for k in (prim.chain if prim else []):
        if k[0] not in chain_pids and not m.thread(k).is_idle:
            chain_pids.append(k[0])
    late_pid = prim.thread[0] if prim and prim.thread else None
    for pid in pids:
        name = m.process_names.get(pid) or ("procnto" if pid == 1 else f"pid {pid}")
        tag = (" - LATE TASK" if pid == late_pid else
               " - in blame chain" if pid in chain_pids and pid != 1 else "")
        ev.append({"ph": "M", "name": "process_name", "pid": pid, "tid": 0,
                   "args": {"name": f"{name} ({pid}){tag}"}})
        idx = chain_pids.index(pid) if pid in chain_pids else 1000 + pids.index(pid)
        ev.append({"ph": "M", "name": "process_sort_index", "pid": pid, "tid": 0,
                   "args": {"sort_index": idx}})
    for (pid, tid), th in m.threads.items():
        ev.append({"ph": "M", "name": "thread_name", "pid": pid, "tid": tid,
                   "args": {"name": f"{th.short} tid {tid}"}})
        prio = max(th.priorities) if th.priorities else 0
        ev.append({"ph": "M", "name": "thread_sort_index", "pid": pid, "tid": tid,
                   "args": {"sort_index": -prio}})
    ev.append({"ph": "M", "name": "process_name", "pid": CPU_PID, "tid": 0, "args": {"name": "CPUs"}})
    ev.append({"ph": "M", "name": "process_sort_index", "pid": CPU_PID, "tid": 0, "args": {"sort_index": -1}})
    for cpu in range(max(m.cpu_count, 1)):
        ev.append({"ph": "M", "name": "thread_name", "pid": CPU_PID, "tid": cpu + 1,
                   "args": {"name": f"CPU {cpu}"}})

    # ---------------------------------------------------------------- thread states
    for (pid, tid), tl in m.timelines.items():
        for iv in tl.items:
            if not include_blocked and iv.state not in ("RUNNING", "READY"):
                continue
            e = {"ph": "X", "name": iv.state, "cat": "state", "pid": pid, "tid": tid,
                 "ts": us(iv.start), "dur": round(iv.dur / 1000.0, 3),
                 "args": {"priority": iv.priority, "cpu": iv.cpu}}
            if iv.inferred:
                e["args"]["inferred"] = True
            c = _STATE_COLOR.get(iv.state)
            if c:
                e["cname"] = c
            ev.append(e)

    # ---------------------------------------------------------------- CPU tracks
    for cpu, tl in m.cpu_runs.items():
        for r in tl.items:
            th = m.thread(r.thread)
            ev.append({"ph": "X", "name": th.short, "cat": "cpu", "pid": CPU_PID, "tid": cpu + 1,
                       "ts": us(r.start), "dur": round((r.end - r.start) / 1000.0, 3),
                       "args": {"thread": th.label, "priority": r.priority}})
    for cpu, tl in m.interrupts.items():
        for iv in tl.items:
            ev.append({"ph": "X", "name": f"interrupt {iv.state}", "cat": "irq", "pid": CPU_PID,
                       "tid": cpu + 1, "ts": us(iv.start), "dur": round(iv.dur / 1000.0, 3),
                       "cname": "black"})

    # ---------------------------------------------------------------- ddoc markers
    for u in m.user_events:
        code = u.code
        if code not in USER_EVENT_NAMES or u.thread is None:
            continue
        name = USER_EVENT_NAMES[code]
        args = {k: v for k, v in u.args.items() if k in ("d0", "d1", "str")}
        if code in (EV_CYCLE_BEGIN,):
            args = {"deadline_id": u.args.get("d0"), "budget_us": u.args.get("d1")}
        elif code in (EV_CYCLE_END, EV_MISS):
            args = {"deadline_id": u.args.get("d0"), "elapsed_us": u.args.get("d1")}
        elif code == EV_SNAPSHOT:
            args = {"seq": u.args.get("d0"), "trigger_deadline": u.args.get("d1")}
        elif code == EV_REGISTER:
            args = {"register": u.args.get("str")}
        scope = "g" if code in (EV_MISS, EV_SNAPSHOT) else "t"
        ev.append({"ph": "i", "s": scope, "name": f"ddoc {name}", "cat": "ddoc",
                   "pid": u.pid, "tid": u.tid, "ts": us(u.t_ns), "args": args})

    # ---------------------------------------------------------------- IPC flows
    aux: set = set()
    miss_tracks: set = set()
    miss_no = 0
    fid = 0
    for x in an.ipc.txns:
        if x.client is None or x.server is None:
            continue
        common = {"cat": "ipc", "bp": "e"}
        if x.t_send is not None and x.t_receive is not None:
            fid += 1
            ev.append({"ph": "s", "id": fid, "name": "MsgSend", "pid": x.client[0], "tid": x.client[1],
                       "ts": us(x.t_send), **common})
            ev.append({"ph": "f", "id": fid, "name": "MsgSend", "pid": x.server[0], "tid": x.server[1],
                       "ts": us(x.t_receive), **common})
        if x.t_reply is not None:
            fid += 1
            ev.append({"ph": "s", "id": fid, "name": "MsgReply", "pid": x.server[0], "tid": x.server[1],
                       "ts": us(x.t_reply), **common})
            ev.append({"ph": "f", "id": fid, "name": "MsgReply", "pid": x.client[0], "tid": x.client[1],
                       "ts": us(x.t_reply), **common})
        if x.t_send is not None and x.t_reply is not None:
            aux.add(x.client)
            ev.append({"ph": "X", "name": f"IPC -> {m.short(x.server)}", "cat": "ipc",
                       "pid": x.client[0], "tid": AUX_TID_OFFSET + x.client[1], "ts": us(x.t_send),
                       "dur": round((x.t_reply - x.t_send) / 1000.0, 3),
                       "args": x.to_dict(m)})

    # ---------------------------------------------------------------- analysis summary
    summary = an.to_dict()
    for ja in an.misses:
        if ja.thread is None or ja.job.t_begin is None:
            continue
        top = ja.top
        aux.add(ja.thread)
        lane = MISS_TID_OFFSET[miss_no % 2]
        miss_no += 1
        miss_tracks.add((ja.thread[0], ja.thread[1], lane))
        ev.append({"ph": "X", "name": f"MISS: {top.kind if top else 'deadline miss'}", "cat": "analysis",
                   "pid": ja.thread[0], "tid": lane + ja.thread[1], "ts": us(ja.job.t_begin),
                   "dur": round((ja.job.t_end - ja.job.t_begin) / 1000.0, 3), "cname": "terrible",
                   "args": {"findings": [f"{f.kind} {f.blamed_us:.0f}us ({f.confidence})" for f in ja.findings],
                            "elapsed_us": ja.job.elapsed_us, "budget_us": ja.job.budget_us}})
    for pid, tid in sorted(aux):
        ev.append({"ph": "M", "name": "thread_name", "pid": pid, "tid": AUX_TID_OFFSET + tid,
                   "args": {"name": f"{m.short((pid, tid))} tid {tid} - message passing"}})
    for pid, tid, lane in sorted(miss_tracks):
        ev.append({"ph": "M", "name": "thread_name", "pid": pid, "tid": lane + tid,
                   "args": {"name": f"{m.short((pid, tid))} tid {tid} - deadline misses"}})
    return {
        "traceEvents": ev,
        "displayTimeUnit": "ns",
        "metadata": {
            "tool": "ddoc (Deadline Doctor for QNX 8.0)",
            "source": m.source,
            "synthetic": m.synthetic,
            "verdict": summary["verdict"],
        },
    }


def crop(trace: dict, a_us: float, b_us: float) -> dict:
    """Keep only what overlaps [a_us, b_us] (trace-relative microseconds)."""
    out, flows = [], {}
    for e in trace["traceEvents"]:
        ph = e.get("ph")
        if ph == "M":
            out.append(e)
        elif ph == "X":
            s, d = e["ts"], e.get("dur", 0)
            if s + d < a_us or s > b_us:
                continue
            e = dict(e)
            e["ts"], e["dur"] = max(s, a_us), round(min(s + d, b_us) - max(s, a_us), 3)
            out.append(e)
        elif ph in ("s", "f"):
            flows.setdefault(e.get("id"), []).append(e)
        elif a_us <= e.get("ts", 0) <= b_us:
            out.append(e)
    for pair in flows.values():   # keep a flow arrow only if both ends are inside
        if all(a_us <= x["ts"] <= b_us for x in pair):
            out.extend(pair)
    trace = dict(trace)
    trace["traceEvents"] = out
    trace.setdefault("metadata", {})["cropped_us"] = [a_us, b_us]
    return trace


def write_perfetto(an: Analysis, path: str, around_miss_ms: float | None = None) -> None:
    """Write Perfetto JSON; ``around_miss_ms`` crops to the trigger miss +- that many ms."""
    trace = render_perfetto(an)
    prim = an.primary or (an.misses[0] if an.misses else None)
    if around_miss_ms is not None and prim is not None and prim.job.t_begin is not None:
        base = an.model.start_ns
        a = (prim.job.t_begin - base) / 1000.0 - around_miss_ms * 1000.0
        b = (prim.job.t_end - base) / 1000.0 + around_miss_ms * 1000.0
        trace = crop(trace, max(a, 0.0), b)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(trace, fh, separators=(",", ":"))
