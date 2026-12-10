# SPDX-License-Identifier: MIT
"""The ONE table that maps traceprinter class/event names to analyzer semantics.

Everything the analyzer knows about the *spelling* of QNX kernel trace events lives
in this module.  The parser (:mod:`ddoc.traceprinter`) is purely syntactic; it asks
:func:`classify` what a ``(class, event)`` pair means.  When the tool is calibrated
against real QNX 8.0 ``traceprinter`` output, this is the file to edit;
``ddoc calibrate`` shows what to change.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Kind(str, Enum):
    """Semantic category of a trace event."""

    THREAD_STATE = "thread_state"      # thread entered a scheduler state (subject = args pid/tid)
    THREAD_CREATE = "thread_create"
    THREAD_DESTROY = "thread_destroy"
    THREAD_NAME = "thread_name"        # args: pid, tid, name
    PROCESS_NAME = "process_name"      # args: pid, name
    PROCESS_DESTROY = "process_destroy"
    IPC_SEND = "ipc_send"              # COMM send: args rcvid, pid (= receiver pid); emitted by client
    IPC_RECEIVE = "ipc_receive"        # COMM receive: args rcvid; emitted by server
    IPC_REPLY = "ipc_reply"            # COMM reply: args tid, pid (= client being replied to)
    KCALL_SEND = "kcall_send"          # KER_CALL MsgSendv family (client context): args coid
    KCALL_RECEIVE = "kcall_receive"    # KER_CALL MsgReceivev (server context): args chid
    KCALL_REPLY = "kcall_reply"        # KER_CALL MsgReplyv / MsgError (server context): args rcvid
    INT_ENTER = "int_enter"
    INT_EXIT = "int_exit"
    INT_DELIVER = "int_deliver"        # QNX 8.0: interrupt delivered to an interrupt thread (THINTR)
    USER = "user"                      # user event (TraceEvent _NTO_TRACE_INSERT*USEREVENT)
    CONTROL = "control"
    OTHER = "other"


@dataclass(frozen=True)
class Semantic:
    kind: Kind
    #: thread state for ``Kind.THREAD_STATE`` (e.g. ``"RUNNING"``)
    state: str | None = None
    #: True if the args' pid/tid identify the event's subject thread; otherwise the
    #: subject is the thread running on that CPU when the event was logged.
    subject_from_args: bool = False


# ---------------------------------------------------------------------------
# Thread states.  THREAD class events are named "TH" + state.
# ---------------------------------------------------------------------------
THREAD_STATES: tuple[str, ...] = (
    "DEAD", "RUNNING", "READY", "STOPPED", "SEND", "RECEIVE", "REPLY", "STACK",
    "WAITTHREAD", "WAITPAGE", "SIGSUSPEND", "SIGWAITINFO", "NANOSLEEP", "MUTEX",
    "CONDVAR", "JOIN", "INTR", "SEM", "WAITCTX", "NET_SEND", "NET_REPLY",
    # QNX 8.0 <sys/states.h> (calibrated 2026-11-24 against a real 8.0.0 trace)
    "MQ_SEND", "MQ_RECEIVE", "RWLOCK_READ", "RWLOCK_WRITE", "BARRIER", "PIPE",
    "MUON_MUTEX",        # "blocked on an internal kernel mutex" (8.0 docs); 351 events per snapshot
    "TRACEBUFFER", "INTR_ATTACH_EV", "TIMER_DELEGATE", "SEND_NOTIFY",
)

#: States in which a thread waits on a synchronisation object owned by someone else.
SYNC_STATES = frozenset({"MUTEX", "CONDVAR", "SEM", "JOIN", "MUON_MUTEX", "RWLOCK_READ",
                         "RWLOCK_WRITE", "BARRIER"})
#: State of a QNX 8.0 interrupt thread waiting for its interrupt (procnto clock_cpu_N, ISTs).
INTR_STATE = "INTR"
#: Runnable states (thread wants the CPU).
RUNNABLE_STATES = frozenset({"RUNNING", "READY"})

THREAD_CLASSES = ("THREAD",)  # VTHREAD (virtual threads) is intentionally not mapped

# ---------------------------------------------------------------------------
# The mapping table: (CLASS, EVENT) -> Semantic.   EVENT "*" = any event of the class.
# Class / event comparisons are case-insensitive; names are stored upper-case.
# ---------------------------------------------------------------------------
_TABLE: dict[tuple[str, str], Semantic] = {}

for _cls in THREAD_CLASSES:
    for _st in THREAD_STATES:
        _TABLE[(_cls, "TH" + _st)] = Semantic(Kind.THREAD_STATE, _st, subject_from_args=True)
    _TABLE[(_cls, "THCREATE")] = Semantic(Kind.THREAD_CREATE, subject_from_args=True)
    _TABLE[(_cls, "THDESTROY")] = Semantic(Kind.THREAD_DESTROY, subject_from_args=True)
    _TABLE[(_cls, "THNAME")] = Semantic(Kind.THREAD_NAME, subject_from_args=True)

_TABLE.update({
    ("PROCESS", "PROCCREATE_NAME"): Semantic(Kind.PROCESS_NAME),
    ("PROCESS", "PROCTHREAD_NAME"): Semantic(Kind.THREAD_NAME, subject_from_args=True),
    ("PROCESS", "PROCDESTROY"): Semantic(Kind.PROCESS_DESTROY),
    # Native message passing (COMM class)
    ("COMM", "SND_MESSAGE"): Semantic(Kind.IPC_SEND),
    ("COMM", "SND_MESSAGEV"): Semantic(Kind.IPC_SEND),
    ("COMM", "REC_MESSAGE"): Semantic(Kind.IPC_RECEIVE),
    ("COMM", "REC_MESSAGEV"): Semantic(Kind.IPC_RECEIVE),
    ("COMM", "REPLY_MESSAGE"): Semantic(Kind.IPC_REPLY),
    ("COMM", "REPLY_MESSAGEV"): Semantic(Kind.IPC_REPLY),
    # MsgError(): error reply, same args as REPLY_MESSAGE (tid/pid of the client) - seen in 8.0
    ("COMM", "MSG_ERROR"): Semantic(Kind.IPC_REPLY),
    # Kernel calls (entry).  Exit events (KER_EXIT) are kept generic.
    ("KER_CALL", "MSG_SENDV"): Semantic(Kind.KCALL_SEND),
    ("KER_CALL", "MSG_SENDVNC"): Semantic(Kind.KCALL_SEND),
    ("KER_CALL", "MSG_SEND"): Semantic(Kind.KCALL_SEND),
    ("KER_CALL", "MSG_RECEIVEV"): Semantic(Kind.KCALL_RECEIVE),
    ("KER_CALL", "MSG_RECEIVE"): Semantic(Kind.KCALL_RECEIVE),
    ("KER_CALL", "MSG_REPLYV"): Semantic(Kind.KCALL_REPLY),
    ("KER_CALL", "MSG_REPLY"): Semantic(Kind.KCALL_REPLY),
    ("KER_CALL", "MSG_ERROR"): Semantic(Kind.KCALL_REPLY),
    # Interrupts.  The "event" column for these classes is the vector number.
    ("INT_ENTR", "*"): Semantic(Kind.INT_ENTER),
    ("INT_EXIT", "*"): Semantic(Kind.INT_EXIT),
    # QNX 8.0 logs no INT_ENTR/INT_EXIT pairs: interrupts are delivered to interrupt threads
    ("INTERRUPT", "INT_DELIVER"): Semantic(Kind.INT_DELIVER),
    ("CONTROL", "*"): Semantic(Kind.CONTROL),
})

#: Class-name prefixes that denote user events (``USREVENT`` in traceprinter output).
USER_CLASS_PREFIXES: tuple[str, ...] = ("USR", "USER")

_OTHER = Semantic(Kind.OTHER)
_USER = Semantic(Kind.USER)


def classify(cls: str, event: str) -> Semantic:
    """Return the semantic meaning of a traceprinter ``CLASS:EVENT`` pair."""
    c = cls.strip().upper()
    e = event.strip().upper()
    sem = _TABLE.get((c, e))
    if sem is not None:
        return sem
    sem = _TABLE.get((c, "*"))
    if sem is not None:
        return sem
    if c.startswith(USER_CLASS_PREFIXES):
        return _USER
    return _OTHER


# ---------------------------------------------------------------------------
# Argument key aliases (canonical key -> spellings seen in traceprinter output)
# ---------------------------------------------------------------------------
ARG_ALIASES: dict[str, tuple[str, ...]] = {
    "pid": ("pid",),
    "tid": ("tid",),
    "priority": ("priority", "prio", "pri"),
    "policy": ("policy",),
    "rcvid": ("rcvid",),
    "coid": ("coid",),
    "chid": ("chid",),
    "name": ("name",),
    "d0": ("d0",),
    "d1": ("d1",),
}


def arg(args: dict, key: str, default=None):
    """Look up a canonical argument key, honouring :data:`ARG_ALIASES`."""
    for k in ARG_ALIASES.get(key, (key,)):
        if k in args:
            return args[k]
    return default


def int_arg(args: dict, key: str) -> int | None:
    v = arg(args, key)
    return v if isinstance(v, int) else None


# ---------------------------------------------------------------------------
# Deadline Doctor user-event contract
# ---------------------------------------------------------------------------
EV_CYCLE_BEGIN = 900
EV_CYCLE_END = 901
EV_MISS = 902
EV_SNAPSHOT = 903
EV_RELEASE = 904
EV_REGISTER = 910

USER_EVENT_NAMES: dict[int, str] = {
    EV_CYCLE_BEGIN: "CYCLE_BEGIN",
    EV_CYCLE_END: "CYCLE_END",
    EV_MISS: "MISS",
    EV_SNAPSHOT: "SNAPSHOT",
    EV_RELEASE: "RELEASE",
    EV_REGISTER: "REGISTER",
}

#: Thread state -> short glyph used by the ASCII timeline.
STATE_GLYPH: dict[str, str] = {
    "RUNNING": "#",
    "READY": "-",
    "SEND": "S",
    "REPLY": "R",
    "RECEIVE": ".",
    "MUTEX": "M",
    "CONDVAR": "C",
    "SEM": "M",
    "MUON_MUTEX": "M",
    "JOIN": "J",
    "NANOSLEEP": "z",
    "INTR": "i",
}


def state_glyph(state: str | None) -> str:
    if state is None:
        return " "
    return STATE_GLYPH.get(state, ".")
