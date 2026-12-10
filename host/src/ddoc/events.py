# SPDX-License-Identifier: MIT
"""Normalized trace event and parsed-trace containers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .semantics import Kind, Semantic

ThreadKey = tuple[int, int]
"""A thread is identified by ``(pid, tid)``."""


@dataclass(slots=True)
class Event:
    """One kernel trace event, normalised.

    ``pid``/``tid`` identify the *subject* thread: for THREAD-class events the
    thread named in the arguments, for everything else the thread that was running
    on ``cpu`` when the event was logged (filled in by :class:`ddoc.model.TraceModel`).
    Raw arguments (including a COMM event's *target* ``pid``) stay in ``args``.
    """

    t_ns: int
    cpu: int
    cls: str
    name: str
    pid: int | None = None
    tid: int | None = None
    args: dict[str, Any] = field(default_factory=dict)
    cycles: int = 0
    sem: Semantic = field(default_factory=lambda: Semantic(Kind.OTHER))
    line: int = 0
    seq: int = 0

    @property
    def kind(self) -> Kind:
        return self.sem.kind

    @property
    def thread(self) -> ThreadKey | None:
        if self.pid is None or self.tid is None:
            return None
        return (self.pid, self.tid)

    # user-event helpers -------------------------------------------------
    @property
    def code(self) -> int | None:
        v = self.args.get("code")
        return v if isinstance(v, int) else None


@dataclass
class ParsedTrace:
    """Result of parsing traceprinter text."""

    header: dict[str, str]
    cycles_per_sec: int
    cpu_count: int
    events: list[Event]
    #: 32 for the default ``t:0x%08c`` form (unwrapped by the parser), 64 for ``c:0x%016c``
    timestamp_bits: int
    lines_total: int = 0
    lines_unparsed: int = 0
    unparsed_samples: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    source: str = "<text>"
    #: False when CYCLES_PER_SEC was missing from the header and 1 GHz was assumed
    cycles_per_sec_from_header: bool = True

    def rescale(self, cycles_per_sec: int, origin: str) -> None:
        """Re-derive event times with a cycle rate from another source (e.g. the sidecar)."""
        if cycles_per_sec <= 0:
            return
        self.cycles_per_sec = cycles_per_sec
        for e in self.events:
            e.t_ns = e.cycles * 1_000_000_000 // cycles_per_sec
        self.warnings = [w for w in self.warnings if "CYCLES_PER_SEC" not in w]
        self.warnings.append(f"cycles per second taken from the {origin} ({cycles_per_sec})")
        self.cycles_per_sec_from_header = True

    @property
    def synthetic(self) -> str | None:
        """Description if the trace was produced by ``ddoc synth`` (never hidden)."""
        return self.header.get("TRACE_SYNTHETIC")
