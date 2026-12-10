# SPDX-License-Identifier: MIT
"""Single-file HTML report: inline CSS + SVG, no external assets, light/dark aware."""

from __future__ import annotations

import html
from datetime import datetime, timezone

from .. import __version__
from ..analyzer import NODE_KINDS, Analysis, BlameNode, JobAnalysis, owner_check_line, verdict
from ..model import TraceModel
from .common import fmt_deadline_id, fmt_ms_rel, fmt_us, job_window, lane_threads

E = html.escape

STATE_CLASS = {
    "RUNNING": "st-run", "READY": "st-ready", "SEND": "st-send", "REPLY": "st-reply",
    "RECEIVE": "st-wait", "NANOSLEEP": "st-sleep", "MUTEX": "st-sync", "CONDVAR": "st-sync",
    "SEM": "st-sync", "JOIN": "st-sync", "DEAD": "st-dead",
}
LEGEND = [("st-run", "running"), ("st-ready", "ready (preempted)"), ("st-send", "send-blocked"),
          ("st-reply", "reply-blocked"), ("st-wait", "receive / other wait"),
          ("st-sleep", "sleep"), ("st-sync", "mutex / sem / condvar"), ("st-irq", "interrupt")]
KIND_CLASS = {
    "PRIORITY_INVERSION": "k-inv", "PREEMPTION": "k-pre", "HEAD_OF_LINE_BLOCKING": "k-hol",
    "SYNC_CONTENTION": "k-sync", "INTERRUPT_LOAD": "k-irq", "SELF_EXECUTION": "k-self",
    "SLOW_SERVER": "k-self", "RELEASE_LATENCY": "k-irq",
    "UNCLASSIFIED": "k-unk",
}

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--fg:#1d2330;--muted:#5d6678;--line:#dfe3ea;--accent:#2f6fde;
--bad:#d64545;--good:#2e9d5b;--warn:#e39b2d;--chip:#eef1f6;
--run:#2e9d5b;--ready:#f0a531;--send:#9466e0;--reply:#4b8fe2;--wait:#d5dae3;--sleep:#e6e9ef;
--sync:#d64545;--irq:#222831;--dead:#9aa3b2;--ipc:#5b4bd1;--grid:#e9ecf1}
@media (prefers-color-scheme:dark){:root{--bg:#0f1218;--card:#171b23;--fg:#e4e8ef;--muted:#9aa4b5;
--line:#2a303c;--accent:#6aa0ff;--bad:#ff6b6b;--good:#4cc27c;--warn:#f2b14f;--chip:#222833;
--run:#42b872;--ready:#f2b14f;--send:#a98af0;--reply:#64a2f2;--wait:#323947;--sleep:#262c37;
--sync:#ff6b6b;--irq:#e4e8ef;--dead:#5c6575;--ipc:#b3a6ff;--grid:#232935}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1180px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:22px;margin:0}h2{font-size:17px;margin:28px 0 10px}h3{font-size:15px;margin:18px 0 8px}
.sub{color:var(--muted);font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:12px 0}
.top{display:flex;gap:16px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.badges{display:flex;gap:6px;flex-wrap:wrap}
.badge{background:var(--chip);border-radius:999px;padding:2px 10px;font-size:12px;color:var(--muted)}
.badge.synth{background:var(--warn);color:#1d1400;font-weight:600}
.verdict{border-left:6px solid var(--bad);font-size:16px;font-weight:600}
.verdict.ok{border-left-color:var(--good)}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--muted);font-weight:600}td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
.miss{color:var(--bad);font-weight:600}
.meter{position:relative;height:10px;background:var(--chip);border-radius:6px;overflow:hidden;margin:6px 0 2px}
.meter>span{position:absolute;top:0;bottom:0;left:0;background:var(--good)}
.meter>span.over{background:var(--bad)}
.meter>i{position:absolute;top:-2px;bottom:-2px;width:2px;background:var(--fg)}
.findings{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px}
.finding{border:1px solid var(--line);border-radius:10px;padding:12px 14px;background:var(--card)}
.finding .kind{display:inline-block;font-weight:700;font-size:12px;letter-spacing:.3px;padding:2px 8px;border-radius:6px;color:#fff}
.k-inv{background:#c0392b}.k-pre{background:#d4801f}.k-hol{background:#7b4fd6}.k-sync{background:#b8325f}
.k-irq{background:#3d4655}.k-self{background:#2f6fde}.k-unk{background:#7a8496}
.finding .amt{float:right;font-weight:700;font-variant-numeric:tabular-nums}
.finding p{margin:8px 0}.finding ul{margin:6px 0 6px 18px;padding:0;color:var(--muted);font-size:13px}
.fix{background:var(--chip);border-radius:8px;padding:8px 10px;font-size:13px}
.conf{font-size:12px;color:var(--muted)}
svg text{fill:var(--fg);font:11px system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
svg .lbl{font-size:12px}svg .muted{fill:var(--muted)}
.st-run{fill:var(--run)}.st-ready{fill:var(--ready)}.st-send{fill:var(--send)}.st-reply{fill:var(--reply)}
.st-wait{fill:var(--wait)}.st-sleep{fill:var(--sleep)}.st-sync{fill:var(--sync)}.st-irq{fill:var(--irq)}
.st-dead{fill:var(--dead)}.st-other{fill:var(--wait)}
.grid{stroke:var(--grid);stroke-width:1}.ipc{stroke:var(--ipc);stroke-width:1.6;fill:none}
.mark-begin{stroke:var(--accent);stroke-width:1.5}.mark-dl{stroke:var(--warn);stroke-width:1.5;stroke-dasharray:4 3}
.mark-miss{stroke:var(--bad);stroke-width:2}
.legend{display:flex;flex-wrap:wrap;gap:12px;font-size:12px;color:var(--muted);margin-top:6px}
.legend i{display:inline-block;width:12px;height:12px;border-radius:3px;margin-right:5px;vertical-align:-2px}
.tree{list-style:none;margin:0;padding-left:18px;font-size:13px}
.tree.root{padding-left:0}
.tree li{margin:3px 0}
.node{display:grid;grid-template-columns:minmax(260px,1fr) 170px 90px;gap:10px;align-items:center}
.node .bar{height:8px;background:var(--chip);border-radius:4px;overflow:hidden}
.node .bar span{display:block;height:100%;background:var(--accent)}
.node .bar span.k-preempted_by{background:var(--ready)}.node .bar span.k-queued_behind{background:var(--send)}
.node .bar span.k-blocked_on_server{background:var(--reply)}.node .bar span.k-self_execution,
.node .bar span.k-server_execution{background:var(--run)}.node .bar span.k-interrupts{background:var(--irq)}
.node .us{text-align:right;font-variant-numeric:tabular-nums;color:var(--muted)}
code{background:var(--chip);border-radius:4px;padding:1px 5px;font-size:12px}
details>summary{cursor:pointer;color:var(--accent);margin:8px 0}
.scroll{overflow-x:auto}
footer{color:var(--muted);font-size:12px;margin-top:36px}
tr.hl td{background:rgba(120,160,255,.10)}
tr.hl td:first-child{box-shadow:inset 3px 0 0 #78a0ff}
"""


def render_html(an: Analysis, max_misses: int = 10) -> str:
    m = an.model
    parts: list[str] = []
    p = parts.append
    p("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
      "<meta name='viewport' content='width=device-width,initial-scale=1'>"
      f"<title>Deadline Doctor report</title><style>{CSS}</style></head><body><main>")
    # header -----------------------------------------------------------------
    badges = [f"{m.cpu_count} CPU", f"{(m.end_ns - m.start_ns) / 1e6:.2f} ms traced",
              f"{len(m.events)} events", f"{len(an.ipc.txns)} IPC transactions"]
    p("<div class='top'><div><h1>Deadline Doctor</h1>"
      f"<div class='sub'>QNX deadline-miss analysis &middot; <code>{E(m.source)}</code></div></div>"
      "<div class='badges'>")
    if m.synthetic:
        p(f"<span class='badge synth' title='{E(m.synthetic)}'>SYNTHETIC TRACE</span>")
    for b in badges:
        p(f"<span class='badge'>{E(b)}</span>")
    p("</div></div>")
    if m.synthetic:
        p(f"<div class='sub' style='margin-top:6px'>Synthetic: {E(m.synthetic)}</div>")
    ok = not an.misses
    p(f"<div class='card verdict{' ok' if ok else ''}'>{E(verdict(an))}</div>")
    owner = owner_check_line(an.mutex_owner_check())
    if owner:
        p(f"<div class='sub' style='margin-top:6px'>{E(owner)}</div>")

    # deadlines ----------------------------------------------------------------
    if an.stats:
        p("<h2>Deadlines</h2><div class='card scroll'><table><tr><th>ID</th><th>Name</th><th>Thread</th>"
          "<th class='num'>Budget</th><th class='num'>Jobs</th><th class='num'>Misses</th>"
          "<th class='num'>Mean</th><th class='num'>P99</th><th class='num'>Max</th></tr>")
        for s in an.stats:
            d = s.deadline
            p(f"<tr><td>{fmt_deadline_id(d.id)}</td><td>{E(d.name or '?')}</td><td>{E(m.label(d.thread) if d.thread else '?')}</td>"
              f"<td class='num'>{_us(d.budget_us)}</td><td class='num'>{s.jobs}</td>"
              f"<td class='num{' miss' if s.misses else ''}'>{s.misses}</td><td class='num'>{_us(s.mean_us)}</td>"
              f"<td class='num'>{_us(s.p99_us)}</td><td class='num'>{_us(s.max_us)}</td></tr>")
        p("</table></div>")
        p(_latency_chart(an))

    # misses -------------------------------------------------------------------
    shown: list[JobAnalysis] = []
    if an.primary:
        shown.append(an.primary)
    shown += [ja for ja in an.misses if ja is not an.primary]
    opened = False
    for i, ja in enumerate(shown[:max_misses]):
        if i == 1:
            p(f"<details><summary>{len(shown) - 1} more miss(es)</summary>")
            opened = True
        p(_job_section(an, ja))
    if opened:
        p("</details>")

    if an.warnings:
        p("<h2>Warnings</h2><div class='card'><ul>")
        for w in an.warnings:
            p(f"<li>{E(w)}</li>")
        p("</ul></div>")
    gen = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    p(f"<footer>Generated by ddoc {__version__} (Deadline Doctor for QNX 8.0) on {gen}. "
      "Open the companion Perfetto JSON at ui.perfetto.dev for the full timeline.</footer>")
    p("</main></body></html>")
    return "".join(parts)


def _us(v: float | int | None) -> str:
    return E(fmt_us(v)).replace(" us", "&nbsp;&micro;s").replace(" ms", "&nbsp;ms")


def _job_section(an: Analysis, ja: JobAnalysis) -> str:
    m = an.model
    j = ja.job
    out: list[str] = []
    o = out.append
    title = f"{ja.deadline.name or '?'} missed at {fmt_ms_rel(m, j.t_end)}"
    o(f"<h2>{E(title)}{' &middot; snapshot trigger' if ja.is_trigger else ''}</h2>")
    el, bud = j.elapsed_us or 0.0, j.budget_us or 0
    scale = max(el, bud, 1) * 1.05
    o("<div class='card'>")
    o(f"<div><b>{E(m.label(ja.thread))}</b>"
      + (f" &middot; priority {ja.priority}" if ja.priority is not None else "")
      + f" &middot; elapsed <b class='miss'>{_us(el)}</b> vs budget {_us(bud)}"
      + (f" &middot; <span class='miss'>+{_us(el - bud)}</span>" if bud and el > bud else "")
      + "</div>")
    o(f"<div class='meter' title='elapsed vs budget'><span class='{'over' if el > bud else ''}' "
      f"style='width:{100 * el / scale:.1f}%'></span><i style='left:{100 * bud / scale:.1f}%'></i></div>")
    o(f"<div class='sub'>job window {E(fmt_ms_rel(m, j.t_begin))} &rarr; {E(fmt_ms_rel(m, j.t_end))}"
      + (" (begin estimated)" if j.begin_estimated else "") + "</div></div>")

    if ja.findings:
        o("<h3>Findings</h3><div class='findings'>")
        for f in ja.findings:
            o(f"<div class='finding'><span class='kind {KIND_CLASS.get(f.kind, 'k-unk')}'>{E(f.kind)}</span>"
              f"<span class='amt'>{_us(f.blamed_us)} &middot; {f.pct:.0f}%</span>"
              f"<div class='conf'>confidence: {E(f.confidence)}</div><p>{E(f.explanation)}</p>")
            if f.evidence:
                o("<ul>" + "".join(f"<li>{E(x)}</li>" for x in f.evidence) + "</ul>")
            o(f"<div class='fix'><b>Fix:</b> {E(f.fix_hint)}</div></div>")
        o("</div>")

    o("<h3>Timeline</h3><div class='card scroll'>")
    o(_swimlanes(an, ja))
    o("<div class='legend'>" + "".join(f"<span><i style='background:var(--{c[3:]})'></i>{E(t)}</span>"
                                       for c, t in LEGEND)
      + "<span><i style='background:var(--ipc)'></i>IPC send / reply</span>"
        "<span><i style='background:var(--warn)'></i>deadline (begin + budget)</span></div></div>")

    o("<h3>Blame tree</h3><div class='card'>")
    o(_tree(m, ja.blame, ja.blame.ns or 1, root=True))
    o("</div>")

    a, b = job_window(ja, m)
    chain = set(ja.chain)

    def inside(x) -> bool:
        return any(t is not None and a <= t <= b for t in (x.t_send, x.t_receive, x.t_reply))
    txns = [x for x in an.ipc.in_window(a, b) if inside(x)]
    mine = [x for x in txns if x.client in chain or x.server in chain]
    rest = [x for x in txns if x not in mine]
    if txns:
        o("<h3>Message passing during this job</h3><div class='card scroll'>"
          "<p class='muted'>Highlighted: round trips of the late task and the threads in its blame chain.</p>"
          "<table><tr><th>#</th><th>Client</th>"
          "<th>Server</th><th class='num'>rcvid</th><th class='num'>Send</th><th class='num'>Send-blocked</th>"
          "<th class='num'>Service</th></tr>")
        shown = mine[:20] + rest[:max(0, 12 - len(mine))]
        for x in shown:
            d = x.to_dict(m)
            hl = " class='hl'" if x in mine else ""
            o(f"<tr{hl}><td>{x.id}</td><td>{E(d['client_label'] or '?')}</td><td>{E(d['server_label'] or '?')}</td>"
              f"<td class='num'>{'' if x.rcvid is None else hex(x.rcvid)}</td>"
              f"<td class='num'>{E(fmt_ms_rel(m, x.t_send))}</td>"
              f"<td class='num'>{_us(d['send_blocked_us'])}</td><td class='num'>{_us(d['service_us'])}</td></tr>")
        o("</table>")
        if len(txns) > len(shown):
            o(f"<p class='muted'>{len(txns) - len(shown)} other transaction(s) in this window are in the "
              "Perfetto export.</p>")
        o("</div>")
    return "".join(out)


def _tree(m: TraceModel, n: BlameNode, total: int, root: bool = False) -> str:
    label = _node_text(m, n)
    pct = 100.0 * n.ns / total
    tip = NODE_KINDS.get(n.kind, "")
    s = (f"<li><div class='node' title='{E(tip)}'><span>{label}</span>"
         f"<span class='bar'><span class='k-{E(n.kind)}' style='width:{pct:.1f}%'></span></span>"
         f"<span class='us'>{_us(n.us)} &middot; {pct:.0f}%</span></div>")
    kids = [c for c in n.children if c.ns >= 500]   # rows that would print as "0 us"
    if kids:
        s += "<ul class='tree'>" + "".join(_tree(m, c, total) for c in kids) + "</ul>"
    s += "</li>"
    return f"<ul class='tree root'>{s}</ul>" if root else s


def _node_text(m: TraceModel, n: BlameNode) -> str:
    p = f" <span class='sub'>prio {n.priority}</span>" if n.priority is not None else ""
    who = E(m.label(n.thread)) if n.thread is not None else ""
    k = n.kind.replace("_", " ")
    if n.kind == "job":
        return f"<b>job</b> {who}{p}"
    if n.kind == "queued_behind":
        return f"<b>{k}</b> {who or 'earlier client'}{p}"
    if n.kind == "interrupts":
        return f"<b>{k}</b> {E(n.state or '')}"
    if n.kind == "backlog":
        return f"<b>backlog</b> previous job late ({E(n.state or '')}) {who}"
    if n.state and n.kind in ("sync_wait", "other_wait", "unresolved"):
        return f"<b>{k}</b> [{E(n.state)}] {who}"
    return f"<b>{k}</b> {who}{p}"


def _swimlanes(an: Analysis, ja: JobAnalysis) -> str:
    m = an.model
    a, b = job_window(ja, m)
    lanes = lane_threads(ja, m, a, b)
    if b <= a or not lanes:
        return "<div class='sub'>no thread state data in this window</div>"
    W, LBL, LANE, TOP = 1100, 230, 30, 26
    plot = W - LBL - 16
    H = TOP + LANE * len(lanes) + 30
    t0 = ja.job.t_begin if ja.job.t_begin is not None else a

    def x(t: int) -> float:
        return LBL + plot * (t - a) / (b - a)

    out = [f"<svg viewBox='0 0 {W} {H}' width='100%' role='img' aria-label='thread timeline'>"
           "<defs><marker id='arr' viewBox='0 0 10 10' refX='9' refY='5' markerWidth='7' markerHeight='7' "
           "orient='auto-start-reverse'><path d='M0,0 L10,5 L0,10 z' style='fill:var(--ipc)'/></marker></defs>"]
    # grid + axis (relative to job begin)
    span_us = (b - a) / 1000
    step = _nice_step(span_us / 8)
    first = (int(((a - t0) / 1000) // step) + 1) * step
    v = first
    while v * 1000 + t0 <= b:
        gx = x(int(t0 + v * 1000))
        out.append(f"<line class='grid' x1='{gx:.1f}' y1='{TOP - 6}' x2='{gx:.1f}' y2='{H - 24}'/>"
                   f"<text class='muted' x='{gx:.1f}' y='{H - 8}' text-anchor='middle'>{v:+g} &micro;s</text>")
        v += step
    rows = {k: i for i, k in enumerate(lanes)}
    for k, i in rows.items():
        y = TOP + i * LANE
        pr = m.priority_at(k, t0)
        out.append(f"<text class='lbl' x='6' y='{y + LANE / 2 + 4:.1f}'>{E(m.label(k))}"
                   f"<tspan class='muted'>{'' if pr is None else f'  p{pr}'}</tspan></text>")
        for s, e, iv in m.timeline(k).clipped(a, b):
            if iv is None:
                continue
            cls = STATE_CLASS.get(iv.state, "st-other")
            w = max(x(e) - x(s), 0.6)
            tip = (f"{m.label(k)}: {iv.state}"
                   + (f" prio {iv.priority}" if iv.priority is not None else "")
                   + f" {(e - s) / 1000:.1f} us @ {(s - t0) / 1000:+.1f} us")
            hgt = LANE - 10 if iv.state in ("RUNNING", "READY") else LANE - 18
            yy = y + (LANE - hgt) / 2
            out.append(f"<rect class='{cls}' x='{x(s):.2f}' y='{yy:.1f}' width='{w:.2f}' height='{hgt}' rx='2'>"
                       f"<title>{E(tip)}</title></rect>")
    # interrupts on top of the running thread's lane
    for cpu, tl in m.interrupts.items():
        for iv in tl.overlapping(a, b):
            run = m.cpu_runs.get(cpu)
            r = run.at(iv.start) if run else None
            if r is None or r.thread not in rows:
                continue
            y = TOP + rows[r.thread] * LANE
            out.append(f"<rect class='st-irq' x='{x(max(iv.start, a)):.2f}' y='{y + 3}' "
                       f"width='{max(x(min(iv.end, b)) - x(max(iv.start, a)), 1.2):.2f}' height='{LANE - 6}'>"
                       f"<title>interrupt {E(iv.state)} {iv.dur / 1000:.1f} us</title></rect>")
    # IPC arrows
    for t in an.ipc.in_window(a, b):
        if t.client not in rows or t.server not in rows:
            continue
        yc = TOP + rows[t.client] * LANE + LANE / 2
        ys = TOP + rows[t.server] * LANE + LANE / 2
        if t.t_send is not None and t.t_receive is not None and a <= t.t_send <= b:
            out.append(f"<path class='ipc' marker-end='url(#arr)' d='M{x(t.t_send):.1f},{yc:.1f} "
                       f"L{x(min(t.t_receive, b)):.1f},{ys:.1f}'><title>MsgSend #{t.id} "
                       f"{E(m.short(t.client))} -> {E(m.short(t.server))}</title></path>")
        if t.t_reply is not None and a <= t.t_reply <= b:
            out.append(f"<path class='ipc' marker-end='url(#arr)' d='M{x(t.t_reply):.1f},{ys:.1f} "
                       f"L{x(t.t_reply) + 0.01:.2f},{yc:.1f}'><title>MsgReply #{t.id}</title></path>")
    # markers
    jb, je = ja.job.t_begin, ja.job.t_end
    if jb is not None:
        out.append(f"<line class='mark-begin' x1='{x(jb):.1f}' y1='{TOP - 14}' x2='{x(jb):.1f}' y2='{H - 24}'/>"
                   f"<text x='{x(jb) + 3:.1f}' y='{TOP - 12}'>begin</text>")
        if ja.job.budget_us:
            dl = jb + ja.job.budget_us * 1000
            if dl <= b:
                out.append(f"<line class='mark-dl' x1='{x(dl):.1f}' y1='{TOP - 14}' x2='{x(dl):.1f}' y2='{H - 24}'/>"
                           f"<text x='{x(dl) + 3:.1f}' y='{TOP - 12}'>deadline</text>")
    out.append(f"<line class='mark-miss' x1='{x(je):.1f}' y1='{TOP - 14}' x2='{x(je):.1f}' y2='{H - 24}'/>"
               f"<text x='{x(je) - 3:.1f}' y='{TOP - 12}' text-anchor='end'>"
               f"{'MISS' if ja.job.missed else 'end'}</text>")
    out.append("</svg>")
    return "".join(out)


def _latency_chart(an: Analysis) -> str:
    """Per-job elapsed time over the whole trace, budget line, misses in red."""
    m = an.model
    jobs = [j for j in an.jobs if j.elapsed_us is not None]
    if len(jobs) < 2:
        return ""
    W, H, L, R, T, B = 1100, 170, 56, 12, 14, 26
    # span of the jobs, not of the whole trace: in a real snapshot other CPUs' buffers can
    # reach back seconds before the first job, which would squeeze the jobs into a sliver
    a = min(j.t_begin if j.t_begin is not None else j.t_end for j in jobs)
    b = max(j.t_end for j in jobs)
    pad = max((b - a) // 50, 1)
    a, b = max(a - pad, m.start_ns), b + pad
    ymax = max(max(j.elapsed_us for j in jobs), max((j.budget_us or 0) for j in jobs)) * 1.1  # type: ignore[type-var]
    ymax = ymax if ymax > 0 else 1.0
    if b <= a:
        b = a + 1

    def x(t: int) -> float:
        return L + (W - L - R) * (t - a) / (b - a)

    def y(us: float) -> float:
        return T + (H - T - B) * (1 - us / ymax)

    out = ["<h3>Job latency over the trace</h3><div class='card scroll'>"
           f"<svg viewBox='0 0 {W} {H}' width='100%' role='img' aria-label='job latency chart'>"]
    for frac in (0, 0.5, 1.0):
        v = ymax * frac
        out.append(f"<line class='grid' x1='{L}' y1='{y(v):.1f}' x2='{W - R}' y2='{y(v):.1f}'/>"
                   f"<text class='muted' x='{L - 6}' y='{y(v) + 4:.1f}' text-anchor='end'>{v:.0f}</text>")
    budgets = {j.budget_us for j in jobs if j.budget_us}
    for bu in budgets:
        out.append(f"<line class='mark-dl' x1='{L}' y1='{y(bu):.1f}' x2='{W - R}' y2='{y(bu):.1f}'/>"
                   f"<text class='muted' x='{W - R}' y='{y(bu) - 4:.1f}' text-anchor='end'>budget {bu} &micro;s</text>")
    bw = max(2.0, min(10.0, (W - L - R) / max(len(jobs), 1) * 0.6))
    for j in jobs:
        cls = "st-sync" if j.missed else "st-run"
        out.append(f"<rect class='{cls}' x='{x(j.t_end) - bw / 2:.1f}' y='{y(j.elapsed_us):.1f}' width='{bw:.1f}' "
                   f"height='{max(y(0) - y(j.elapsed_us), 1):.1f}' rx='1'><title>job ending {E(fmt_ms_rel(m, j.t_end))}: "
                   f"{j.elapsed_us:.0f} us{' MISS' if j.missed else ''}</title></rect>")
    for s in an.snapshots:
        out.append(f"<line class='mark-begin' x1='{x(s.t_ns):.1f}' y1='{T}' x2='{x(s.t_ns):.1f}' y2='{H - B}'/>"
                   f"<text x='{x(s.t_ns) - 3:.1f}' y='{T + 10}' text-anchor='end'>snapshot</text>")
    out.append(f"<text class='muted' x='{L}' y='{H - 6}'>{E(fmt_ms_rel(m, a))}</text>"
               f"<text class='muted' x='{W - R}' y='{H - 6}' text-anchor='end'>{E(fmt_ms_rel(m, b))}</text>")
    out.append("</svg><div class='sub'>elapsed time per job (&micro;s); red = missed</div></div>")
    return "".join(out)


def _nice_step(raw: float) -> float:
    if raw <= 0:
        return 1.0
    mag = 10 ** len(str(int(raw))) / 10 if raw >= 1 else 0.1
    for mult in (1, 2, 5, 10):
        if raw <= mag * mult:
            return mag * mult
    return mag * 10
