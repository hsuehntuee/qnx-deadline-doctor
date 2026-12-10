# SPDX-License-Identifier: MIT
from ddoc.semantics import Kind, classify
from ddoc.traceprinter import convert_value, parse_args, parse_text

HEADER = """TRACEPRINTER version 1.02
TRACEPARSER LIBRARY version 1.02
 -- HEADER FILE INFORMATION --
       TRACE_FILE_NAME:: /dev/shmem/tracebuffer.kev
  TRACE_CYCLES_PER_SEC:: 1000000000
         TRACE_CPU_NUM:: 2
 -- KERNEL EVENTS --
"""


def test_header_and_basic_events():
    text = HEADER + (
        "t:0x00001000 CPU:00 THREAD  :THRUNNING     pid:1 tid:1\n"
        "t:0x00002000 CPU:01 COMM    :SND_MESSAGE   rcvid:0x0000004f pid:159762\n"
        "t:0x00003000 CPU:00 PROCESS :PROCDESTROY   ppid:426022 pid:1511472\n"
        "t:0x00004000 CPU:00 KER_EXIT:TRACE_EVENT/01 ret_val:0x00000000 empty:0x00000000\n"
    )
    pt = parse_text(text)
    assert pt.cycles_per_sec == 1_000_000_000
    assert pt.cpu_count == 2
    assert pt.header["TRACE_FILE_NAME"] == "/dev/shmem/tracebuffer.kev"
    assert pt.timestamp_bits == 32
    assert [e.name for e in pt.events] == ["THRUNNING", "SND_MESSAGE", "PROCDESTROY", "TRACE_EVENT"]
    run, snd, pd, kx = pt.events
    assert run.kind is Kind.THREAD_STATE and run.sem.state == "RUNNING"
    assert run.args == {"pid": 1, "tid": 1}
    assert snd.cpu == 1 and snd.args["rcvid"] == 0x4F and snd.kind is Kind.IPC_SEND
    assert pd.kind is Kind.PROCESS_DESTROY
    assert kx.args["kcall"] == 1 and kx.args["ret_val"] == 0
    assert run.t_ns == 0x1000 and kx.t_ns == 0x4000


def test_single_colon_header_and_cycles_conversion():
    text = ("TRACE_CYCLES_PER_SEC: 2000000000\n"
            "c:0x0000000000000000 CPU:00 THREAD  :THREADY       pid:5 tid:2 priority:21 policy:2\n"
            "c:0x00000000000007d0 CPU:00 THREAD  :THRUNNING     pid:5 tid:2 priority:21 policy:2\n")
    pt = parse_text(text)
    assert pt.cycles_per_sec == 2_000_000_000
    assert pt.timestamp_bits == 64
    assert pt.events[1].t_ns == 1000  # 2000 cycles at 2 GHz
    assert pt.events[0].args["priority"] == 21


def test_32bit_wraparound_is_unwrapped():
    text = HEADER + (
        "t:0xfffff000 CPU:00 THREAD  :THRUNNING     pid:1 tid:1\n"
        "t:0x00000800 CPU:00 THREAD  :THREADY       pid:1 tid:1\n"
        "t:0x00001000 CPU:00 THREAD  :THRUNNING     pid:1 tid:1\n"
    )
    pt = parse_text(text)
    ts = [e.cycles for e in pt.events]
    assert ts == sorted(ts)
    assert ts[1] - ts[0] == 0x1800


def test_small_backwards_jump_is_not_a_wrap():
    text = HEADER + (
        "t:0x00002000 CPU:00 THREAD  :THRUNNING     pid:1 tid:1\n"
        "t:0x00001ff0 CPU:01 THREAD  :THRUNNING     pid:2 tid:1\n"
    )
    pt = parse_text(text)
    assert [e.cycles for e in pt.events] == [0x1FF0, 0x2000]  # sorted, no 2^32 epoch added


def test_continuation_lines():
    text = HEADER + (
        "t:0x4f8c7ba3 CPU:00 PROCESS :PROCCREATE_NAME\n"
        "                      ppid:1\n"
        "                       pid:1511472\n"
        "                      name:./tracelogger\n"
        "t:0x4f8c7bb0 CPU:00 KER_CALL:MSG_SENDV/11 coid:0x40000000 msg:\"\" (0x00000014)\n"
        "                      sparts:1 rparts:1\n"
    )
    pt = parse_text(text)
    pc, ks = pt.events
    assert pc.kind is Kind.PROCESS_NAME
    assert pc.args == {"ppid": 1, "pid": 1511472, "name": "./tracelogger"}
    assert ks.kind is Kind.KCALL_SEND and ks.args["coid"] == 0x40000000
    assert ks.args["msg"] == "" and ks.args["sparts"] == 1 and ks.args["kcall"] == 11
    assert pt.lines_unparsed == 0


def test_user_events_variants():
    text = HEADER + (
        "t:0x00000010 CPU:00 USREVENT:EVENT:900, d0:0x00000001 d1:0x000001f4\n"
        "t:0x00000020 CPU:00 USREVENT:EVENT:910 STR:\"id=1 name=ctrl_loop budget_us=500\"\n"
        "t:0x00000030 CPU:00 USREVENT:902 d0:1 d1:3120\n"
        "t:0x00000040 CPU:00 USER    :EVENT/903 0x00000002 0x00000001\n"
        "t:0x00000050 CPU:00 USREVENT:EVENT:911 some free text\n"
    )
    pt = parse_text(text)
    a, b, c, d, e = pt.events
    assert all(x.kind is Kind.USER for x in pt.events)
    assert (a.code, a.args["d0"], a.args["d1"]) == (900, 1, 500)
    assert (b.code, b.args["str"]) == (910, "id=1 name=ctrl_loop budget_us=500")
    assert (c.code, c.args["d0"], c.args["d1"]) == (902, 1, 3120)
    assert (d.code, d.args["d0"], d.args["d1"]) == (903, 2, 1)
    assert e.code == 911 and e.args["str"] == "some free text"


def test_unknown_and_odd_lines_are_tolerated():
    text = HEADER + (
        "t:0x00000010 CPU:00 CONTROL: BUFFER sequence = 33, num_events = 714\n"
        "t:0x00000020 CPU:00 INT_ENTR:0x0000001f (31)       IP:0xb032d1c4\n"
        "t:0x00000030 CPU:00 INT_EXIT:0x0000001f (31)\n"
        "t:0x00000040 CPU:00 FROBNICATE:WIBBLE  alpha:beta gamma:0x10 delta:-3\n"
        "this line is garbage\n"
        "t:0x00000050 CPU:00 THREAD  :THFUTURESTATE pid:3 tid:4\n"
    )
    pt = parse_text(text)
    ctrl, ie, ix, frob, fut = pt.events
    assert ctrl.kind is Kind.CONTROL and ctrl.name == "BUFFER"
    assert ctrl.args["sequence"] == 33 and ctrl.args["num_events"] == 714
    assert ie.kind is Kind.INT_ENTER and ie.args["vector"] == 0x1F and ie.args["IP"] == 0xB032D1C4
    assert ix.kind is Kind.INT_EXIT
    assert frob.kind is Kind.OTHER and frob.cls == "FROBNICATE"
    assert frob.args == {"alpha": "beta", "gamma": 16, "delta": -3}
    assert fut.kind is Kind.OTHER  # unknown thread state stays generic
    assert pt.lines_unparsed == 1
    assert "garbage" in pt.unparsed_samples[0]


def test_missing_cycles_per_sec_warns():
    pt = parse_text("t:0x00000010 CPU:00 THREAD  :THRUNNING     pid:1 tid:1\n")
    assert pt.cycles_per_sec == 1_000_000_000
    assert any("CYCLES_PER_SEC" in w for w in pt.warnings)


def test_empty_input():
    pt = parse_text("")
    assert pt.events == [] and pt.lines_unparsed == 0


def test_generic_value_conversion():
    assert convert_value("0x1F") == 31
    assert convert_value("-12") == -12
    assert convert_value('"a b"') == "a b"
    assert convert_value("abc") == "abc"
    assert parse_args('pid:1 name:"x y" count = 3') == {"pid": 1, "name": "x y", "count": 3}


def test_classify_table():
    assert classify("THREAD", "THREPLY").state == "REPLY"
    assert classify("thread", "thready").state == "READY"
    assert classify("KER_CALL", "MSG_REPLYV").kind is Kind.KCALL_REPLY
    assert classify("USREVENT", "EVENT900").kind is Kind.USER
    assert classify("INT_ENTR", "0x1f").kind is Kind.INT_ENTER
    assert classify("NOPE", "NOPE").kind is Kind.OTHER
