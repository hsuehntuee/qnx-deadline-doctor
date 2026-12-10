# SPDX-License-Identifier: MIT
"""Drive a real MCP session against `ddoc mcp` and write a Markdown transcript.

    python host/tools/mcp_session.py --snap-dir DIR --out transcript.md [--snapshot snap-1]

It starts the server exactly as an MCP client (Claude Desktop, Claude Code, ...) would:
`python -m ddoc mcp --snap-dir DIR` over stdio, performs the MCP handshake, lists the tools
and then calls them in the order an assistant investigating a deadline miss would:

  list_snapshots -> analyze_snapshot -> explain_finding -> ipc_transactions -> thread_timeline

Every request and (abridged) response is written to the transcript, so it doubles as
evidence that the MCP server works on real QNX 8.0 snapshots.  Needs `pip install "ddoc[mcp]"`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path


def _short(obj, limit: int = 1800) -> str:
    text = json.dumps(obj, indent=2)
    return text if len(text) <= limit else text[:limit] + "\n  ... (truncated)"


async def run(snap_dir: Path, snapshot: str | None, out: Path) -> int:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable,
                                   args=["-m", "ddoc", "mcp", "--snap-dir", str(snap_dir)])
    lines: list[str] = []
    w = lines.append

    async def call(s, name: str, args: dict, keep=None):
        t0 = time.perf_counter()
        res = await s.call_tool(name, args)
        ms = (time.perf_counter() - t0) * 1000
        structured = getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)
        if structured is not None:      # tools with a return annotation (mcp >= 1.10)
            data = structured.get("result", structured) if isinstance(structured, dict) else structured
        else:                           # one text block per value (a list gives several blocks)
            vals = []
            for c in res.content or []:
                try:
                    vals.append(json.loads(c.text))
                except ValueError:
                    vals.append(c.text)
            data = vals[0] if len(vals) == 1 else vals
        shown = keep(data) if keep else data
        w(f"**→ `{name}`** `{json.dumps(args)}`  ({ms:.0f} ms)\n")
        w("```json\n" + _short(shown) + "\n```\n")
        return data

    async with stdio_client(params) as (r, wr):
        async with ClientSession(r, wr) as s:
            init = await s.initialize()
            w("# MCP session: investigating a deadline miss on QNX 8.0\n")
            info = getattr(init, "server_info", None) or getattr(init, "serverInfo")  # mcp 2.x / 1.x
            proto = getattr(init, "protocol_version", None) or getattr(init, "protocolVersion", "?")
            w(f"Server: `{info.name}` (MCP protocol {proto}), started as "
              f"`python -m ddoc mcp --snap-dir {snap_dir.name}` over stdio.\n")
            tools = (await s.list_tools()).tools
            w("## Tools the server offers\n")
            for t in tools:
                w(f"- `{t.name}`: {t.description}")
            w("")

            w("## 1. Which snapshots are there?\n")
            snaps = await call(s, "list_snapshots", {})
            if isinstance(snaps, dict):
                snaps = [snaps]
            path = snapshot or Path(snaps[0]["trace"]).name

            w("## 2. What happened?\n")
            an = await call(s, "analyze_snapshot", {"path": path, "include_blame_tree": False},
                            keep=lambda d: {"verdict": d["verdict"], "trace": d["trace"],
                                            "deadlines": d["deadlines"],
                                            "trigger_miss": {k: d["misses"][d["primary_miss"]][k] for k in
                                                             ("name", "thread", "priority", "elapsed_us",
                                                              "budget_us", "findings")}})
            prim = an["misses"][an["primary_miss"]]
            top = prim["findings"][0]

            w("## 3. What does that finding mean on QNX, and how is it fixed?\n")
            await call(s, "explain_finding", {"kind": top["kind"], "path": path},
                       keep=lambda d: {k: d[k] for k in ("kind", "title", "what", "how_detected",
                                                         "qnx_notes", "fix")})

            w("## 4. Show me the message-passing round trips of the late task\n")
            client = prim["thread"]
            a, b = prim["t_begin_us"] / 1000, prim["t_end_us"] / 1000
            await call(s, "ipc_transactions", {"path": path, "thread": client.split("[")[0],
                                               "start_ms": round(a, 3), "end_ms": round(b, 3), "limit": 4})

            w("## 5. What were the threads it depended on doing during the late job?\n")
            # follow the blame tree: the server / mutex holder it waited on, then the preemptor
            full = await s.call_tool("analyze_snapshot", {"path": path})
            sc = getattr(full, "structured_content", None) or getattr(full, "structuredContent", None)
            tree = json.loads(full.content[0].text) if sc is None else sc.get("result", sc)
            deps, todo = [], [tree["misses"][tree["primary_miss"]]["blame"]]
            while todo:
                n = todo.pop(0)
                if n["kind"] in ("blocked_on_mutex", "blocked_on_server") and n.get("thread") \
                        and any(c["kind"] == "preempted_by" for c in n.get("children", [])):
                    deps.append(n["thread"].split("[")[0])
                todo.extend(n.get("children", []))
            culprit = top["culprits"][0]["thread"].split("[")[0] if top["culprits"] else None
            for who in dict.fromkeys(deps[:1] + ([culprit] if culprit else [])):
                await call(s, "thread_timeline",
                           {"path": path, "thread": who, "start_ms": round(a, 3), "end_ms": round(b, 3),
                            "limit": 12})
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--snap-dir", required=True, type=Path)
    ap.add_argument("--snapshot", help="snapshot to investigate (default: newest)")
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args()
    return asyncio.run(run(a.snap_dir, a.snapshot, a.out))


if __name__ == "__main__":
    sys.exit(main())
