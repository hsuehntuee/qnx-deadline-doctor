# SPDX-License-Identifier: MIT
"""Build a captioned rough-cut demo video (< 3 min) from the real recordings.

    python tools/media/make_video.py            # writes docs/submission/media/deadline-doctor-roughcut.mp4 (+ .srt)

Inputs (all produced from real QNX 8.0 runs):
  docs/submission/media/casts/*.cast        terminal recordings (tools/media/record_demo.py, run in WSL)
  docs/submission/media/*.png               HTML report / Perfetto screenshots
  docs/submission/media/mcp-session-transcript.md   (host/tools/mcp_session.py)
  host/tests/data/qnx800-qemu/inversion/snap-1.txt.gz   raw traceprinter lines for the opening

Needs Pillow; encodes with ffmpeg (on PATH, or through `wsl ffmpeg` on Windows).
Terminal scenes are replayed from the casts: the text is exactly what the run printed, idle
gaps longer than 1.2 s are shortened, and a badge shows when a scene plays faster than real time.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

REPO = Path(__file__).resolve().parents[2]
MEDIA = REPO / "docs" / "submission" / "media"
W, H = 1280, 720
FPS = 10
CAP_H = 104
BG, FG, DIM, ACC, RED, GRN = "#0d1117", "#e6edf3", "#8b949e", "#58a6ff", "#ff6b6b", "#3fb950"
FONTS = Path("C:/Windows/Fonts") if sys.platform == "win32" else Path("/usr/share/fonts/truetype/dejavu")


def font(name: str, size: int) -> ImageFont.FreeTypeFont:
    for cand in ([name] if isinstance(name, str) else name):
        p = FONTS / cand
        if p.exists():
            return ImageFont.truetype(str(p), size)
    return ImageFont.truetype("DejaVuSansMono.ttf", size)


MONO = font("CascadiaMono.ttf", 15)
MONO_S = font("CascadiaMono.ttf", 13)
UI = font("segoeui.ttf", 24)
UI_B = font("segoeuib.ttf", 26)
TITLE = font("segoeuib.ttf", 58)
SUB = font("segoeui.ttf", 28)
CW = MONO.getbbox("M")[2]
LH = 19
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")


# --------------------------------------------------------------------------- frames
@dataclass
class Clip:
    frames: list[tuple[Image.Image, float]] = field(default_factory=list)   # (image, seconds)
    captions: list[tuple[float, float, str]] = field(default_factory=list)  # relative

    @property
    def dur(self) -> float:
        return sum(d for _, d in self.frames)


def caption_bar(img: Image.Image, text: str) -> Image.Image:
    if not text:
        return img
    im = img.copy()
    d = ImageDraw.Draw(im, "RGBA")
    d.rectangle([0, H - CAP_H, W, H], fill=(0, 0, 0, 215))
    lines = textwrap.wrap(text, 92)[:3]
    y = H - CAP_H + (CAP_H - 32 * len(lines)) // 2
    for ln in lines:
        w = d.textlength(ln, font=UI)
        d.text(((W - w) / 2, y), ln, font=UI, fill="white")
        y += 32
    return im


def card(title: str, lines: list[tuple[str, str]], title_color: str = FG) -> Image.Image:
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.text((60, 40), title, font=UI_B, fill=title_color)
    y = 96
    for text, color in lines:
        f = MONO if not text.startswith("##") else UI_B
        t = text[2:].strip() if text.startswith("##") else text
        for ln in (textwrap.wrap(t, 118) or [""]):
            d.text((60, y), ln, font=f, fill=color)
            y += LH + (10 if f is UI_B else 2)
        if y > H - CAP_H - 20:
            break
    return im


TERM_FONTS = {15: (MONO, 19), 13: (font("CascadiaMono.ttf", 13), 16), 12: (font("CascadiaMono.ttf", 12), 15)}


def term_size(n_lines: int) -> int:
    """Largest terminal font (15/13/12 px) whose screen holds n_lines."""
    for size in (15, 13, 12):
        if n_lines <= (H - CAP_H - 50) // TERM_FONTS[size][1]:
            return size
    return 15   # too long anyway: scroll at the normal size


def terminal_frame(lines: list[str], title: str, badge: str = "", size: int = 15) -> Image.Image:
    mono, lh = TERM_FONTS[size]
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, W, 34], fill="#161b22")
    for i, c in enumerate(("#ff5f56", "#ffbd2e", "#27c93f")):
        d.ellipse([14 + i * 20, 11, 26 + i * 20, 23], fill=c)
    d.text((84, 8), title, font=MONO, fill=DIM)
    d.text((W - 360, 8), "real QNX 8.0 run in QEMU, recorded 2026-11-24", font=MONO_S, fill=DIM)
    if badge:
        d.rounded_rectangle([W - 120, 44, W - 14, 70], 6, fill="#30363d")
        d.text((W - 110, 47), badge, font=MONO_S, fill=FG)
    rows = (H - CAP_H - 50) // lh
    y = 44
    for ln in lines[-rows:]:
        color = FG
        if ln.startswith("$ "):
            color = ACC
        elif "VERDICT" in ln or "PRIORITY_INVERSION" in ln or "HEAD_OF_LINE" in ln or "PREEMPTION" in ln:
            color = "#ffa657"
        elif "misses=" in ln and "done" in ln:
            color = GRN
        d.text((16, y), ln, font=mono, fill=color)
        y += lh
    return im


def wrap_term(text: str, cols: int) -> list[str]:
    out: list[str] = []
    for raw in text.split("\n"):
        if "\r" in raw:
            raw = raw.split("\r")[-1] or raw.replace("\r", "")
        while len(raw) > cols:
            out.append(raw[:cols])
            raw = raw[cols:]
        out.append(raw)
    return out


def cast_clip(path: Path, slot: float, captions: list[str], max_gap: float = 1.2) -> Clip:
    """Replay a cast into ~slot seconds of frames (idle gaps shortened, typing animated)."""
    lines = path.read_text(encoding="utf-8").splitlines()
    head = json.loads(lines[0])
    title = head.get("title", path.stem)
    events = [json.loads(l) for l in lines[1:]]
    # compress idle gaps, add typing time for each command
    timeline: list[tuple[float, str, str]] = []
    t_prev, t_out = 0.0, 0.0
    for t, kind, data in events:
        t_out += min(t - t_prev, max_gap)
        t_prev = t
        if kind == "i":
            typing = min(1.2, 0.025 * len(data) + 0.2)
            timeline.append((t_out, "type", data))
            t_out += typing
        elif data.startswith("$ "):
            continue                      # already typed
        else:
            timeline.append((t_out, "o", ANSI.sub("", data)))
    natural = t_out + 1.5
    speed = max(1.0, natural / slot)
    full = "".join(("$ " + d + "\n") if k == "type" else d.replace("\r\n", "\n") for _, k, d in timeline)
    size = term_size(len(wrap_term(full, (W - 32) // CW)))
    cols = (W - 32) // TERM_FONTS[size][0].getbbox("M")[2]
    clip = Clip()
    buf = ""
    last_img = None
    frame_t = 1.0 / FPS
    i = 0
    total = slot
    t = 0.0
    typing: tuple[float, str] | None = None
    while t < total:
        real_t = t * speed
        while i < len(timeline) and timeline[i][0] <= real_t:
            _, kind, data = timeline[i]
            if kind == "type":
                if typing:
                    buf += "$ " + typing[1] + "\n"
                typing = (timeline[i][0], data)
            else:
                if typing:
                    buf += "$ " + typing[1] + "\n"
                    typing = None
                buf += data.replace("\r\n", "\n")
            i += 1
        shown = buf
        if typing:
            n = int((real_t - typing[0]) / 0.025) if real_t > typing[0] else 0
            shown += "$ " + typing[1][:max(0, n)] + "\u2588"
        img = terminal_frame(wrap_term(shown, cols), title, f"\u25b6\u25b6 x{speed:.1f}" if speed > 1.05 else "",
                             size)
        if last_img is not None and img.tobytes() == last_img.tobytes():
            clip.frames[-1] = (clip.frames[-1][0], clip.frames[-1][1] + frame_t)
        else:
            clip.frames.append((img, frame_t))
            last_img = img
        t += frame_t
    n = len(captions)
    for k, c in enumerate(captions):
        clip.captions.append((total * k / n, total * (k + 1) / n, c))
    return clip


def still_clip(img: Image.Image, dur: float, captions: list[str]) -> Clip:
    c = Clip([(img, dur)])
    n = len(captions)
    for k, cap in enumerate(captions):
        c.captions.append((dur * k / n, dur * (k + 1) / n, cap))
    return c


def screenshot(path: Path, label: str) -> Image.Image:
    im = Image.new("RGB", (W, H), BG)
    shot = Image.open(path).convert("RGB")
    area_h = H - CAP_H - 46
    scale = min((W - 40) / shot.width, area_h / shot.height)
    shot = shot.resize((int(shot.width * scale), int(shot.height * scale)), Image.LANCZOS)
    im.paste(shot, ((W - shot.width) // 2, 40))
    ImageDraw.Draw(im).text((20, 10), label, font=MONO_S, fill=DIM)
    return im


def frames_clip(frame_dir: Path, first: int, last: int, step: int, sec_per_frame: float,
                captions: list[tuple[float, str]], label: str) -> Clip:
    """A screen recording made of numbered PNG frames (tools/media/shoot.mjs --frames)."""
    clip = Clip()
    for n in range(first, last + 1, step):
        f = frame_dir / f"f{n:05d}.png"
        if f.exists():
            clip.frames.append((screenshot(f, label), sec_per_frame))
    dur = clip.dur
    bounds = [t for t, _ in captions] + [dur]
    for (t, cap), end in zip(captions, bounds[1:]):
        clip.captions.append((t, min(end, dur), cap))
    return clip


# --------------------------------------------------------------------------- content
def raw_trace_clip(dur: float, caption: str) -> Clip:
    src = REPO / "host/tests/data/qnx800-qemu/inversion/snap-1.txt.gz"
    with gzip.open(src, "rt", encoding="utf-8", errors="replace") as fh:
        lines = [l.rstrip("\n") for _, l in zip(range(3000), fh)]
    ev = [l for l in lines if re.match(r"[tc]:0x", l)][400:1400]
    clip = Clip()
    rows = (H - CAP_H - 50) // LH
    steps = int(dur * FPS)
    for k in range(steps):
        start = int(k * (len(ev) - rows) / max(steps - 1, 1))
        img = terminal_frame([l[:150] for l in ev[start:start + rows]],
                             "traceprinter -f snap-1.kev   (one 3.5 s snapshot: 84,850 lines)")
        clip.frames.append((img, 1.0 / FPS))
    clip.captions.append((0, dur, caption))
    return clip


def mcp_card() -> Image.Image:
    md = (MEDIA / "mcp-session-transcript.md").read_text(encoding="utf-8")
    calls = re.findall(r"\*\*→ `(\w+)`\*\* `([^`]*)`", md)
    blocks = re.findall(r"```json\n(.*?)\n```", md, re.S)
    lines: list[tuple[str, str]] = [("## MCP client  ->  ddoc mcp (stdio), real QNX 8.0 snapshot", ACC)]
    for (name, args), blk in zip(calls, blocks):
        lines.append((f"-> {name} {args[:90]}", ACC))
        try:
            data = json.loads(blk.split("\n  ... (truncated)")[0])
        except ValueError:
            data = None
        if name == "analyze_snapshot" and isinstance(data, dict):
            lines.append(("   " + data["verdict"], FG))
        elif name == "explain_finding" and isinstance(data, dict):
            lines.append(("   " + data["title"] + ": " + data["fix"][:150], FG))
        elif name == "thread_timeline" and isinstance(data, dict) and data.get("threads"):
            t = data["threads"][0]
            st = ", ".join(f"{iv['state']} {iv['dur_us']:.0f}us p{iv['priority']}" for iv in t["intervals"][1:4])
            lines.append((f"   {t['thread']}: {st}", FG))
        elif name == "ipc_transactions" and isinstance(data, list) and data:
            x = data[0]
            lines.append((f"   {x['client_label']} -> {x['server_label']}: send-blocked "
                          f"{x['send_blocked_us']:.0f} us, service {x['service_us']:.0f} us", FG))
        elif name == "list_snapshots":
            lines.append(("   snap-2: trigger = deadline miss of av_control", FG))
    lines.append(("", FG))
    lines.append(("## Assistant's answer (Claude, written from the tool results above)", GRN))
    lines.append(("av_control (prio 60) missed by 1652 us. It was blocked on the world-model mutex held by "
                  "av_fusion's worker thread, which sat READY at priority 20 for 2014 us while hog (prio 30, the "
                  "diagnostics job) ran. The worker never got av_control's priority: the mutex was created "
                  "with PTHREAD_PRIO_NONE. Fix: create it with PTHREAD_PRIO_INHERIT (QNX's default).", FG))
    return card("AI-assisted investigation over MCP", lines)


def results_card() -> Image.Image:
    rows = [
        ("##Results on QNX 8.0 in QEMU (real kernel traces)", FG),
        ("", FG),
        ("scenario      injected fault                                  misses  top finding of the misses", DIM),
        ("pipeline      world-model mutex PTHREAD_PRIO_NONE + diag job   27.8%   PRIORITY_INVERSION (mutex) 82%", FG),
        ("pipeline-ok   same load, mutex with priority inheritance       0.91%   no interference", FG),
        ("condvar       worker at prio 20 signals a condvar, diag job    25.1%   PRIORITY_INVERSION (condvar) 93%", FG),
        ("inversion     sensor_srv -F (_NTO_CHF_FIXED_PRIORITY)          27.4%   PRIORITY_INVERSION         91%", FG),
        ("hol           2 ms requests from a low-priority client         29.2%   HEAD_OF_LINE_BLOCKING      96%", FG),
        ("preempt       priority-70 bursts                                8.8%   PREEMPTION                 92%", FG),
        ("", FG),
        ("Fresh clone, all 8 scenarios, 3 min 25 s (docs/results/).  Live: miss -> card 1.21 s median.", DIM),
        ("8 vCPUs, 2 x 30 min: 1.8 M jobs each, 0 failed snapshots.", DIM),
        ("Fuzzing: 6,000+ damaged traces, 0 crashes.  Secure-mode secpol: 5 escalations denied.", DIM),
    ]
    return card("Does it work?", rows)


def title_card(big: str, sub: str, small: str = "") -> Image.Image:
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    w = d.textlength(big, font=TITLE)
    d.text(((W - w) / 2, 230), big, font=TITLE, fill=FG)
    for k, ln in enumerate(textwrap.wrap(sub, 70)):
        w = d.textlength(ln, font=SUB)
        d.text(((W - w) / 2, 320 + k * 40), ln, font=SUB, fill=DIM)
    if small:
        w = d.textlength(small, font=UI)
        d.text(((W - w) / 2, 450), small, font=UI, fill=ACC)
    return im


# --------------------------------------------------------------------------- assemble
LIVE_FRAMES = Path(os.environ.get("LIVE_FRAMES", REPO / "tools" / "media" / ".live-frames"))


def build() -> list[Clip]:
    casts = MEDIA / "casts"
    live = LIVE_FRAMES
    return [
        still_clip(title_card("Deadline Doctor for QNX 8.0",
                              "It tells you why you missed the deadline.",
                              "QNX SDP 8.0  ·  QEMU  ·  Developer Tooling"), 4,
                   ["A real-time task on QNX misses its deadline. Why?"]),
        raw_trace_clip(5, "The answer is in the kernel event trace - among tens of thousands of events like these. "
                          "Deadline Doctor finds it for you, live."),
        cast_clip(casts / "01-boot.cast", 9,
                  ["QNX 8.0 running in QEMU with KVM on a laptop - no hardware.",
                   "hello: 2 CPUs, the cycle counter, and TraceEvent() works - the kernel is instrumented."]),
        frames_clip(live, 60, 300, 2, 0.25, [
            (0, "Live mode: ddocd on QNX streams every miss and snapshot over one ssh channel; "
                "each snapshot is diagnosed as it lands. Build 1.4 of an AV pipeline is running: healthy."),
            (7.6, "Build 1.5 is deployed: the world-model mutex is created without priority inheritance. "
                  "Misses jump."),
            (10.5, "About 1.2 s after each miss, its root cause: priority inversion through the mutex - "
                 "control waits for the fusion worker (prio 20), preempted by a prio-30 job."),
            (23.6, "Build 1.5.1 restores PTHREAD_PRIO_INHERIT: the misses are gone."),
        ], "ddoc live --target root@127.0.0.1:2222   (real QNX 8.0 in QEMU, 2x speed)"),
        still_clip(screenshot(MEDIA / "dashboard-live.png", "ddoc live  -  a root-cause card"), 7,
                   ["Each card: the blame chain, the explanation, the QNX-specific fix, and links to the "
                    "full report and to Perfetto."]),
        cast_clip(casts / "04-analyze.cast", 16,
                  ["The same engine on the command line: ddoc rebuilds every thread's scheduling states, "
                   "every message and every mutex wait from the kernel trace...",
                   "...finds who unlocked the mutex and follows it: the worker ran at prio 20 and was "
                   "preempted by the prio-30 diagnostics job. Fix: PTHREAD_PRIO_INHERIT."]),
        still_clip(screenshot(MEDIA / "report-pipeline-findings.png", "report.html - findings and swim lanes"), 5,
                   ["A self-contained HTML report with root-cause cards and swim lanes..."]),
        still_clip(screenshot(MEDIA / "perfetto-pipeline.png", "ddoc perfetto --around-miss 1  ->  ui.perfetto.dev"), 5,
                   ["...and a Perfetto timeline with the late task and its blame chain on top."]),
        cast_clip(casts / "05-other-faults.cast", 14,
                  ["Not a one-trick detector: a server channel without priority inheritance...",
                   "...head-of-line blocking, plain preemption - and condition variables, where QNX cannot "
                   "boost the thread you wait for."]),
        still_clip(results_card(), 14,
                   ["Real QNX 8.0 traces from a fresh clone: the injected cause is the top finding in 82-96% of all misses.",
                    "It holds on 8 vCPUs and in 30-minute runs, survives fuzzing, and runs under a QNX "
                    "security policy that lets ddocd attach only /dev/ddoc."]),
        still_clip(mcp_card(), 10,
                   ["ddoc is also an MCP server: an AI assistant can follow the blame chain with you."]),
        still_clip(screenshot(MEDIA / "architecture-1080p.png", "how it works"), 6,
                   ["Resource manager, kernel event tracing, message passing, pulses, secpol - on QNX 8.0."]),
        still_clip(title_card("Deadline Doctor for QNX 8.0",
                              "It tells you why you missed the deadline.",
                              "Code, codelab and real traces: links on the Devpost page"), 4,
                   ["Deadline Doctor - it tells you why you missed the deadline."]),
    ]


def srt_time(t: float) -> str:
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def main() -> int:
    out = MEDIA / "deadline-doctor-roughcut.mp4"
    work = REPO / "tools" / "media" / ".frames"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    clips = build()
    concat, srt = [], []
    t0, n = 0.0, 0
    for clip in clips:
        t_local = 0.0
        for img, d in clip.frames:
            cap = next((c for a, b, c in clip.captions if a <= t_local + 1e-6 < b), "")
            # split the frame at caption boundaries so captions change on time
            bounds = sorted({t_local, t_local + d} | {a for a, _, _ in clip.captions if t_local < a < t_local + d})
            for a, b in zip(bounds, bounds[1:]):
                cap = next((c for s, e, c in clip.captions if s <= a + 1e-6 < e), "")
                n += 1
                f = work / f"f{n:05d}.png"
                caption_bar(img, cap).save(f, optimize=False)
                concat.append(f"file '{f.name}'\nduration {b - a:.3f}")
            t_local += d
        for a, b, c in clip.captions:
            srt.append((t0 + a, t0 + b, c))
        t0 += clip.dur
    concat.append(f"file 'f{n:05d}.png'")
    (work / "list.txt").write_text("\n".join(concat) + "\n", encoding="utf-8")
    srt_path = out.with_suffix(".srt")
    srt_path.write_text("".join(f"{k}\n{srt_time(a)} --> {srt_time(b)}\n{c}\n\n"
                                for k, (a, b, c) in enumerate(srt, 1)), encoding="utf-8")
    print(f"{n} unique frames, {t0:.1f} s")
    if shutil.which("ffmpeg"):
        cmd = ["ffmpeg"]
        to_posix = str
    else:   # Windows: use ffmpeg inside WSL
        cmd = ["wsl", "-d", "Ubuntu", "--", "ffmpeg"]
        to_posix = lambda p: "/mnt/" + str(p)[0].lower() + str(p)[2:].replace("\\", "/")  # noqa: E731
    cmd += ["-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", to_posix(work / "list.txt"),
            "-vf", "fps=25,format=yuv420p", "-c:v", "libx264", "-preset", "medium", "-crf", "20",
            "-movflags", "+faststart", to_posix(out)]
    subprocess.run(cmd, check=True)
    shutil.rmtree(work, ignore_errors=True)
    print(f"wrote {out} and {srt_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
