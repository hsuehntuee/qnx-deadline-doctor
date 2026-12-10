# SPDX-License-Identifier: MIT
"""Live mode: ddoc_stream framing, status deltas, and a replay through the HTTP server."""

import io
import json
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from ddoc.live import (Frame, LiveState, ProtocolError, heavy_path, make_server, read_frames,
                       run_replay_source)

DATA = Path(__file__).parent / "data" / "qnx800-qemu"


def frames(raw: bytes):
    return list(read_frames(io.BytesIO(raw)))


def test_frames_roundtrip():
    st = b'{"armed":true}'
    raw = (b"H ddoc-stream 1 /tmp/ddoc 200\n" + b"S %d\n" % len(st) + st + b"\n"
           + b"F snap-3.kev 4\n\x00\x01\x02\n\n" + b"S 0\n\n" + b"E 5\nhello\n")
    fs = frames(raw)
    assert [f.kind for f in fs] == ["H", "S", "F", "S", "E"]
    assert fs[1].data == st and fs[2].name == "snap-3.kev" and fs[2].data == b"\x00\x01\x02\n"
    assert fs[3].data == b"" and fs[4].data == b"hello"


@pytest.mark.parametrize("raw", [
    b"F ../../etc/passwd 3\nabc\n",          # path traversal in a file name
    b"F snap-1.kev 10\nabc",                  # truncated payload
    b"S 3\nabcX",                             # missing terminator
    b"S -1\n\n",                              # bad length
    b"Q 1\nx\n",                              # unknown frame
    b"S " + b"9" * 2000 + b"\n",              # header line too long
])
def test_frames_reject_bad_input(raw):
    with pytest.raises(ProtocolError):
        frames(raw)


def test_status_deltas_and_reset(tmp_path):
    s = LiveState(tmp_path)
    got = []
    q = s.subscribe()

    def status(cycles, misses, pid=7):
        return json.dumps({"ring": {"state": "recording"}, "cpus": 2, "cycles_per_sec": 1000,
                           "now_cycles": 5000, "deadlines": [{"id": 1, "name": "ctl", "pid": pid,
                                                             "cycles": cycles, "misses": misses}]}).encode()
    for c, m in ((100, 0), (300, 4), (310, 4), (20, 1)):   # the last one: counters were reset
        s.on_status(status(c, m), time.time())
    while not q.empty():
        msg = q.get().decode()
        if msg.startswith("event: status"):
            got.append(json.loads(msg.split("data: ", 1)[1]))
    assert [(g["jobs"], g["misses"]) for g in got] == [(0, 0), (200, 4), (10, 0), (20, 1)]
    assert any("reset" in e["text"] for e in s.events)
    assert s.offset is not None                    # host time - target time is known


def test_heavy_path_follows_the_biggest_child():
    tree = {"kind": "job", "us": 1000, "children": [
        {"kind": "self_execution", "us": 100, "thread": "a[1:1]"},
        {"kind": "blocked_on_mutex", "us": 900, "thread": "worker[2:2]", "priority": 20, "children": [
            {"kind": "preempted_by", "us": 800, "thread": "hog[3:1]", "priority": 30}]}]}
    p = heavy_path(tree)
    assert [(n["kind"], n["thread"]) for n in p] == [("blocked_on_mutex", "worker"), ("preempted_by", "hog")]


def test_replay_serves_cards_and_reports(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    for f in (DATA / "pipeline").iterdir():
        (src / f.name).write_bytes(f.read_bytes())
    state = LiveState(tmp_path / "out", replay=True, label="test")
    srv = make_server(state, "127.0.0.1", 0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    stop = threading.Event()
    t = threading.Thread(target=run_replay_source, args=(state, src, stop, 0.2), daemon=True)
    t.start()
    try:
        deadline = time.time() + 60
        while time.time() < deadline:
            st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state").read())
            if st["cards"] and (tmp_path / "out" / "snap-1" / "perfetto.json").exists():
                break
            time.sleep(0.2)
        card = st["cards"][0]
        assert card["dominant"] == "PRIORITY_INVERSION"
        assert card["headline"]["chain"][0]["kind"] == "blocked_on_mutex"
        assert st["causes"]["PRIORITY_INVERSION"] >= 40
        html = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
        assert "Deadline Doctor" in html and "EventSource" in html
        rep = urllib.request.urlopen(f"http://127.0.0.1:{port}{card['report']}").read()
        assert b"PRIORITY_INVERSION" in rep
        pf = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}{card['perfetto']}").read())
        assert pf["traceEvents"]
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/annotate", method="POST",
                                     data=b'{"kind":"fault","text":"deploy 1.5"}')
        assert urllib.request.urlopen(req).status == 204
        assert any(e["text"] == "deploy 1.5" and e["kind"] == "fault" for e in state.events)
    finally:
        stop.set()
        srv.shutdown()


def test_on_file_ignores_unexpected_names(tmp_path):
    s = LiveState(tmp_path)
    s.on_frame(Frame("F", "snap-1.exe", b"x"))
    assert not list(tmp_path.iterdir())


def test_latency_windows_are_deduplicated(tmp_path):
    """ddocd repeats its last 32 report windows in every status; each window counts once."""
    s = LiveState(tmp_path)
    q = s.subscribe()

    def status(ws):
        return json.dumps({"ring": {"state": "recording"}, "deadlines": [{
            "id": 1, "name": "ctl", "pid": 7, "budget_us": 800, "cycles": 10, "misses": 0,
            "windows": ws}]}).encode()
    s.on_status(status([[0, 300, 250, 0], [1, 400, 250, 0]]), 100.0)
    s.on_status(status([[0, 300, 250, 0], [1, 400, 250, 0], [2, 1900, 250, 3]]), 100.2)
    got = [w for w in s.windows]
    assert [w["max_us"] for w in got] == [300, 400, 1900]
    assert got[-1]["misses"] == 3 and got[-1]["budget_us"] == 800
    s.on_status(status([[0, 500, 250, 0]]), 101.0)            # counters reset: seq restarts
    assert s.windows[-1]["max_us"] == 500
    while not q.empty():
        q.get()


def test_frame_reader_fuzz_never_crashes(tmp_path):
    """Random damage to a valid ddoc_stream byte stream (truncation, flips, insertions):
    the reader yields frames or raises ProtocolError, nothing else; on_frame never raises."""
    import random
    st = json.dumps({"ring": {"state": "recording"}, "deadlines": [
        {"id": 1, "name": "ctl", "pid": 7, "cycles": 5, "misses": 1, "windows": [[0, 900, 250, 1]]}]}).encode()
    good = (b"H ddoc-stream 1 /tmp/ddoc 200\n" + b"S %d\n" % len(st) + st + b"\n"
            + b"F snap-1.kev 5\nabcde\n" + b"E 3\nbad\n")
    state = LiveState(tmp_path)
    r = random.Random(7)
    for _ in range(600):
        b = bytearray(good)
        for _ in range(r.randint(1, 6)):
            op = r.random()
            if op < 0.4 and b:
                b[r.randrange(len(b))] = r.randrange(256)
            elif op < 0.7:
                b.insert(r.randrange(len(b) + 1), r.randrange(256))
            elif b:
                del b[r.randrange(len(b)):]
        try:
            for f in read_frames(io.BytesIO(bytes(b))):
                if f.kind != "F":          # files would only be written under snap-N names
                    state.on_frame(f)
        except ProtocolError:
            pass
