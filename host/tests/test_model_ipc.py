# SPDX-License-Identifier: MIT
from ddoc.ipc import reconstruct
from ddoc.model import TraceModel
from ddoc.traceprinter import parse_text

HDR = "  TRACE_CYCLES_PER_SEC:: 1000000000\n         TRACE_CPU_NUM:: 1\n"


def L(t_us: int, rest: str, cpu: int = 0) -> str:
    return f"c:0x{t_us * 1000:016x} CPU:{cpu:02d} {rest}\n"


def model(lines: str) -> TraceModel:
    return TraceModel(parse_text(HDR + lines))


def test_state_intervals_priorities_and_names():
    m = model(
        L(0, "PROCESS :PROCCREATE_NAME ppid:1 pid:100 name:/usr/bin/app")
        + L(0, "PROCESS :PROCTHREAD_NAME pid:100 tid:2 name:worker")
        + L(0, "THREAD  :THRUNNING     pid:100 tid:2 priority:20 policy:2")
        + L(10, "THREAD  :THREADY       pid:100 tid:2 priority:20 policy:2")
        + L(10, "THREAD  :THRUNNING     pid:200 tid:1 priority:30 policy:2")
        + L(25, "THREAD  :THNANOSLEEP   pid:200 tid:1 priority:30 policy:2")
        + L(25, "THREAD  :THRUNNING     pid:100 tid:2 priority:20 policy:2")
        + L(40, "THREAD  :THSEM         pid:100 tid:2")
    )
    tl = m.timeline((100, 2))
    assert [(i.start // 1000, i.end // 1000, i.state, i.priority) for i in tl.items] == [
        (0, 10, "RUNNING", 20), (10, 25, "READY", 20), (25, 40, "RUNNING", 20)]
    # SEM interval has zero length at trace end and is dropped
    th = m.thread((100, 2))
    assert th.short == "app/worker" and th.label == "app/worker[100:2]"
    runs = [(r.start // 1000, r.end // 1000, r.thread) for r in m.cpu_runs[0].items]
    assert runs == [(0, 10, (100, 2)), (10, 25, (200, 1)), (25, 40, (100, 2))]
    assert m.find_threads("app") == [(100, 2)]
    assert m.find_threads("200:1") == [(200, 1)]


def test_context_attribution_and_implicit_preemption():
    m = model(
        L(0, "THREAD  :THRUNNING     pid:100 tid:1 priority:10")
        + L(5, "KER_CALL:MSG_SENDV/11 coid:0x3")
        # pid 200 starts running without a THREADY for pid 100 -> inferred READY
        + L(8, "THREAD  :THRUNNING     pid:200 tid:1 priority:50")
        + L(9, "USREVENT:EVENT:900, d0:0x1 d1:0x10")
        + L(12, "THREAD  :THRECEIVE     pid:200 tid:1 priority:50")
        + L(12, "THREAD  :THRUNNING     pid:100 tid:1 priority:10")
        + L(20, "THREAD  :THREADY       pid:100 tid:1 priority:10")
    )
    ks = [e for e in m.events if e.name == "MSG_SENDV"][0]
    assert ks.thread == (100, 1)
    assert m.user_events[0].thread == (200, 1)
    iv = m.timeline((100, 1)).at(9_000)
    assert iv.state == "READY" and iv.inferred


def test_interrupt_intervals():
    m = model(
        L(0, "THREAD  :THRUNNING     pid:100 tid:1 priority:10")
        + L(10, "INT_ENTR:0x00000000 (0)       IP:0x1")
        + L(13, "INT_EXIT:0x00000000 (0)")
        + L(20, "THREAD  :THREADY       pid:100 tid:1 priority:10")
    )
    assert m.interrupt_ns(0, 0, 20_000) == 3_000
    assert m.interrupt_ns(0, 11_000, 12_000) == 1_000


def test_ipc_transactions_rcvid_reuse_and_reply_variants():
    srv, cli_a, cli_b = "pid:500 tid:1", "pid:600 tid:1", "pid:700 tid:1"
    m = model(
        L(0, f"THREAD  :THRUNNING     {cli_a} priority:20")
        + L(1, "KER_CALL:MSG_SENDV/11 coid:0x40000000")
        + L(1, "COMM    :SND_MESSAGE   rcvid:0x00000004 pid:500")
        + L(1, f"THREAD  :THREPLY       {cli_a} priority:20")
        + L(1, f"THREAD  :THRUNNING     {srv} priority:20")
        + L(1, "COMM    :REC_MESSAGE   rcvid:0x00000004 pid:600")
        + L(5, "KER_CALL:MSG_REPLYV/15 rcvid:0x00000004 status:0x0")
        + L(5, f"THREAD  :THREADY       {cli_a} priority:20")
        + L(5, f"THREAD  :THRECEIVE     {srv} priority:10")
        + L(5, f"THREAD  :THRUNNING     {cli_b} priority:15")
        # same rcvid reused by another client: must be a new transaction
        + L(6, "COMM    :SND_MESSAGE   rcvid:0x00000004 pid:500")
        + L(6, f"THREAD  :THREPLY       {cli_b} priority:15")
        + L(6, f"THREAD  :THRUNNING     {srv} priority:15")
        + L(6, "COMM    :REC_MESSAGE   rcvid:0x00000004 pid:700")
        # reply only visible as COMM:REPLY_MESSAGE
        + L(9, "COMM    :REPLY_MESSAGE tid:1 pid:700")
        + L(9, f"THREAD  :THREADY       {cli_b} priority:15")
        + L(9, "COMM    :REC_MESSAGE   rcvid:0x00000099 pid:800")
    )
    idx = reconstruct(m)
    t1, t2, t3 = idx.txns
    assert (t1.client, t1.server, t1.coid) == ((600, 1), (500, 1), 0x40000000)
    assert (t1.t_send, t1.t_receive, t1.t_reply) == (1_000, 1_000, 5_000)
    assert (t2.client, t2.server, t2.t_reply) == ((700, 1), (500, 1), 9_000)
    assert t2.complete
    assert t3.client is None and t3.t_send is None and not t3.complete  # send predates trace
    assert idx.for_client_at((600, 1), 3_000) is t1
    assert idx.for_client_at((600, 1), 7_000) is None
    assert [z[2] for z in idx.serving((500, 1), 0, 10_000)][:2] == [t1, t2]


def test_rcvid_is_per_server_not_global():
    """rcvids are only unique per server: procnto receiving rcvid 1 must not steal the
    client's open transaction to sensor_srv that also uses rcvid 1 (real QNX 8.0 case)."""
    from ddoc.ipc import reconstruct
    from ddoc.model import TraceModel
    from ddoc.traceprinter import parse_text
    text = ("TRACE_CYCLES_PER_SEC:: 1000000000\nTRACE_CPU_NUM:: 2\n -- KERNEL EVENTS --\n"
            "c:0x0000000000000100 CPU:00 THREAD          :THRUNNING          pid:50 tid:1 priority:60 policy:2\n"
            "c:0x0000000000000200 CPU:00 COMM            :SND_MESSAGE        rcvid:0x00000001 pid:100\n"
            "c:0x0000000000000210 CPU:00 THREAD          :THSEND             pid:50 tid:1 priority:60 policy:2\n"
            "c:0x0000000000000300 CPU:01 THREAD          :THRUNNING          pid:1 tid:17 priority:10 policy:2\n"
            "c:0x0000000000000310 CPU:01 COMM            :REC_MESSAGE        rcvid:0x00000001 pid:1\n"
            "c:0x0000000000000400 CPU:00 THREAD          :THRUNNING          pid:100 tid:1 priority:60 policy:2\n"
            "c:0x0000000000000410 CPU:00 COMM            :REC_MESSAGE        rcvid:0x00000001 pid:100\n"
            "c:0x0000000000000500 CPU:00 KER_CALL        :MSG_REPLYV/15      rcvid:0x00000001\n")
    m = TraceModel(parse_text(text))
    ipc = reconstruct(m)
    mine = [x for x in ipc.txns if x.client == (50, 1)]
    assert len(mine) == 1
    assert mine[0].server == (100, 1) and mine[0].t_reply is not None
