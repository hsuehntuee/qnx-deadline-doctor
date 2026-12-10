# SPDX-License-Identifier: MIT
"""``ddoc`` command line interface."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_MISS, EXIT_EXPECT = 0, 1, 2, 3, 4

DESCRIPTION = """\
Deadline Doctor for QNX 8.0 - find out WHY a real-time task missed its deadline.

Typical flow:
  ddoc status --target root@qnx-vm          what ddocd sees on the target
  ddoc pull   --target root@qnx-vm          copy new snapshots to ./snaps
  ddoc analyze snaps/snap-1.kev --html r.html --perfetto r.json
No QNX target at hand?  ddoc synth inversion -o x.txt && ddoc analyze x.txt
"""


def _p(msg: str = "") -> None:
    print(msg, flush=True)


def _err(msg: str) -> None:
    print(f"ddoc: error: {msg}", file=sys.stderr, flush=True)


def _add_target(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--target", required=True, metavar="USER@HOST[:PORT]",
                    help="QNX target reachable with ssh (e.g. root@192.168.122.50:22)")
    sp.add_argument("-o", "--ssh-option", action="append", default=[], metavar="KEY=VALUE",
                    help="extra ssh/scp -o option (repeatable), e.g. StrictHostKeyChecking=accept-new")
    sp.add_argument("--timeout", type=float, default=60.0, help="ssh timeout in seconds (default 60)")


def _add_pull_opts(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--remote-dir", default="/tmp/ddoc", help="snapshot directory on the target (default /tmp/ddoc)")
    sp.add_argument("--dest", default="snaps", help="local directory for snapshots (default ./snaps)")
    sp.add_argument("--remote-traceprinter", action="store_true",
                    help="convert .kev to text with traceprinter ON THE TARGET (no SDP needed on this host)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="ddoc", description=DESCRIPTION,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"ddoc {__version__}")
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")

    a = sub.add_parser("analyze", help="root-cause analysis of a snapshot (.kev or traceprinter text)",
                       description="Analyze a Deadline Doctor snapshot and explain every deadline miss.")
    a.add_argument("trace", help="snap-N.kev (needs traceprinter) or traceprinter text output")
    a.add_argument("--sidecar", help="snapshot sidecar JSON (default: <trace>.json next to the trace)")
    a.add_argument("--json", action="store_true", help="print machine-readable JSON instead of the text report")
    a.add_argument("--html", metavar="OUT.html", help="also write a self-contained HTML report")
    a.add_argument("--perfetto", metavar="OUT.json", help="also write a Perfetto / Chrome trace JSON")
    a.add_argument("--traceprinter", metavar="PATH", help="traceprinter executable (default: $QNX_HOST/usr/bin, PATH)")
    a.add_argument("--misses", type=int, default=1, metavar="N",
                   help="number of misses to detail in the text report (default 1: the trigger)")
    a.add_argument("--width", type=int, default=72, help="ASCII timeline width in columns (default 72)")
    a.add_argument("--fail-on-miss", action="store_true",
                   help=f"exit with status {EXIT_MISS} if the trace contains a deadline miss (for CI)")
    a.add_argument("--expect-absent", metavar="KIND[,KIND]",
                   help=f"exit with status {EXIT_EXPECT} if any analyzed miss's top finding is one of "
                   "these kinds ('interference' = PREEMPTION, PRIORITY_INVERSION, "
                   "HEAD_OF_LINE_BLOCKING, SYNC_CONTENTION)")
    a.add_argument("--expect", metavar="KIND",
                   help=f"exit with status {EXIT_EXPECT} unless the trigger miss's top finding is KIND "
                   "(e.g. PRIORITY_INVERSION), or 'none' for no misses at all (demo / regression check)")

    pf = sub.add_parser("perfetto", help="convert a snapshot to Perfetto / Chrome trace JSON",
                        description="Write a trace that opens at https://ui.perfetto.dev")
    pf.add_argument("trace")
    pf.add_argument("-o", "--output", required=True, metavar="OUT.json")
    pf.add_argument("--around-miss", type=float, metavar="MS",
                    help="keep only the trigger miss +- MS milliseconds (small file that opens on the problem)")
    pf.add_argument("--sidecar")
    pf.add_argument("--traceprinter", metavar="PATH")

    ca = sub.add_parser("calibrate", help="check a real trace against the parser's format assumptions",
                        description="Report which traceprinter format assumptions, "
                        "A1 to A30, hold for this trace, and list event names the semantics table "
                        "does not map yet. Run it on the first real QNX 8.0 snapshot.")
    ca.add_argument("trace")
    ca.add_argument("--sidecar")
    ca.add_argument("--traceprinter", metavar="PATH")
    ca.add_argument("--json", action="store_true", help="print machine-readable JSON")
    ca.add_argument("--top", type=int, default=25, help="rows of the event histogram to show (default 25)")

    ck = sub.add_parser("check", help="analyze every snapshot of a run and check the dominant cause (CI gate)",
                        description="Analyze all snapshots in a directory and compare the dominant top "
                        "finding over all their misses with what you expect.")
    ck.add_argument("dir", help="directory with snap-N.kev/.txt(.gz) + snap-N.json")
    ck.add_argument("--expect", metavar="KIND", help="expected dominant finding, or 'none' (no misses)")
    ck.add_argument("--expect-absent", metavar="KIND[,KIND]",
                    help="fail if any miss has one of these top findings ('interference' = all four)")
    ck.add_argument("--traceprinter", metavar="PATH")

    pl = sub.add_parser("pull", help="copy new snapshots from the target (ssh/scp)")
    _add_target(pl)
    _add_pull_opts(pl)

    w = sub.add_parser("watch", help="poll the target, pull and analyze new snapshots as they appear")
    _add_target(w)
    _add_pull_opts(w)
    w.add_argument("--interval", type=float, default=2.0, help="poll interval in seconds (default 2)")
    w.add_argument("--html", action="store_true", help="write <snapshot>.html next to each pulled snapshot")
    w.add_argument("--traceprinter", metavar="PATH")
    w.add_argument("--polls", type=int, default=None, help=argparse.SUPPRESS)

    lv = sub.add_parser("live", help="live dashboard: stream misses from the target and diagnose them as they happen",
                        description="Stream ddocd's status and every new snapshot from the target over one "
                        "ssh channel (target program ddoc_stream), analyze each snapshot as it arrives "
                        "and serve a live dashboard on http://127.0.0.1:PORT. --replay DIR runs the same "
                        "dashboard from saved snapshots, without a target.")
    lv.add_argument("--target", metavar="USER@HOST[:PORT]", help="QNX target reachable with ssh")
    lv.add_argument("-o", "--ssh-option", action="append", default=[], metavar="KEY=VALUE")
    lv.add_argument("--remote-dir", default="/tmp/ddoc", help="snapshot directory on the target (default /tmp/ddoc)")
    lv.add_argument("--stream-bin", default="ddoc/ddoc_stream",
                    help="ddoc_stream on the target (default ddoc/ddoc_stream, as deployed by qemu/deploy.sh)")
    lv.add_argument("--interval-ms", type=int, default=200, help="status sample interval in ms (default 200)")
    lv.add_argument("--all", action="store_true", help="also stream the snapshots already on the target")
    lv.add_argument("--replay", metavar="DIR", help="replay saved snapshots instead of connecting to a target")
    lv.add_argument("--replay-period", type=float, default=3.0, help="seconds between replayed snapshots (default 3)")
    lv.add_argument("--loop", action="store_true", help="replay forever")
    lv.add_argument("--port", type=int, default=8765, help="dashboard port (default 8765)")
    lv.add_argument("--bind", default="127.0.0.1", help="dashboard address (default 127.0.0.1: this host only)")
    lv.add_argument("--out", default=None, help="where snapshots, reports and traces go (default live-logs/<time>)")
    lv.add_argument("--traceprinter", metavar="PATH")
    lv.add_argument("--around-miss", type=float, default=40.0, metavar="MS",
                    help="Perfetto trace per snapshot: trigger miss +- MS (default 40)")
    lv.add_argument("--duration", type=float, default=None, help=argparse.SUPPRESS)

    st = sub.add_parser("status", help="show ddocd state (cat /dev/ddoc on the target)")
    _add_target(st)
    st.add_argument("--json", action="store_true", help="print the raw JSON")

    mc = sub.add_parser("mcp", help="run the MCP server on stdio (needs: pip install \"ddoc[mcp]\")")
    mc.add_argument("--snap-dir", default=None, help="snapshot directory (default $DDOC_SNAP_DIR or ./snaps)")
    mc.add_argument("--traceprinter", metavar="PATH")

    from .synth import SCENARIO_HELP, SCENARIOS
    sy = sub.add_parser("synth", help="generate a synthetic traceprinter text trace (no target needed)",
                        description="Simulate a demo scenario and write traceprinter-style text.\n\n"
                        + "\n".join(f"  {k:<10} {v}" for k, v in SCENARIO_HELP.items())
                        + "\n\nThe output is labelled SYNTHETIC and every report says so.",
                        formatter_class=argparse.RawDescriptionHelpFormatter)
    sy.add_argument("scenario", metavar="SCENARIO", help="|".join(SCENARIOS) + " ('preemption' also accepted)")
    sy.add_argument("-o", "--output", metavar="OUT.txt", help="output file (default: stdout)")
    sy.add_argument("--sidecar", metavar="OUT.json", help="also write a ddocd-style snapshot sidecar (trigger: miss, or manual if none)")
    sy.add_argument("--seed", type=int, default=1)
    sy.add_argument("--duration-ms", type=float, default=30.0, help="simulated time if no miss fires (default 30)")
    sy.add_argument("--post-ms", type=float, default=5.0, help="capture window after the first miss (default 5)")
    sy.add_argument("--timestamps", choices=("long", "short"), default="long",
                    help="long: c:0x%%016c (64-bit, as `ddoc` runs traceprinter); short: t:0x%%08c (default output)")
    return ap


# --------------------------------------------------------------------------- commands
def cmd_analyze(args: argparse.Namespace) -> int:
    from .analyzer import analyze_path
    from .output.html import render_html
    from .output.perfetto import write_perfetto
    from .output.text import render_text

    an = analyze_path(args.trace, sidecar=args.sidecar, traceprinter=args.traceprinter)
    if args.json:
        _p(json.dumps(an.to_dict(), indent=2))
    else:
        sys.stdout.write(render_text(an, timeline_cols=max(20, args.width), max_misses=max(1, args.misses)))
    if args.html:
        Path(args.html).write_text(render_html(an), encoding="utf-8")
        print(f"wrote {args.html}", file=sys.stderr)
    if args.perfetto:
        write_perfetto(an, args.perfetto)
        print(f"wrote {args.perfetto} (open at https://ui.perfetto.dev)", file=sys.stderr)
    if args.expect_absent:
        ok, got = check_expect_absent(an, args.expect_absent)
        print(f"expect absent {args.expect_absent}: {'PASS' if ok else 'FAIL'} ({got})", file=sys.stderr)
        if not ok:
            return EXIT_EXPECT
    if args.expect:
        ok, got = check_expect(an, args.expect)
        print(f"expect {args.expect.upper()}: {'PASS' if ok else 'FAIL'} (got {got})", file=sys.stderr)
        if not ok:
            return EXIT_EXPECT
    if args.fail_on_miss and an.misses:
        return EXIT_MISS
    return EXIT_OK


def check_expect(an, expect: str) -> tuple[bool, str]:
    """Compare the analysis with an expected outcome: a finding kind or 'none'."""
    from .analyzer import FINDING_KINDS
    want = expect.strip().upper()
    if want != "NONE" and want not in FINDING_KINDS:
        raise ValueError(f"--expect must be 'none' or one of {', '.join(FINDING_KINDS)}")
    if not an.misses:
        return want == "NONE", "no misses"
    # The dominant cause over all analyzed misses decides: a single miss (even the trigger)
    # can be atypical - a VM hiccup inside a critical section, or a backlog miss.
    tops = [ja.top.kind for ja in an.misses if ja.top]
    trig = (an.primary or an.misses[0]).top
    trig_kind = trig.kind if trig else "no finding"
    dominant = max(set(tops), key=lambda k: (tops.count(k), k == trig_kind)) if tops else "no finding"
    got = f"{dominant} in {tops.count(dominant)}/{len(tops)} misses"
    if dominant != trig_kind:
        got += f"; trigger miss: {trig_kind}"
    return want == dominant, got


class _Combined:
    """Analyses of several snapshots seen as one: their misses together."""
    def __init__(self, analyses):
        self.misses = [ja for an in analyses for ja in an.misses]
        self.primary = next((an.primary for an in analyses if an.primary), None)


def cmd_check(args: argparse.Namespace) -> int:
    import collections
    from .analyzer import analyze_path, owner_check_line
    from .snapshot import list_snapshots
    snaps = sorted(list_snapshots(args.dir), key=lambda s: (s.seq is None, s.seq or 0))
    analyses = []
    for s in snaps:
        an = analyze_path(s.trace, sidecar=s.sidecar, traceprinter=args.traceprinter)
        analyses.append(an)
        c = collections.Counter(ja.top.kind for ja in an.misses if ja.top)
        _p(f"{s.trace.name:<22} {len(an.misses):3d} misses  " + ", ".join(f"{k} {n}" for k, n in c.most_common()))
    both = _Combined(analyses)
    owners: collections.Counter = collections.Counter()
    for an in analyses:
        owners.update(an.mutex_owner_check())
    owner = owner_check_line(owners)
    if owner:
        _p(owner)
    rc = EXIT_OK
    if args.expect_absent:
        ok, got = check_expect_absent(both, args.expect_absent)
        _p(f"expect absent {args.expect_absent}: {'PASS' if ok else 'FAIL'} ({got})")
        rc = rc if ok else EXIT_EXPECT
    if args.expect:
        ok, got = check_expect(both, args.expect)
        _p(f"expect {args.expect.upper()}: {'PASS' if ok else 'FAIL'} ({got}; {len(snaps)} snapshot(s))")
        rc = rc if ok else EXIT_EXPECT
    return rc


def check_expect_absent(an, kinds: str) -> tuple[bool, str]:
    """No analyzed miss may have one of ``kinds`` as its top finding."""
    from .analyzer import FINDING_KINDS, INTERFERENCE_KINDS
    want: set[str] = set()
    for k in kinds.upper().split(","):
        k = k.strip()
        if k == "INTERFERENCE":
            want |= set(INTERFERENCE_KINDS)
        elif k in FINDING_KINDS:
            want.add(k)
        elif k:
            raise ValueError(f"--expect-absent: unknown kind {k!r}")
    tops = [ja.top.kind for ja in an.misses if ja.top]
    bad = sorted({t for t in tops if t in want})
    summary = (f"{len(an.misses)} miss(es); top findings: "
               + (", ".join(f"{k} x{tops.count(k)}" for k in sorted(set(tops))) or "none"))
    return not bad, summary


def cmd_perfetto(args: argparse.Namespace) -> int:
    from .analyzer import analyze_path
    from .output.perfetto import write_perfetto

    an = analyze_path(args.trace, sidecar=args.sidecar, traceprinter=args.traceprinter)
    write_perfetto(an, args.output, args.around_miss)
    _p(f"wrote {args.output} - open it at https://ui.perfetto.dev")
    return EXIT_OK


def cmd_calibrate(args: argparse.Namespace) -> int:
    from .calibrate import FAIL, calibrate_path, render_calibration

    cal = calibrate_path(args.trace, sidecar=args.sidecar, traceprinter=args.traceprinter)
    if args.json:
        _p(json.dumps(cal.to_dict(), indent=2))
    else:
        sys.stdout.write(render_calibration(cal, top=max(1, args.top)))
    return EXIT_ERROR if cal.worst == FAIL else EXIT_OK


def _target(args):
    from .remote import Target
    t = Target.parse(args.target, args.ssh_option)
    t.timeout = args.timeout
    return t


def cmd_pull(args: argparse.Namespace) -> int:
    from .remote import pull
    new = pull(_target(args), args.remote_dir, args.dest, args.remote_traceprinter, log=_p)
    _p(f"{len(new)} new snapshot(s) in {args.dest}")
    return EXIT_OK


def cmd_watch(args: argparse.Namespace) -> int:
    from .analyzer import analyze_path
    from .output.html import render_html
    from .output.text import render_text
    from .remote import watch

    def on_new(path: Path) -> None:
        try:
            an = analyze_path(path, traceprinter=args.traceprinter)
        except Exception as exc:  # keep watching even if one snapshot is bad
            _err(f"{path}: {exc}")
            return
        sys.stdout.write("\n" + render_text(an))
        if args.html:
            out = path.with_suffix(".html")
            out.write_text(render_html(an), encoding="utf-8")
            _p(f"wrote {out}")

    _p(f"watching {args.target}:{args.remote_dir} every {args.interval:g}s (Ctrl-C to stop)")
    try:
        watch(_target(args), on_new, args.remote_dir, args.dest, args.interval,
              args.remote_traceprinter, log=_p, max_polls=args.polls)
    except KeyboardInterrupt:
        _p("stopped")
    return EXIT_OK


def cmd_live(args: argparse.Namespace) -> int:
    import shlex
    import threading
    import time as _time

    from .live import LiveState, find_traceprinter, make_server, run_replay_source, run_ssh_source
    from .remote import RemoteError, Target

    if not args.target and not args.replay:
        _err("ddoc live: give --target USER@HOST[:PORT] or --replay DIR")
        return EXIT_USAGE
    out = Path(args.out or Path("live-logs") / _time.strftime("%Y%m%d-%H%M%S"))
    tp = args.traceprinter or find_traceprinter()
    label = f"replay {args.replay}" if args.replay else args.target
    state = LiveState(out, traceprinter=tp, label=label, replay=bool(args.replay),
                      around_ms=args.around_miss, log=_p)
    try:
        srv = make_server(state, args.bind, args.port)
    except OSError as exc:
        _err(f"ddoc live: cannot listen on {args.bind}:{args.port}: {exc}")
        return EXIT_USAGE
    stop = threading.Event()
    if args.replay:
        src = threading.Thread(target=run_replay_source, daemon=True,
                               args=(state, Path(args.replay), stop, args.replay_period, args.loop))
    else:
        try:
            target = Target.parse(args.target, args.ssh_option + ["ServerAliveInterval=5", "ServerAliveCountMax=3"])
        except RemoteError as exc:
            _err(str(exc))
            return EXIT_USAGE
        remote = (f"{shlex.quote(args.stream_bin)} -d {shlex.quote(args.remote_dir)} -i {int(args.interval_ms)}"
                  + (" -a" if args.all else ""))
        if not tp:
            _p("warning: no traceprinter on this host (source qnxsdp-env.sh); .kev snapshots cannot be analyzed")
        src = threading.Thread(target=run_ssh_source, daemon=True, args=(state, target.ssh_cmd(remote), stop))
    src.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _p(f"ddoc live: dashboard on http://{args.bind}:{args.port}  ({label}; files in {out}; Ctrl-C to stop)")
    try:
        t_end = _time.time() + args.duration if args.duration else None
        while t_end is None or _time.time() < t_end:
            _time.sleep(0.5)
    except KeyboardInterrupt:
        _p("stopping")
    stop.set()
    srv.shutdown()
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    from .remote import format_status, status
    data = status(_target(args))
    if args.json:
        _p(json.dumps(data, indent=2))
    else:
        sys.stdout.write(format_status(data))
    return EXIT_OK


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import run_stdio
    run_stdio(args.snap_dir, args.traceprinter)
    return EXIT_OK


def cmd_synth(args: argparse.Namespace) -> int:
    from .synth import generate
    res = generate(args.scenario, seed=args.seed, duration_ms=args.duration_ms,
                   post_ms=args.post_ms, timestamp=args.timestamps)
    if args.output:
        Path(args.output).write_text(res.text, encoding="utf-8")
        print(f"wrote {args.output}: synthetic '{res.scenario}' scenario, "
              f"{len(res.text.splitlines())} lines, {res.misses} miss(es)", file=sys.stderr)
    else:
        sys.stdout.write(res.text)
    if args.sidecar:
        Path(args.sidecar).write_text(json.dumps(res.sidecar, indent=2), encoding="utf-8")
        print(f"wrote {args.sidecar} (trigger: {res.sidecar['trigger']['kind']})", file=sys.stderr)
    return EXIT_OK


COMMANDS = {
    "analyze": cmd_analyze, "perfetto": cmd_perfetto, "calibrate": cmd_calibrate, "check": cmd_check, "pull": cmd_pull, "watch": cmd_watch,
    "status": cmd_status, "mcp": cmd_mcp, "synth": cmd_synth, "live": cmd_live,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return EXIT_USAGE
    from .mcp_server import MissingDependency
    from .remote import RemoteError
    from .traceprinter import TraceprinterError
    try:
        return COMMANDS[args.cmd](args)
    except (FileNotFoundError, TraceprinterError, RemoteError, MissingDependency, ValueError) as exc:
        _err(str(exc))
        return EXIT_ERROR
    except BrokenPipeError:  # e.g. `ddoc analyze x | head`
        return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
