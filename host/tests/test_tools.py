# SPDX-License-Identifier: MIT
import importlib.util
import json
from pathlib import Path

import pytest

from ddoc.mcp_server import DdocTools, MissingDependency, build_server
from ddoc.remote import RemoteError, Target, format_status, histogram_sparkline
from ddoc.snapshot import list_snapshots
from ddoc.synth import generate


@pytest.fixture()
def snapdir(tmp_path):
    for seq, sc in ((1, "inversion"), (2, "hol")):
        res = generate(sc)
        (tmp_path / f"snap-{seq}.txt").write_text(res.text, encoding="utf-8")
        (tmp_path / f"snap-{seq}.json").write_text(json.dumps(res.sidecar), encoding="utf-8")
    (tmp_path / "notes.json").write_text("{}", encoding="utf-8")
    return tmp_path


def test_list_snapshots(snapdir):
    snaps = list_snapshots(snapdir)
    assert [s.seq for s in snaps] == [2, 1]
    assert snaps[0].sidecar is not None
    assert snaps[0].info()["trigger"]["deadline_id"] == 1


def test_mcp_tools(snapdir):
    t = DdocTools(snapdir)
    assert len(t.list_snapshots()) == 2
    res = t.analyze_snapshot("snap-1")
    assert res["misses"][0]["findings"][0]["kind"] == "PRIORITY_INVERSION"
    assert "report_text" in res
    tl = t.thread_timeline("snap-1.txt", "sensor_srv", start_ms=9.5, end_ms=14)
    states = {iv["state"] for iv in tl["threads"][0]["intervals"]}
    assert {"RUNNING", "READY"} <= states
    tx = t.ipc_transactions("snap-2", thread="bulk_client")
    assert tx and all("bulk_client" in (x["client_label"] or "") for x in tx)
    ex = t.explain_finding("head_of_line_blocking", path="snap-2")
    assert ex["in_this_snapshot"] and "thread pool" in ex["qnx_notes"]
    with pytest.raises(ValueError):
        t.thread_timeline("snap-1", "no-such-thread")
    with pytest.raises(ValueError):
        t.explain_finding("NOT_A_KIND")
    with pytest.raises(FileNotFoundError):
        t.analyze_snapshot("snap-99")


def test_build_server_without_mcp_package():
    if importlib.util.find_spec("mcp") is not None:
        pytest.skip("mcp installed")
    with pytest.raises(MissingDependency, match="pip install"):
        build_server()


def test_target_parse():
    t = Target.parse("root@10.0.2.15:2222", ["StrictHostKeyChecking=accept-new"])
    assert (t.host, t.port) == ("root@10.0.2.15", 2222)
    assert Target.parse("qnxvm").port is None
    t6 = Target.parse("root@[fe80::1]:22")
    assert (t6.host, t6.port) == ("root@fe80::1", 22)
    with pytest.raises(RemoteError):
        Target.parse("  ")


def test_ssh_command_shape(monkeypatch):
    monkeypatch.setattr("ddoc.remote.shutil.which", lambda n: f"/usr/bin/{n}")
    t = Target.parse("root@h:2200", ["X=1"])
    cmd = t.ssh_cmd("cat /dev/ddoc")
    assert cmd[0] == "/usr/bin/ssh" and "BatchMode=yes" in cmd and "X=1" in cmd
    assert cmd[cmd.index("-p") + 1] == "2200" and cmd[-2:] == ["root@h", "cat /dev/ddoc"]
    scp = t.scp_cmd("/tmp/ddoc/snap-1.kev", "out")
    assert scp[scp.index("-P") + 1] == "2200" and scp[-2] == "root@h:/tmp/ddoc/snap-1.kev"


def test_format_status():
    data = {"armed": True, "ring": {"state": "recording", "kbytes": 8192}, "snapshots": 3,
            "snapshot_dir": "/tmp/ddoc",
            "deadlines": [{"id": 1, "name": "ctrl_loop", "pid": 123, "tid": 2, "budget_us": 500,
                           "cycles": 10000, "misses": 3, "max_us": 3120, "last_us": 180,
                           "hist_log2_us": [0] * 7 + [9000, 990, 7, 0, 3] + [0] * 12}]}
    out = format_status(data)
    assert "ARMED" in out and "ctrl_loop" in out and "123:2" in out
    assert histogram_sparkline([0, 0, 5, 10, 0, 1]).startswith("2^2us [")
    assert histogram_sparkline([0, 0]) == ""
    assert "(no registered deadlines)" in format_status({"armed": False})


def test_format_status_extended_fields():
    data = {"armed": True, "active": True, "miss_notifications": 4,
            "ring": {"state": "capturing", "kbytes": 4096, "logger_pid": 4242},
            "snapshots": 2, "last_snapshot": 2, "post_ms": 20, "cooldown_ms": 2000,
            "triggers": 5, "dropped_triggers": 3, "failed_snapshots": 0, "cycles_per_sec": 2400000000,
            "cpus": 2, "last_error": "tracelogger exited with status 1", "future_key": {"x": 1},
            "deadlines": [{"id": 0x40012301, "name": "loop", "pid": 1, "tid": 2}]}
    out = format_status(data)
    for s in ("capturing", "tracelogger pid 4242", "dropped triggers: 3", "cooldown_ms: 2000",
              "LAST ERROR: tracelogger exited", "0x40012301", "2 CPU(s)"):
        assert s in out


def test_pull_keys_on_sidecar(tmp_path, monkeypatch):
    import ddoc.remote as remote
    calls = []

    def fake_ssh(target, command, timeout=None):
        calls.append(("ssh", command))
        if command.startswith("ls"):
            # snap-3 has no sidecar yet -> still being written, must be skipped
            return "ring.kev\nsnap-1.kev\nsnap-1.json\nsnap-2.kev\nsnap-2.json\nsnap-3.kev\n"
        if command.startswith("traceprinter"):
            return "c:0x0 CPU:00 THREAD  :THRUNNING     pid:1 tid:1\n"
        raise AssertionError(command)

    def fake_run(cmd, timeout):
        src, dst = cmd[-2], Path(cmd[-1])
        calls.append(("scp", src))
        if src.endswith(".json"):
            dst.write_text(json.dumps({"seq": 1, "kev": "/tmp/ddoc/snap-1.kev", "trigger": {"kind": "manual"}}))
        else:
            dst.write_bytes(b"\x00kev")

    monkeypatch.setattr(remote, "ssh", fake_ssh)
    monkeypatch.setattr(remote, "_run", fake_run)
    t = Target.parse("root@h")
    (tmp_path / "snap-2.json").write_text("{}")
    (tmp_path / "snap-2.kev").write_bytes(b"\x00")  # already pulled
    new = remote.pull(t, "/tmp/ddoc", tmp_path, log=lambda m: None)
    assert [p.name for p in new] == ["snap-1.kev"]
    assert (tmp_path / "snap-1.json").exists() and not list(tmp_path.glob(".*.part"))
    assert ("scp", "root@h:/tmp/ddoc/snap-1.kev") in calls
    assert not any("snap-3" in c[1] for c in calls)
    new = remote.pull(t, "/tmp/ddoc", tmp_path, remote_traceprinter=True)
    assert new == []  # nothing new the second time
