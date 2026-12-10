# SPDX-License-Identifier: MIT
"""MCP server (stdio) so an AI assistant can investigate deadline misses with you.

Tools: ``list_snapshots``, ``analyze_snapshot``, ``thread_timeline``,
``ipc_transactions``, ``explain_finding``.

The tool logic lives in :class:`DdocTools` (plain Python, no MCP dependency, unit
tested); :func:`build_server` wraps it with the optional ``mcp`` SDK (1.x ``FastMCP``
or 2.x ``MCPServer``)
(``pip install "ddoc[mcp]"``).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .analyzer import Analysis, analyze_path, job_analysis_to_dict
from .knowledge import EXPLANATIONS
from .output.text import render_text
from .traceprinter import TraceprinterError
from .snapshot import list_snapshots


class MissingDependency(RuntimeError):
    pass


class DdocTools:
    """Implementation of the MCP tools, with a small analysis cache."""

    def __init__(self, snap_dir: str | Path = "snaps", traceprinter: str | None = None) -> None:
        self.snap_dir = Path(snap_dir)
        self.traceprinter = traceprinter
        self._cache: dict[tuple[str, float, str | None], Analysis] = {}

    # -------------------------------------------------------------- helpers
    def resolve(self, path: str) -> Path:
        p = Path(path)
        if p.exists():
            return p
        for cand in (self.snap_dir / path, self.snap_dir / f"{path}.txt", self.snap_dir / f"{path}.kev"):
            if cand.exists():
                return cand
        raise FileNotFoundError(f"snapshot {path!r} not found (looked in {self.snap_dir})")

    def analysis(self, path: str, sidecar: str | None = None) -> Analysis:
        p = self.resolve(path)
        key = (str(p.resolve()), p.stat().st_mtime, sidecar)
        an = self._cache.get(key)
        if an is None:
            an = analyze_path(p, sidecar=sidecar, traceprinter=self.traceprinter)
            self._cache[key] = an
        return an

    # -------------------------------------------------------------- tools
    def list_snapshots(self, directory: str | None = None) -> list[dict[str, Any]]:
        d = Path(directory) if directory else self.snap_dir
        return [s.info() for s in list_snapshots(d)]

    def analyze_snapshot(self, path: str, sidecar: str | None = None,
                         include_blame_tree: bool = True) -> dict[str, Any]:
        an = self.analysis(path, sidecar)
        d = an.to_dict()
        if not include_blame_tree:
            for mi in d["misses"]:
                mi.pop("blame", None)
        d["report_text"] = render_text(an)
        return d

    def thread_timeline(self, path: str, thread: str, start_ms: float | None = None,
                        end_ms: float | None = None, limit: int = 300) -> dict[str, Any]:
        an = self.analysis(path)
        m = an.model
        keys = m.find_threads(thread)
        if not keys:
            names = sorted({t.label for t in m.threads.values()})
            raise ValueError(f"no thread matches {thread!r}; known threads: {', '.join(names[:40])}")
        a = m.start_ns + int(start_ms * 1e6) if start_ms is not None else m.start_ns
        b = m.start_ns + int(end_ms * 1e6) if end_ms is not None else m.end_ns
        out = []
        for k in keys[:4]:
            ivs = []
            for iv in m.timeline(k).overlapping(a, b):
                ivs.append({"start_ms": round(m.rel_us(iv.start) / 1000, 4),
                            "dur_us": round(iv.dur / 1000, 3), "state": iv.state,
                            "priority": iv.priority, "cpu": iv.cpu})
            truncated = len(ivs) > limit
            out.append({"thread": m.label(k), "intervals": ivs[:limit], "truncated": truncated})
        return {"window_ms": [round(m.rel_us(a) / 1000, 4), round(m.rel_us(b) / 1000, 4)], "threads": out}

    def ipc_transactions(self, path: str, thread: str | None = None, limit: int = 200,
                         start_ms: float | None = None, end_ms: float | None = None) -> list[dict[str, Any]]:
        an = self.analysis(path)
        m = an.model
        txns = an.ipc.txns
        if thread:
            keys = set(m.find_threads(thread))
            txns = [x for x in txns if x.client in keys or x.server in keys]
        if start_ms is not None or end_ms is not None:
            a = m.start_ns + int(start_ms * 1e6) if start_ms is not None else m.start_ns
            b = m.start_ns + int(end_ms * 1e6) if end_ms is not None else m.end_ns
            def overlaps(x) -> bool:
                ts = [t for t in (x.t_send, x.t_receive, x.t_reply) if t is not None]
                return bool(ts) and min(ts) < b and max(ts) >= a
            txns = [x for x in txns if overlaps(x)]
        return [x.to_dict(m) for x in txns[:limit]]

    def explain_finding(self, kind: str, path: str | None = None, miss_index: int | None = None) -> dict[str, Any]:
        k = kind.strip().upper()
        if k not in EXPLANATIONS:
            raise ValueError(f"unknown finding kind {kind!r}; known: {', '.join(EXPLANATIONS)}")
        res: dict[str, Any] = {"kind": k, **EXPLANATIONS[k]}
        if path:
            an = self.analysis(path)
            misses = an.misses
            if misses:
                ja = misses[miss_index] if miss_index is not None else (an.primary or misses[0])
                d = job_analysis_to_dict(ja, an.model)
                res["in_this_snapshot"] = [f for f in d["findings"] if f["kind"] == k]
        return res


def _server_class():
    """The high-level server class of the installed ``mcp`` SDK.

    mcp 2.x renamed ``mcp.server.fastmcp.FastMCP`` to ``mcp.server.mcpserver.MCPServer``;
    the decorator API used here (``@server.tool()``, ``run()`` on stdio) is the same in both.
    """
    try:
        from mcp.server.mcpserver import MCPServer  # mcp >= 2
        from mcp.server.mcpserver.exceptions import ToolError
        return MCPServer, ToolError
    except ImportError:
        pass
    try:
        from mcp.server.fastmcp import FastMCP  # mcp 1.x
        from mcp.server.fastmcp.exceptions import ToolError
        return FastMCP, ToolError
    except ImportError as exc:  # pragma: no cover - depends on optional package
        raise MissingDependency(
            "the MCP server needs the optional 'mcp' package: pip install \"ddoc[mcp]\" "
            "(or: pip install \"mcp>=1.2\")") from exc


def build_server(snap_dir: str | Path | None = None, traceprinter: str | None = None):
    """Create the MCP server object (tools registered, not yet running)."""
    server_cls, tool_error = _server_class()

    def guard(fn, *a):
        """Turn expected failures into the SDK's ToolError so the model sees the message."""
        try:
            return fn(*a)
        except (ValueError, OSError, TraceprinterError) as exc:
            raise tool_error(str(exc)) from exc

    tools = DdocTools(snap_dir or os.environ.get("DDOC_SNAP_DIR", "snaps"), traceprinter)
    server = server_cls(
        "ddoc",
        instructions=(
            "Deadline Doctor analyzes QNX 8.0 kernel-trace snapshots taken when a real-time task "
            "missed its deadline. Start with list_snapshots, then analyze_snapshot; drill down with "
            "thread_timeline and ipc_transactions; use explain_finding for background and fixes."),
    )

    @server.tool()
    def list_snapshots(directory: str | None = None) -> list[dict]:
        """List deadline-miss snapshots (snap-N.kev/.txt with their JSON sidecars), newest first."""
        return guard(tools.list_snapshots, directory)

    @server.tool()
    def analyze_snapshot(path: str, sidecar: str | None = None, include_blame_tree: bool = True) -> dict:
        """Root-cause analysis of a snapshot: verdict, deadline stats, per-miss findings and blame tree."""
        return guard(tools.analyze_snapshot, path, sidecar, include_blame_tree)

    @server.tool()
    def thread_timeline(path: str, thread: str, start_ms: float | None = None,
                        end_ms: float | None = None, limit: int = 300) -> dict:
        """Scheduler state intervals for a thread ('pid:tid', pid, or name), times in ms from trace start."""
        return guard(tools.thread_timeline, path, thread, start_ms, end_ms, limit)

    @server.tool()
    def ipc_transactions(path: str, thread: str | None = None, limit: int = 200,
                         start_ms: float | None = None, end_ms: float | None = None) -> list[dict]:
        """Reconstructed MsgSend/MsgReceive/MsgReply transactions, optionally for one thread and
        a time window (ms from trace start, e.g. a miss's t_begin_us/1000 .. t_end_us/1000)."""
        return guard(tools.ipc_transactions, path, thread, limit, start_ms, end_ms)

    @server.tool()
    def explain_finding(kind: str, path: str | None = None, miss_index: int | None = None) -> dict:
        """Explain a finding kind (e.g. PRIORITY_INVERSION) and how to fix it on QNX."""
        return guard(tools.explain_finding, kind, path, miss_index)

    return server


def run_stdio(snap_dir: str | Path | None = None, traceprinter: str | None = None) -> None:
    build_server(snap_dir, traceprinter).run()  # defaults to the stdio transport
