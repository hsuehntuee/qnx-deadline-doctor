# SPDX-License-Identifier: MIT
"""Parse QNX ``traceprinter`` text output, and run ``traceprinter`` on ``.kev`` files.

The parser is deliberately *syntactic and tolerant*:

* header block (``KEY:: value`` or ``KEY: value``) before the first event;
* event lines ``t:0x%08c CPU:%02d CLASS:EVENT args...`` (32-bit cycle counter, unwrapped
  here) or ``c:0x%016c ...`` (64-bit cycle counter);
* indented continuation lines that carry more ``key:val`` pairs for the previous event;
* generic ``key:val`` / ``key = val`` argument parsing (hex ``0x..`` and decimal become
  ints, quoted strings are unquoted, anything else stays a string);
* user events (class ``USR*``/``USER*``): the event code plus ``d0``/``d1`` or a string;
* anything unrecognised is kept as a generic event (unknown classes) or counted as an
  unparsed line - never an exception.

What an event *means* is decided by :func:`ddoc.semantics.classify`.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path

from .events import Event, ParsedTrace
from .semantics import classify

# --------------------------------------------------------------------------- regexes
_EVENT_RE = re.compile(
    r"^\s*(?P<tsk>[tc]):\s*(?:0x)?(?P<ts>[0-9a-fA-F]+)\s+"
    r"CPU:\s*(?P<cpu>\d+)\s+"
    r"(?P<cls>[A-Za-z_][A-Za-z0-9_]*)\s*:\s?(?P<rest>.*)$"
)
_HEADER_RE = re.compile(r"^\s*(?P<key>[A-Za-z_][A-Za-z0-9_ ]*?)\s*::?\s*(?P<val>.*?)\s*$")
_ARG_RE = re.compile(
    r"(?P<k>[A-Za-z_][A-Za-z0-9_.]*)\s*(?::|\s=\s|=)\s*"
    r"(?P<v>\"(?:[^\"\\]|\\.)*\"|[^\s,]+)"
)
_INT_RE = re.compile(r"^[-+]?\d+$")
_HEX_RE = re.compile(r"^[-+]?0[xX][0-9a-fA-F]+$")
_QUOTED_RE = re.compile(r"\"((?:[^\"\\]|\\.)*)\"")
_USER_CODE_RE = re.compile(r"^\s*(?:EVENT\s*[:/=#]?\s*)?(0[xX][0-9a-fA-F]+|\d+)", re.I)
_NAME_NUM_RE = re.compile(r"^(?P<name>[^/\s]+)/(?P<num>\d+)$")

_CONT_KEY_RE = re.compile(r"^[A-Za-z_][\w\->\[\]().]*:\S")  # continuation line with a long key
MAX_UNPARSED_SAMPLES = 8
_WRAP32 = 1 << 32


_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*\Z")


def convert_value(v: str):
    """Convert a raw argument string to int / str."""
    c = v[:1]
    if c == '"':
        if len(v) >= 2 and v[-1] == '"':
            return v[1:-1].replace('\\"', '"')
        return v
    # fast paths for the two shapes that make up nearly every value (0x.. and decimal);
    # anything int() would accept but the strict regexes would not (1_000) stays a string
    if c.isdigit() or (c in "-+" and v[1:2].isdigit()):
        if "_" not in v:
            try:
                body = v[1:] if c in "-+" else v
                if body[:2] in ("0x", "0X"):
                    return int(v, 16)
                return int(v)
            except ValueError:
                pass
        if _HEX_RE.match(v):
            return int(v, 16)
        if _INT_RE.match(v):
            return int(v)
    return v


def _parse_args_slow(text: str) -> dict:
    out: dict = {}
    for m in _ARG_RE.finditer(text):
        out[m.group("k")] = convert_value(m.group("v"))
    return out


def parse_args(text: str) -> dict:
    """Generic ``key:val`` / ``key = val`` argument parser.

    Most traceprinter arguments are plain ``key:value`` tokens; those take a split-based
    fast path (about 3x faster). Anything else - quotes, ``=``, a key that is not a plain
    identifier, ``key: value`` with a space - goes through the regex, which defines the
    semantics (the fast path gives the same result for the shapes it accepts).
    """
    if '"' in text or "=" in text:
        return _parse_args_slow(text)
    out: dict = {}
    for tok in text.replace(",", " ").split():
        k, sep, v = tok.partition(":")
        if not sep:
            continue
        if not v:
            return _parse_args_slow(text)
        if not _IDENT_RE.match(k):
            if "->" in k:  # info->pid:5 (the regex finds the trailing identifier)
                k = k.rsplit("->", 1)[1]
                if _IDENT_RE.match(k):
                    out[k] = convert_value(v)
                    continue
            return _parse_args_slow(text)
        out[k] = convert_value(v)
    return out


def _parse_user(rest: str) -> tuple[str, dict]:
    """Parse the payload of a user event.

    Accepted shapes: ``EVENT:900, d0:0x1 d1:0x1f4``,
    ``EVENT:910 STR:"id=1 ..."``, ``900 d0:1 d1:500``, ``900 1 500``.
    """
    args: dict = {}
    m = _USER_CODE_RE.match(rest)
    tail = rest
    if m:
        args["code"] = int(m.group(1), 0)
        tail = rest[m.end():].lstrip(" ,")
    q = _QUOTED_RE.search(tail)
    if q:
        args["str"] = q.group(1).replace('\\"', '"')
        tail_wo_str = tail[: q.start()] + tail[q.end():]
    else:
        tail_wo_str = tail
    kv = parse_args(tail_wo_str)
    for k, v in kv.items():
        if k.upper() == "STR":
            continue
        if "str" in args and re.fullmatch(r"[dD]\d+", k):
            continue  # 8.0 also dumps a string event's payload as raw words d0..dN
        args[k.lower() if k.lower() in ("d0", "d1") else k] = v
    if "d0" not in args and "str" not in args:
        ints = [convert_value(tok) for tok in re.split(r"[\s,]+", tail_wo_str) if tok]
        ints = [i for i in ints if isinstance(i, int)]
        if len(ints) >= 1:
            args["d0"] = ints[0]
        if len(ints) >= 2:
            args["d1"] = ints[1]
    if "str" not in args and "d0" not in args and tail.strip():
        args["str"] = tail.strip()
    code = args.get("code")
    return (f"EVENT{code}" if code is not None else "EVENT"), args


def _split_event(cls: str, rest: str, sem_probe=classify) -> tuple[str, dict]:
    """Split the text after ``CLASS:`` into event name and args."""
    if cls.upper().startswith(("USR", "USER")):
        return _parse_user(rest)
    rest = rest.strip()
    if not rest:
        return "", {}
    first, _, tail = rest.partition(" ")
    args: dict = {}
    name = first
    m = _NAME_NUM_RE.match(first)
    if m:  # KER_CALL:MSG_SENDV/11
        name = m.group("name")
        args["kcall"] = int(m.group("num"))
    elif ":" in first:  # e.g. "EVENT:12," - keep the part before ':' as name
        name, _, v = first.partition(":")
        tail = f"{name}:{v} {tail}"
    if cls.upper().startswith("INT_"):
        v = convert_value(name.rstrip(","))
        if isinstance(v, int):
            args["vector"] = v
    args.update(parse_args(tail))
    return name.rstrip(","), args


def parse_lines(lines: Iterable[str], source: str = "<text>") -> ParsedTrace:
    """Parse traceprinter text (an iterable of lines) into a :class:`ParsedTrace`."""
    header: dict[str, str] = {}
    events: list[Event] = []
    last_raw: int | None = None
    epoch = 0
    ts_bits: int | None = None
    total = unparsed = 0
    samples: list[str] = []
    warnings: list[str] = []
    in_events = False
    pending: list[tuple[int, int, int, str, str, dict]] = []  # cycles, cpu, line, cls, name, args
    preamble: list[str] = []  # non-header lines before the first event (banners, or an unknown format)

    for lineno, raw_line in enumerate(lines, 1):
        line = raw_line.rstrip("\r\n")
        total += 1
        # Fast path: an indented one-pair `key:value` line after an event is a continuation
        # line (most lines of a real trace). Event lines always contain spaces (`CPU:..`),
        # so they never take this path; anything unusual falls through to the full logic.
        if pending and line[:1] in (" ", "\t"):
            st = line.strip()
            if not st:
                continue
            k, sep, v = st.partition(":")
            if sep and v and not (" " in st or "," in st or '"' in st or "=" in st):
                if "->" in k:
                    k = k.rsplit("->", 1)[1]
                if _IDENT_RE.match(k):
                    if pending[-1][3].startswith(("USR", "USER")):
                        pending[-1][5].setdefault("str", st)
                    else:
                        pending[-1][5].setdefault(k, convert_value(v))
                    continue
        elif not line.strip():
            continue
        m = _EVENT_RE.match(line)
        if m:
            in_events = True
            raw = int(m.group("ts"), 16)
            # QNX 8.0's default t: form prints the full counter (t:0x45e8f96d4d); only an
            # 8-digit t: value is the 32-bit form that needs unwrapping.
            if m.group("tsk") == "t" and len(m.group("ts")) <= 8:
                bits = 32
                if last_raw is not None and raw < last_raw and last_raw - raw > (1 << 31):
                    epoch += _WRAP32
                last_raw = raw
                cycles = epoch + raw
            else:
                bits = 64
                cycles = raw
            if ts_bits is None:
                ts_bits = bits
            elif ts_bits != bits:
                warnings.append(f"line {lineno}: mixed t:/c: timestamp forms")
            cls = m.group("cls")
            name, args = _split_event(cls, m.group("rest"))
            pending.append((cycles, int(m.group("cpu")), lineno, cls.upper(), name, args))
            continue
        if not in_events:
            if "KERNEL EVENTS" in line.upper():
                in_events = True
                continue
            hm = _HEADER_RE.match(line)
            if hm and hm.group("val"):
                header[hm.group("key").strip().upper()] = hm.group("val")
            elif len(preamble) < MAX_UNPARSED_SAMPLES:
                preamble.append(f"{lineno}: {line[:160]}")
            continue
        # after the first event: continuation lines are indented key:val pairs
        # traceprinter right-aligns continuation keys, so a key longer than the padding
        # (`event->sigev_notify_function_p:0x0`) starts in column 0: accept those too.
        if pending and (line[:1].isspace() or _CONT_KEY_RE.match(line)):
            # Indented lines belong to the previous event (PROCCREATE_NAME details,
            # KER_CALL message dumps such as `msg[0]:"" (0x.. 0x.. 0x..)` in 8.0).
            st = line.strip()
            k, sep, v = st.partition(":")
            # nearly all continuation lines are one `key:value` (pid:5, info->tid:2)
            if sep and v and not any(ch in st for ch in ' ,"='):
                if "->" in k:
                    k = k.rsplit("->", 1)[1]
                extra = {k: convert_value(v)} if _IDENT_RE.match(k) else parse_args(line)
            else:
                extra = parse_args(line)
            cls_ = pending[-1][3]
            if cls_.startswith(("USR", "USER")):
                pending[-1][5].setdefault("str", line.strip())
            else:
                for k, v in extra.items():
                    pending[-1][5].setdefault(k, v)
            continue
        unparsed += 1
        if len(samples) < MAX_UNPARSED_SAMPLES:
            samples.append(f"{lineno}: {line[:160]}")

    cps = _cycles_per_sec(header)
    cps_known = cps is not None
    if cps is None:
        cps = 1_000_000_000
        warnings.append("no CYCLES_PER_SEC in header; assuming 1 cycle = 1 ns")
    cpu_count = _cpu_count(header, pending)

    for i, (cycles, cpu, lineno, cls, name, args) in enumerate(pending):
        events.append(Event(
            t_ns=cycles * 1_000_000_000 // cps, cpu=cpu, cls=cls, name=name, args=args,
            cycles=cycles, sem=classify(cls, name), line=lineno, seq=i,
        ))
    # traceprinter output is mostly ordered, but per-CPU buffers can interleave.
    events.sort(key=lambda e: (e.cycles, e.seq))
    if not pending and preamble:
        # nothing matched the event syntax: show what the lines look like (ddoc calibrate)
        samples = preamble
        warnings.append("no event lines recognised; is this traceprinter output?")
    if unparsed:
        warnings.append(f"{unparsed} line(s) not understood (kept out of the analysis)")
    return ParsedTrace(
        header=header, cycles_per_sec=cps, cpu_count=cpu_count, events=events,
        timestamp_bits=ts_bits or 64, lines_total=total, lines_unparsed=unparsed,
        unparsed_samples=samples, warnings=warnings, source=source,
        cycles_per_sec_from_header=cps_known,
    )


def parse_text(text: str, source: str = "<text>") -> ParsedTrace:
    return parse_lines(text.splitlines(), source=source)


def parse_file(path: str | os.PathLike) -> ParsedTrace:
    """Parse traceprinter text; ``.gz`` files are decompressed on the fly."""
    p = Path(path)
    if p.suffix.lower() == ".gz":
        import gzip
        with gzip.open(p, "rt", encoding="utf-8", errors="replace") as fh:
            return parse_lines(fh, source=str(p))
    with p.open("r", encoding="utf-8", errors="replace") as fh:
        return parse_lines(fh, source=str(p))


def _cycles_per_sec(header: dict[str, str]) -> int | None:
    for k, v in header.items():
        if "CYCLES_PER_SEC" in k.replace(" ", "_"):
            try:
                cps = int(v.split()[0], 0)
            except (ValueError, IndexError):
                return None
            return cps if cps > 0 else None
    return None


def _cpu_count(header: dict[str, str], pending) -> int:
    for k, v in header.items():
        if k.replace(" ", "_") in ("TRACE_CPU_NUM", "CPU_NUM", "NUM_CPUS"):
            try:
                return max(1, int(v.split()[0]))
            except (ValueError, IndexError):
                break
    return max((p[1] for p in pending), default=0) + 1


# --------------------------------------------------------------------------- running traceprinter
#: Arguments for traceprinter.  Kept in one place so they can be calibrated.
TRACEPRINTER_FORMAT = "c:0x%016c CPU:%02C %-16Z:%-18z"


class TraceprinterError(RuntimeError):
    pass


def find_traceprinter(explicit: str | None = None) -> str | None:
    """Locate ``traceprinter``: explicit path, ``$QNX_HOST/usr/bin``, then ``PATH``."""
    if explicit:
        return explicit if Path(explicit).exists() or shutil.which(explicit) else None
    qnx_host = os.environ.get("QNX_HOST")
    if qnx_host:
        for exe in ("traceprinter", "traceprinter.exe"):
            cand = Path(qnx_host) / "usr" / "bin" / exe
            if cand.exists():
                return str(cand)
    return shutil.which("traceprinter")


def run_traceprinter(kev: str | os.PathLike, exe: str | None = None, timeout: float = 300) -> str:
    """Convert a ``.kev`` file to text with traceprinter.

    Tries the 64-bit cycle format first (``-p``); if this traceprinter does not
    accept it, falls back to its default output format.
    """
    tp = find_traceprinter(exe)
    if not tp:
        raise TraceprinterError(
            "traceprinter not found. Install QNX SDP 8.0 and source qnxsdp-env "
            "(sets $QNX_HOST), pass --traceprinter PATH, or convert on the target "
            "(`ddoc pull --remote-traceprinter`) and analyze the .txt file."
        )
    attempts = [[tp, "-f", str(kev), "-p", TRACEPRINTER_FORMAT], [tp, "-f", str(kev)]]
    last_err = ""
    for cmd in attempts:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                                 encoding="utf-8", errors="replace")
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_err = str(exc)
            continue
        out = res.stdout or ""
        if res.returncode == 0 and any(_EVENT_RE.match(ln) for ln in out.splitlines()[:5000]):
            return out
        last_err = (res.stderr or out or "no event lines in output").strip()[:500]
    raise TraceprinterError(f"traceprinter failed on {kev}: {last_err}")


def load_parsed(path: str | os.PathLike, traceprinter: str | None = None) -> ParsedTrace:
    """Parse a ``.kev`` (via traceprinter) or a traceprinter text file."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"no such file: {p}")
    if _is_kev(p):
        text = run_traceprinter(p, traceprinter)
        return parse_text(text, source=str(p))
    return parse_file(p)


def _is_kev(p: Path) -> bool:
    if p.suffix.lower() == ".kev":
        return True
    if p.suffix.lower() == ".gz":
        return False  # compressed traceprinter text
    try:
        with p.open("rb") as fh:
            head = fh.read(512)
    except OSError:
        return False
    # binary .kev files contain NULs; traceprinter text never does
    return b"\x00" in head
