#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Record the real demo on the QEMU target as asciinema v2 casts (one per scene).

Run in WSL/Linux from the repository root, with QNX SDP 8.0 installed and the image built
(`qemu/bringup.sh` once):

    python3 tools/media/record_demo.py --out docs/submission/media/casts

Every command shown in a cast is the command that really ran. Two shell functions keep
them short:  `qnx ARGS` = ssh to the QEMU target (127.0.0.1:2222, see qemu/run_usernet.sh),
`ddoc ARGS` = the host tool from host/src.  Play a cast with `asciinema play scene.cast`
or render it with tools/media/make_video.py.
"""

from __future__ import annotations

import argparse
import json
import os
import pty
import select
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
COLS, ROWS = 110, 32
KEY = os.path.expanduser("~/.ssh/id_ed25519")
SSH = (f"ssh -i {KEY} -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null "
       f"-o LogLevel=ERROR -o BatchMode=yes -p 2222 root@127.0.0.1")
DDOC_SSH = f"-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o IdentityFile={KEY}"
# `ddoc pull` gets the throw-away VM's ssh options from DDOC_SSH (not shown, to keep it short)
PRELUDE = f"""
source ~/qnx800/qnxsdp-env.sh >/dev/null
qnx() {{ {SSH} "$@"; }}
ddoc() {{ if [ "$1" = pull ]; then shift; set -- pull {DDOC_SSH} "$@"; fi
         PYTHONPATH={REPO}/host/src python3 -m ddoc "$@"; }}
export PATH={REPO}/qemu:$PATH
mkdir -p /tmp/ddoc-rec && cd /tmp/ddoc-rec
"""



def scene_cmds(snaps: str) -> list[dict]:
    def demo(s: str, t: int = 5) -> str:
        return f"qnx ddoc/run_demo.sh -q -s -t {t} -d /tmp/ddoc/{s} {s}"

    def pull(s: str) -> str:
        return f"ddoc pull --target root@127.0.0.1:2222 --remote-dir /tmp/ddoc/{s} --dest snaps/{s} | tail -n 1"

    return [
        {"name": "01-boot", "title": "Boot QNX 8.0 in QEMU and run hello",
         "cmds": ["run_usernet.sh start",
                  "until qnx true 2>/dev/null; do sleep 1; done",
                  "qnx uname -a",
                  "qnx ddoc/hello"]},
        {"name": "02-pipeline-ok", "title": "AV pipeline: sensor -> fusion -> control -> actuator",
         "cmds": [demo("pipeline-ok", 6)]},
        {"name": "03-pipeline", "title": "The same pipeline with one changed line: PTHREAD_PRIO_NONE",
         "cmds": [demo("pipeline", 6), pull("pipeline")]},
        {"name": "04-analyze", "title": "Host: ddoc analyze on the real snapshot",
         "cmds": ["ddoc analyze snaps/pipeline/{best}.kev --width 64 | sed -n '/^VERDICT/,/^  Timeline/p' | head -n 36"]},
        {"name": "05-other-faults", "title": "Three more faults: message-passing inversion, head-of-line, preemption",
         "cmds": [demo("inversion", 4), pull("inversion"),
                  "ddoc analyze snaps/inversion/snap-1.kev | grep '^VERDICT'",
                  demo("hol", 4), pull("hol"),
                  "ddoc analyze snaps/hol/snap-1.kev | grep '^VERDICT'",
                  demo("preempt", 4), pull("preempt"),
                  "ddoc analyze snaps/preempt/snap-1.kev | grep '^VERDICT'"]},
        {"name": "06-shutdown", "title": "Stop the VM",
         "cmds": ["run_usernet.sh stop"]},
    ]


# Picks the pulled pipeline snapshot whose trigger miss shows the mutex chain directly
# (the first snapshot can be a backlog miss: released while the previous job was stuck).
PICK = f"""
import glob, os, sys
sys.path.insert(0, "{REPO}/host/src")
from ddoc.analyzer import analyze_path
for f in sorted(glob.glob("/tmp/ddoc-rec/snaps/pipeline/snap-*.kev"), key=lambda p: int(p.split("-")[-1][:-4])):
    p = analyze_path(f).primary
    if p and p.top and p.top.kind == "PRIORITY_INVERSION" and "through a mutex" in p.top.explanation:
        print(os.path.basename(f)[:-4]); break
else:
    print("snap-1")
"""


def run_cast(path: Path, title: str, cmds: list[str]) -> float:
    events: list[tuple[float, str, str]] = []
    t0 = time.monotonic()
    env = dict(os.environ, TERM="xterm", COLUMNS=str(COLS), LINES=str(ROWS))
    for cmd in cmds:
        quiet = cmd.startswith("until ")
        if not quiet:
            events.append((time.monotonic() - t0, "i", cmd))   # marker: renderer types this
            events.append((time.monotonic() - t0, "o", f"$ {cmd}\r\n"))
        pid, fd = pty.fork()
        if pid == 0:
            os.execvpe("bash", ["bash", "-c", PRELUDE + cmd], env)
        while True:
            r, _, _ = select.select([fd], [], [], 0.2)
            if r:
                try:
                    data = os.read(fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                if not quiet:
                    events.append((time.monotonic() - t0, "o", data.decode("utf-8", "replace")))
            else:
                done, _ = os.waitpid(pid, os.WNOHANG)
                if done:
                    break
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        os.close(fd)
    dur = time.monotonic() - t0
    with path.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"version": 2, "width": COLS, "height": ROWS, "timestamp": int(time.time()),
                             "title": title, "env": {"SHELL": "/bin/bash", "TERM": "xterm"}}) + "\n")
        for t, kind, data in events:
            fh.write(json.dumps([round(t, 3), kind, data]) + "\n")
    return dur


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=REPO / "docs/submission/media/casts")
    ap.add_argument("--snaps", default="/tmp/ddoc-rec/snaps", help="where pulled snapshots go (cleared)")
    ap.add_argument("--only", help="record one scene (name prefix)")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    subprocess.run(["rm", "-rf", a.snaps])
    # preparation (not recorded): fresh build deployed to the target
    for s in scene_cmds(a.snaps):
        if a.only and not s["name"].startswith(a.only):
            continue
        if s["name"] == "02-pipeline-ok":
            # fresh binaries on the target, and no snapshots left over from earlier runs
            subprocess.run(["bash", "-c", PRELUDE + f"cd {REPO} && TARGET_IP=127.0.0.1 TARGET_PORT=2222 "
                            "qemu/deploy.sh -t 127.0.0.1 >/dev/null && qnx 'rm -rf /tmp/ddoc'"], check=True)
        if s["name"] == "04-analyze":
            best = subprocess.run(["bash", "-c", PRELUDE + "python3 - <<'PY'\n" + PICK + "\nPY"],
                                  capture_output=True, text=True).stdout.strip().splitlines()[-1]
            s["cmds"] = [c.replace("{best}", best) for c in s["cmds"]]
        d = run_cast(a.out / f"{s['name']}.cast", s["title"], s["cmds"])
        print(f"{s['name']}: {d:.1f} s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
