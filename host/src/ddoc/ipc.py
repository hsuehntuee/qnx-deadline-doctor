# SPDX-License-Identifier: MIT
"""Reconstruction of QNX native message-passing transactions.

A transaction is one ``MsgSend()`` round trip::

    client  KER_CALL:MSG_SENDV(coid)  ->  COMM:SND_MESSAGE rcvid pid(=server pid)
    server  COMM:REC_MESSAGE rcvid    (server thread leaves RECEIVE / picks the message up)
    server  KER_CALL:MSG_REPLYV rcvid (or COMM:REPLY_MESSAGE tid/pid of the client)

The client is SEND-blocked between ``t_send`` and ``t_receive`` (the server has not
picked the message up yet) and REPLY-blocked between ``t_receive`` and ``t_reply``.
``rcvid`` values are reused by the kernel, so matching always uses the *open*
transaction for a rcvid.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .events import ThreadKey
from .model import TraceModel
from .semantics import Kind, int_arg

_SEND_TO_COMM_NS = 50_000  # a KER_CALL MSG_SENDV this close before SND_MESSAGE belongs to it


@dataclass
class IpcTransaction:
    id: int
    client: ThreadKey | None
    server: ThreadKey | None
    server_pid: int | None
    rcvid: int | None
    coid: int | None = None
    t_send: int | None = None     # None: send happened before the trace started
    t_receive: int | None = None
    t_reply: int | None = None    # None: still outstanding at the end of the trace
    notes: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return None not in (self.client, self.server, self.t_send, self.t_receive, self.t_reply)

    def to_dict(self, model: TraceModel | None = None) -> dict:
        def rel(t):
            return None if t is None or model is None else round(model.rel_us(t), 3)
        d = {
            "id": self.id,
            "client": list(self.client) if self.client else None,
            "server": list(self.server) if self.server else None,
            "server_pid": self.server_pid,
            "rcvid": self.rcvid,
            "coid": self.coid,
            "t_send_us": rel(self.t_send),
            "t_receive_us": rel(self.t_receive),
            "t_reply_us": rel(self.t_reply),
            "send_blocked_us": _us(self.t_send, self.t_receive),
            "service_us": _us(self.t_receive, self.t_reply),
            "complete": self.complete,
        }
        if model is not None:
            d["client_label"] = model.label(self.client) if self.client else None
            d["server_label"] = model.label(self.server) if self.server else None
        if self.notes:
            d["notes"] = list(self.notes)
        return d


def _us(a: int | None, b: int | None) -> float | None:
    if a is None or b is None:
        return None
    return round((b - a) / 1000.0, 3)


class IpcIndex:
    """All transactions of a trace, with lookup helpers used by the analyzer."""

    def __init__(self, txns: list[IpcTransaction], model: TraceModel) -> None:
        self.txns = txns
        self.model = model
        self.by_client: dict[ThreadKey, list[IpcTransaction]] = {}
        self.by_server: dict[ThreadKey, list[IpcTransaction]] = {}
        for t in txns:
            if t.client:
                self.by_client.setdefault(t.client, []).append(t)
            if t.server:
                self.by_server.setdefault(t.server, []).append(t)

    def for_client_at(self, client: ThreadKey, t: int) -> IpcTransaction | None:
        """Transaction in which ``client`` is blocked at time ``t``."""
        lo_default, hi_default = self.model.start_ns, self.model.end_ns + 1
        for x in self.by_client.get(client, ()):
            lo = x.t_send if x.t_send is not None else lo_default
            hi = x.t_reply if x.t_reply is not None else hi_default
            if lo <= t < hi:
                return x
        return None

    def serving(self, server: ThreadKey, a: int, b: int) -> list[tuple[int, int, IpcTransaction]]:
        """Sub-intervals of ``[a, b)`` during which ``server`` held a received, un-replied message."""
        out = []
        for x in self.by_server.get(server, ()):
            lo = x.t_receive if x.t_receive is not None else self.model.start_ns
            hi = x.t_reply if x.t_reply is not None else self.model.end_ns
            s, e = max(lo, a), min(hi, b)
            if e > s:
                out.append((s, e, x))
        out.sort(key=lambda z: z[0])
        return out

    def median_service_ns(self, server: ThreadKey) -> int | None:
        """Median receive-to-reply time of ``server``'s complete transactions."""
        cache = self.__dict__.setdefault("_svc_cache", {})
        if server not in cache:
            v = sorted(x.t_reply - x.t_receive for x in self.txns
                       if x.server == server and x.t_reply is not None and x.t_receive is not None)
            cache[server] = v[len(v) // 2] if v else None
        return cache[server]

    def in_window(self, a: int, b: int) -> list[IpcTransaction]:
        out = []
        for x in self.txns:
            lo = x.t_send if x.t_send is not None else (x.t_receive or self.model.start_ns)
            hi = x.t_reply if x.t_reply is not None else self.model.end_ns
            if lo < b and hi > a:
                out.append(x)
        return out


def reconstruct(model: TraceModel) -> IpcIndex:
    """Build :class:`IpcTransaction` objects from COMM and KER_CALL events."""
    txns: list[IpcTransaction] = []
    # rcvids are only unique per server process: key open transactions by (server pid, rcvid).
    # (Keyed by rcvid alone, a procnto receive with the same rcvid stole ctrl_loop's
    # transaction to sensor_srv in a real QNX 8.0 trace.)
    open_by_rcvid: dict[tuple, IpcTransaction] = {}
    last_sendv: dict[ThreadKey, tuple[int, int | None]] = {}

    def new(**kw) -> IpcTransaction:
        x = IpcTransaction(id=len(txns) + 1, **kw)
        txns.append(x)
        return x

    def open_for_client(client: ThreadKey) -> IpcTransaction | None:
        for x in open_by_rcvid.values():
            if x.client == client:
                return x
        return None

    for ev in model.events:
        k = ev.kind
        if k is Kind.KCALL_SEND and ev.thread is not None:
            last_sendv[ev.thread] = (ev.t_ns, int_arg(ev.args, "coid"))
        elif k is Kind.IPC_SEND:
            rcvid = int_arg(ev.args, "rcvid")
            client = ev.thread
            server_pid = int_arg(ev.args, "pid")
            prev = open_by_rcvid.pop((server_pid, rcvid), None) if rcvid is not None else None
            if prev is not None:
                prev.notes.append("superseded by a new send with the same rcvid before a reply was seen")
            coid = None
            if client is not None and client in last_sendv:
                ts, coid = last_sendv.pop(client)
                if ev.t_ns - ts > _SEND_TO_COMM_NS:
                    coid = None
            x = new(client=client, server=None, server_pid=server_pid,
                    rcvid=rcvid, coid=coid, t_send=ev.t_ns)
            if rcvid is not None:
                open_by_rcvid[(server_pid, rcvid)] = x
        elif k is Kind.IPC_RECEIVE:
            rcvid = int_arg(ev.args, "rcvid")
            x = open_by_rcvid.get((ev.pid, rcvid)) if rcvid is not None else None
            if x is None or x.t_receive is not None:
                x = new(client=None, server=None, server_pid=ev.pid, rcvid=rcvid)
                x.notes.append("send not in trace (happened before the trace window)")
                if rcvid is not None:
                    open_by_rcvid[(ev.pid, rcvid)] = x
            x.t_receive = ev.t_ns
            x.server = ev.thread
            if ev.pid is not None:
                x.server_pid = ev.pid
        elif k is Kind.KCALL_REPLY:
            rcvid = int_arg(ev.args, "rcvid")
            x = open_by_rcvid.pop((ev.pid, rcvid), None) if rcvid is not None else None
            if x is None:
                continue
            x.t_reply = ev.t_ns
            if x.server is None:
                x.server = ev.thread
            if x.t_receive is None:
                x.t_receive = x.t_send
                x.notes.append("receive not traced; assumed immediate")
        elif k is Kind.IPC_REPLY:
            pid, tid = int_arg(ev.args, "pid"), int_arg(ev.args, "tid")
            if pid is None or tid is None:
                continue
            client = (pid, tid)
            x = open_for_client(client)
            if x is None:
                # maybe the KER_CALL reply already closed it: nothing to do
                continue
            open_by_rcvid.pop((x.server_pid, x.rcvid), None)
            if x.t_reply is None:
                x.t_reply = ev.t_ns
            if x.server is None:
                x.server = ev.thread

    # server thread unknown (no REC_MESSAGE / reply seen): infer it when unambiguous
    for x in txns:
        if x.server is None and x.server_pid is not None:
            cands = model.threads_of_pid(x.server_pid)
            if len(cands) == 1:
                x.server = cands[0]
                x.notes.append("server thread inferred (single thread in server process)")

    if not txns and any(e.kind is Kind.KCALL_SEND for e in model.events):
        model.warnings.append(
            "MsgSend kernel calls seen but no COMM events: enable the COMM class to "
            "reconstruct message-passing chains")
    return IpcIndex(txns, model)
