# SPDX-License-Identifier: MIT
"""Talk to a QNX target over the system ``ssh`` / ``scp`` (no Python SSH dependency).

* :func:`status` - ``cat /dev/ddoc`` (JSON from ddocd) rendered as a table;
* :func:`pull`   - copy new ``snap-N.kev`` + ``snap-N.json`` from the target, optionally
  converting to text on the target with its own ``traceprinter``;
* :func:`watch`  - poll :func:`pull` and hand each new snapshot to a callback.

Authentication is whatever your ssh client is configured for (keys, agent); ``BatchMode``
is on so nothing ever blocks on a password prompt.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .traceprinter import TRACEPRINTER_FORMAT

DEFAULT_REMOTE_DIR = "/tmp/ddoc"
_SNAP_JSON_RE = re.compile(r"^snap-(\d+)\.json$")


class RemoteError(RuntimeError):
    pass


@dataclass
class Target:
    host: str                    # "root@10.0.2.15" or "qnx-vm" (ssh config alias)
    port: int | None = None
    options: list[str] = field(default_factory=list)  # extra "-o Key=Value" options
    timeout: float = 60.0

    @classmethod
    def parse(cls, spec: str, options: list[str] | None = None) -> "Target":
        """Parse ``user@host[:port]`` (IPv6 hosts in brackets: ``root@[fe80::1]:22``)."""
        spec = spec.strip()
        if not spec:
            raise RemoteError("empty --target")
        port = None
        m = re.match(r"^(?P<h>.*\[[^\]]+\]|[^:]+)(?::(?P<p>\d+))?$", spec)
        if not m:
            raise RemoteError(f"cannot parse target {spec!r}; expected user@host[:port]")
        host = m.group("h").replace("[", "").replace("]", "")
        if m.group("p"):
            port = int(m.group("p"))
        return cls(host=host, port=port, options=list(options or []))

    def _opts(self) -> list[str]:
        out = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
        for o in self.options:
            out += ["-o", o]
        return out

    def ssh_cmd(self, remote_command: str) -> list[str]:
        cmd = [_require("ssh")] + self._opts()
        if self.port:
            cmd += ["-p", str(self.port)]
        return cmd + [self.host, remote_command]

    def scp_cmd(self, remote_path: str, local: Path) -> list[str]:
        cmd = [_require("scp")] + self._opts()
        if self.port:
            cmd += ["-P", str(self.port)]
        return cmd + [f"{self.host}:{remote_path}", str(local)]


def _require(tool: str) -> str:
    exe = shutil.which(tool)
    if not exe:
        raise RemoteError(f"`{tool}` not found on PATH (install OpenSSH client)")
    return exe


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                             encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired as exc:
        raise RemoteError(f"timed out after {timeout:.0f}s: {' '.join(cmd[:1] + cmd[-2:])}") from exc
    except OSError as exc:
        raise RemoteError(str(exc)) from exc
    if res.returncode != 0:
        msg = (res.stderr or res.stdout or "").strip().splitlines()
        raise RemoteError(f"{Path(cmd[0]).stem} failed (exit {res.returncode}): "
                          f"{msg[-1] if msg else 'no output'}")
    return res


def ssh(target: Target, command: str, timeout: float | None = None) -> str:
    return _run(target.ssh_cmd(command), timeout or target.timeout).stdout


# --------------------------------------------------------------------------- status
def status(target: Target) -> dict:
    out = ssh(target, "cat /dev/ddoc")
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise RemoteError(f"/dev/ddoc did not return JSON (is ddocd running?): {out[:200]!r}") from exc
    if not isinstance(data, dict):
        raise RemoteError("/dev/ddoc returned unexpected JSON")
    return data


_SPARK = " .:-=+*#%@"


def histogram_sparkline(hist: list[int]) -> str:
    """Render log2(us) buckets as a compact ASCII sparkline."""
    if not hist or not any(hist):
        return ""
    last = max(i for i, v in enumerate(hist) if v)
    first = min(i for i, v in enumerate(hist) if v)
    top = max(hist)
    chars = "".join(_SPARK[min(len(_SPARK) - 1, (v * (len(_SPARK) - 1) + top - 1) // top)] for v in hist[first:last + 1])
    return f"2^{first}us [{chars}] 2^{last + 1}us"


def fmt_deadline_id(i) -> str:
    """Deadline ids are opaque uint32; large (degraded-mode) ids read better in hex."""
    return f"0x{i:08x}" if isinstance(i, int) and i >= 0x10000 else str(i)


def format_status(data: dict) -> str:
    """Pretty-print the /dev/ddoc JSON. Unknown keys are ignored; missing ones show '?'."""
    g = data.get
    ring = g("ring") or {}
    head = (f"ddocd: {'ARMED' if g('armed') else 'disarmed'}"
            + ("" if g("active") is None else f" ({'active' if g('active') else 'idle'})")
            + f"   ring: {ring.get('state', '?')} ({ring.get('kbytes', '?')} KiB"
            + (f", tracelogger pid {ring['logger_pid']}" if ring.get("logger_pid") else "") + ")")
    lines = [head]
    snap = f"snapshots: {g('snapshots', '?')}   dir: {g('snapshot_dir', '?')}"
    if g("last_snapshot") is not None:
        last = g("last_snapshot")
        snap += f"   last: {last if not isinstance(last, dict) else last.get('seq', last)}"
    lines.append(snap)
    counters = [(k, g(k)) for k in ("triggers", "dropped_triggers", "failed_snapshots", "miss_notifications")
                if g(k) is not None]
    if counters:
        lines.append("   ".join(f"{k.replace('_', ' ')}: {v}" for k, v in counters))
    timing = [(k, g(k)) for k in ("post_ms", "cooldown_ms") if g(k) is not None]
    sysinfo = [f"{g('cpus')} CPU(s)" if g("cpus") is not None else "",
               f"{g('cycles_per_sec')} cycles/s" if g("cycles_per_sec") is not None else ""]
    extra = "   ".join([f"{k}: {v}" for k, v in timing] + [x for x in sysinfo if x])
    if extra:
        lines.append(extra)
    if g("last_error"):
        lines.append(f"LAST ERROR: {g('last_error')}")
    lines.append("")
    rows = [("ID", "NAME", "PID:TID", "BUDGET", "CYCLES", "MISSES", "MAX", "LAST", "HISTOGRAM")]
    for d in g("deadlines") or []:
        if not isinstance(d, dict):
            continue
        rows.append((fmt_deadline_id(d.get("id", "?")), str(d.get("name", "?")),
                     f"{d.get('pid', '?')}:{d.get('tid', '?')}",
                     f"{d.get('budget_us', '?')} us", str(d.get("cycles", "?")), str(d.get("misses", "?")),
                     f"{d.get('max_us', '?')} us", f"{d.get('last_us', '?')} us",
                     histogram_sparkline(list(d.get("hist_log2_us") or []))))
    if len(rows) == 1:
        lines.append("(no registered deadlines)")
    else:
        widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
        lines += ["  ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip() for r in rows]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- pull / watch
def list_remote(target: Target, remote_dir: str) -> list[tuple[int, str]]:
    """Complete snapshots on the target as ``(seq, stem)``.

    ddocd writes ``snap-N.json`` last, so a snapshot counts as complete only once its
    sidecar exists.
    """
    out = ssh(target, f"ls -1 {shlex.quote(remote_dir)} 2>/dev/null || true")
    snaps = []
    for name in out.split():
        m = _SNAP_JSON_RE.match(name.strip())
        if m:
            snaps.append((int(m.group(1)), f"snap-{m.group(1)}"))
    return sorted(snaps)


def pull(target: Target, remote_dir: str = DEFAULT_REMOTE_DIR, dest: str | Path = "snaps",
         remote_traceprinter: bool = False, log: Callable[[str], None] | None = None) -> list[Path]:
    """Copy complete snapshots that are not yet in ``dest``. Returns the new local trace files.

    The sidecar is fetched first (to learn the ``.kev`` name) but only moved into place
    after the trace arrived, so an interrupted pull is retried next time.
    """
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    rdir = remote_dir.rstrip("/")
    new: list[Path] = []
    for seq, stem in list_remote(target, remote_dir):
        side_local = dest / f"{stem}.json"
        if side_local.exists() and ((dest / f"{stem}.kev").exists() or (dest / f"{stem}.txt").exists()):
            continue
        part = dest / f".{stem}.json.part"
        _run(target.scp_cmd(f"{rdir}/{stem}.json", part), target.timeout)
        kev_name = f"{stem}.kev"
        try:
            side = json.loads(part.read_text(encoding="utf-8"))
            if isinstance(side, dict) and isinstance(side.get("kev"), str) and side["kev"]:
                kev_name = side["kev"].replace("\\", "/").rsplit("/", 1)[-1]
        except (OSError, ValueError):
            if log:
                log(f"warning: {stem}.json is not valid JSON")
        rpath = f"{rdir}/{kev_name}"
        if remote_traceprinter:
            local = dest / f"{stem}.txt"
            local.write_text(_remote_traceprinter(target, rpath), encoding="utf-8")
        else:
            local = dest / f"{stem}.kev"
            _run(target.scp_cmd(rpath, local), target.timeout * 5)
        part.replace(side_local)
        if log:
            log(f"pulled {local}")
        new.append(local)
    return new


def _remote_traceprinter(target: Target, rpath: str) -> str:
    q = shlex.quote(rpath)
    try:
        return ssh(target, f"traceprinter -f {q} -p {shlex.quote(TRACEPRINTER_FORMAT)}", target.timeout * 5)
    except RemoteError:
        return ssh(target, f"traceprinter -f {q}", target.timeout * 5)


def watch(target: Target, on_new: Callable[[Path], None], remote_dir: str = DEFAULT_REMOTE_DIR,
          dest: str | Path = "snaps", interval: float = 2.0, remote_traceprinter: bool = False,
          log: Callable[[str], None] | None = None, max_polls: int | None = None) -> None:
    """Poll the target until interrupted (or ``max_polls``)."""
    polls = 0
    while max_polls is None or polls < max_polls:
        polls += 1
        try:
            for p in pull(target, remote_dir, dest, remote_traceprinter, log):
                on_new(p)
        except RemoteError as exc:
            if log:
                log(f"warning: {exc}")
        if max_polls is not None and polls >= max_polls:
            break
        time.sleep(interval)
