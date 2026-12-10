# Results: stress, long runs, fuzzing, live latency

This page holds the measurements behind the numbers in the README: the eight scenarios, 8-vCPU
and 30-minute runs, fuzzing, and live-mode latency. It is for readers who want to check those
numbers or reproduce them.

Everything below was measured between 2026-11-24 and 2026-12-10 with QNX SDP 8.0, version 8.0.0,
x86_64 images built by `mkqnximage`, running in QEMU 8.2 with KVM under WSL2 on Ubuntu 24.04, on a 20-thread laptop.
Up to three VMs ran at the same time, so host load adds VM timer latency to some numbers; the
sections say where that matters. Each section gives the commands that reproduce it.

## 1. Scenarios on 2 vCPUs: the reference

### All eight scenarios from a fresh clone

| Scenario | What is injected | Jobs late | Top finding over all analyzed misses |
|---|---|---|---|
| pipeline | world-model mutex `PTHREAD_PRIO_NONE` + diagnostics job at prio 30 | 27.8% | PRIORITY_INVERSION via the mutex in 170 of 208, or 82% |
| pipeline-ok | same pipeline and load, mutex with priority inheritance | 0.91% | no interference across 65 misses: own execution, slow server, platform latency, interrupt load |
| inversion | `sensor_srv -F` with `_NTO_CHF_FIXED_PRIORITY` + `hog` at prio 30 | 27.4% | PRIORITY_INVERSION via message passing in 193 of 211, or 91% |
| hol | bulk_client at prio 10 sends 2 ms requests to the same server | 29.2% | HEAD_OF_LINE_BLOCKING in 206 of 214, or 96% |
| preempt | hog at prio 70, 3 ms bursts | 8.8% | PREEMPTION in 193 of 209, or 92% |
| healthy | hog at prio 30 next to the loop, inheritance on | 0.39% | no interference |
| condvar | planner at prio 60 waits on a condition variable for a worker at prio 20 + hog at prio 30 | 25.1% | PRIORITY_INVERSION via the condvar in 198 of 212, or 93% |
| condvar-ok | same, worker at the planner's priority | 0.91% | no interference |

This is one run from a fresh clone, `qemu/bringup.sh --clean-image --stop` on 2026-11-25, which
took 3 min 25 s: 10 s per scenario, 9,990 jobs of a 1 kHz task with an 800 us budget measured
from each job's release, and every snapshot of each run analyzed. Raw logs:
[`docs/results/2vcpu-fresh-clone/`](results/2vcpu-fresh-clone/).

Setup: QNX SDP 8.0, version 8.0.0, x86_64, QEMU 8.2 with KVM on WSL2 on a Windows 11 laptop,
2 vCPUs. With 4 vCPUs and nothing pinned, the late task migrates across CPUs, and the committed
snapshot `host/tests/data/qnx800-qemu-smp4` still has PRIORITY_INVERSION in 46 of 51 misses, or
90%. For 8 vCPUs and 30-minute runs, see [section 2](#2-8-vcpus) and [section 3](#3-30-minute-run).

A condition variable has no owner, so QNX cannot boost the thread that will signal it. Deadline
Doctor finds that thread anyway, as the one that moved the waiter out of `CONDVAR`, and follows
it like a mutex owner.

Stress, soak and fuzz runs are covered in [sections 2](#2-8-vcpus) to [4](#4-fuzzing): 8 vCPUs; two
30-minute runs with 1.8 M jobs and 288 / 322 snapshots each, 0 failed, and ddocd memory flat;
6,000 damaged text traces in two campaigns and 150 damaged `.kev` files without a crash, after fuzzing found 4 bugs that were then fixed.
Security is covered in the README section on QNX features: ddocd and the instrumented tasks run
under their own types on a QNX image that enforces its security policy, built with
`mkqnximage --secpol=secure`. The policy refuses attaching another path, running the recorder
from a task type, and signalling other users' processes.

`qemu/bringup.sh` reproduces this table from scratch. It builds, boots, runs the eight scenarios,
pulls the snapshots and checks each diagnosis with `ddoc check --expect`. The snapshots are kept
as regression tests in `host/tests/test_real_qnx800.py`.

`qemu/bringup.sh --clean-image --stop` from a fresh clone on a quiet host passed every stage and
all eight scenarios, with `ddoc check` over every snapshot, in 3 min 25 s on 2026-11-25. The logs
are in `docs/results/2vcpu-fresh-clone/`; an earlier run on 2026-11-24 took 3 min 19 s. A first
attempt while a video was being encoded on the same host failed three healthy gates. It exposed
two attribution errors, both now fixed: a wait split by a CPU migration lost its waker, and a
lower-priority runner was called PREEMPTION instead of platform latency.
In the fresh-clone run recorded in `docs/results/2vcpu-fresh-clone/`, the fault scenarios
are diagnosed with the expected cause in 82-96 % of all their analyzed misses, and the healthy
variants show no interference.

`qemu/repeat.sh --setup --stop` repeated all eight scenarios ten times on 2026-12-10, 80 scenario runs
in all; `docs/results/repeat-10x/summary.txt` has every run. All 50 fault runs passed. Pooled over
every analyzed miss, the expected cause was named for 95.8 % of `inversion`, 95.9 % of `hol`,
88.9 % of `preempt`, 91.5 % of `pipeline` and 95.4 % of `condvar` misses. The healthy variants
blamed another thread for 6 of 1,511 analyzed misses, 0.4 %, each a single PREEMPTION finding;
the healthy gate allows none, so 24 of 30 healthy runs passed it. The last round overlapped another
heavy job on the host, which the per-run Windows CPU samples record.

Details for the condition-variable scenarios `run_demo.sh condvar` and `condvar-ok`:

| Scenario | Late jobs | Diagnosis over all snapshots |
|---|---|---|
| `condvar`: planner at prio 60 waits on a condvar for a worker at prio 20, diagnostics job at 30 | 49 % in first run, 25.1 % in fresh clone | PRIORITY_INVERSION in 186 of 212 misses, or 88 %; fresh clone 198 of 212, or 93 %, "through a condition variable", culprit hog at 30, signaller path-worker |
| `condvar-ok`: worker at 60 | 1.9 % on a quiet host, 17 % with two other VMs running | no interference: SLOW_SERVER for worker's own time, RELEASE_LATENCY, and own execution |

Regression fixtures: `host/tests/data/qnx800-qemu/condvar*/`.

## 2. 8 vCPUs

Command: `qemu/stress.sh --cpus 8`.

The six original scenarios pinned to CPU 0, run with `bringup.sh --from boot` on an 8-vCPU VM:

| Scenario | Result |
|---|---|
| inversion | PASS: PRIORITY_INVERSION in 205/211 misses |
| hol | PASS: HEAD_OF_LINE_BLOCKING in 185/212 |
| preempt | PASS: PREEMPTION in 181/199 |
| pipeline | PASS: PRIORITY_INVERSION dominant |
| healthy | no interference blamed, 5.5 % misses across RELEASE_LATENCY, SLOW_SERVER, self execution and unclassified: the 2 % miss-rate gate fails |
| pipeline-ok | 1 of 15 analyzed misses blamed on PREEMPTION: the strict "no interference" gate fails |

With 8 vCPUs on this host, many control-loop jobs started late because the VM did not schedule
the vCPU in time. Deadline Doctor attributes those misses to RELEASE_LATENCY rather than to another
thread, which is the right answer; the gates in bringup.sh are tuned for 2 vCPUs.

Unpinned, with one diagnostics hog per vCPU, 8 hogs in all:

| Scenario | Late jobs | Dominant diagnosis |
|---|---|---|
| pipeline with mutex fault | 1,529 | RELEASE_LATENCY |
| pipeline-ok | 1,616 | RELEASE_LATENCY in 247 of 358 misses, with no priority inversion blamed |

The fault no longer dominates here. With 8 CPUs and nothing pinned, the scheduler usually finds a
CPU for the lock holder, so the mutex inversion disappears, and in Run 1 both variants miss at a
similar rate for the same platform reason. The tool reports release latency rather than blaming priority inversion. See [results/8vcpu-stress-run1.md](results/8vcpu-stress-run1.md) and [results/8vcpu-stress-run2.md](results/8vcpu-stress-run2.md).

## 3. 30-minute run

Command: `qemu/stress.sh --cpus 8 --minutes 30`.

Faulty pipeline, unpinned, 8 hogs, cooldown 5 s, 8 vCPUs, 30 minutes:

| Metric | Value |
|---|---|
| control-loop jobs | 1,799,990 |
| late jobs | 134,858, or 7.49 % |
| snapshots written by ddocd | 288, plus 12,761 triggers suppressed by the cooldown |
| failed snapshots | 0 |
| ddocd memory via pidin, sampled every 30 to 60 s | 432 KB data, 768 KB stack: unchanged from minute 1 to minute 30 |
| /data usage | stable at ~61 % while ddocd keeps the newest 20 snapshots |
| snapshots analyzed on the host | 180 sampled by the host loop, 0 unreadable |
| misses analyzed | 9,046: RELEASE_LATENCY 45 %, SLOW_SERVER 17 %, UNCLASSIFIED 14 %, SYNC_CONTENTION 10 %, PREEMPTION 9 %, plus smaller shares of own execution, priority inversion, and interrupt load |

A second 30-minute run used the same setup with the latency-window ring in ddocd and the
split-wait and platform-latency fixes in the analyzer. Logs are in
[results/8vcpu-stress-run1.md](results/8vcpu-stress-run1.md) and
[results/8vcpu-stress-run2.md](results/8vcpu-stress-run2.md).

| Metric | Run 1 | Run 2 |
|---|---|---|
| jobs / late | 1,799,990 / 7.49 % | 1,799,990 / 8.15 % |
| snapshots written / failed | 288 / 0 | 322 / 0 |
| ddocd memory data | 432 KB, flat | 456 KB, flat for the fixed 32-window ring |
| misses analyzed | 9,046 | 9,047 |
| platform RELEASE_LATENCY | 45 % | 63 % |
| PREEMPTION | 9.2 % | 0.2 % |
| PRIORITY_INVERSION | 0.5 % | 0.1 % |
| UNCLASSIFIED / SYNC_CONTENTION | 14 % / 10 % | 14 % / 13 % |

PREEMPTION dropped because of the platform-latency fix. On 8 busy vCPUs the late task was often
READY while only lower-priority threads ran, because the VM had not scheduled its vCPU, and run 1
called that preemption. Fuzzing was also re-run on the current code: 3,000 more cases, 0 crashes.

UNCLASSIFIED and SYNC_CONTENTION are higher than on 2 vCPUs. An 8 MB ring split over 8 busy CPUs
covers a shorter time, so more jobs start before the snapshot does, which is exactly what
UNCLASSIFIED reports. Some mutex waits also end with a wake-up on another CPU where the waker is
not visible; those are reported as SYNC_CONTENTION rather than guessed.

## 4. Fuzzing

Tool: `host/tools/fuzz_trace.py`.

The fuzzer feeds damaged copies of the real QNX 8.0 fixtures through parsing, the model and the
analysis, then into the text, HTML, Perfetto and JSON outputs and the live-mode card:

| Campaign | Cases | Result |
|---|---|---|
| first 120 cases | 120 | 10 crashes, 4 distinct bugs, listed below |
| after the fixes | 600 + 3,000 | 0 crashes, 0 hangs; 282 clean user-facing errors; max 1.7 s per case |
| binary `.kev` with truncation, bit flips, holes and header damage via traceprinter | 150 | 0 crashes, 0 hangs; 68 analyzed, 82 rejected cleanly by traceprinter |

Bugs found and fixed, each with a regression test in `host/tests/test_robustness.py`:

1. A sidecar whose `trigger` is not an object raised `AttributeError` in the analyzer.
2. A sidecar whose `deadlines` is not a list raised `TypeError`.
3. `TRACE_CYCLES_PER_SEC:: 0` in a header raised `ZeroDivisionError` while converting timestamps.
4. All jobs with 0 µs latency raised `ZeroDivisionError` in the HTML latency chart.

Bugs 1 and 2 are fixed by `snapshot.normalize_sidecar()`, which drops any field whose type is not
what ddocd writes.

## 5. Live mode latency

Command: `ddoc live`.

This is the time from a miss to its root-cause card on the dashboard, measured per snapshot from
the trigger's target timestamp. That timestamp is `end_cycles`, mapped to host time with the
`now_cycles` in each status sample:

| Setup | Median | Range | n |
|---|---|---|---|
| first run: 8 MB ring, files on /mnt/c, host loaded by two other VMs | 1.93 s | 1.83-2.25 s | 16 |
| `qemu/live_demo.sh`: 2 MB ring, files on the Linux filesystem, card published before the reports | 1.20 s | 1.11-1.47 s | 36 |
| final recording with the redesigned dashboard in `docs/results/live-latency-20261124.txt` | 1.21 s | 1.09-1.45 s | 37 |

The final run had three 30-second phases, builds 1.4, 1.5 with the mutex fault, and 1.5.1 with
the fix. Every fault-phase snapshot was diagnosed PRIORITY_INVERSION, 12 of 12. The card is
published before the HTML and Perfetto files are written, which takes ~0.37 s more.

## 6. Mutex owner cross-check

QNX 8.0 wide-mode traces record the owner of a contended mutex in the `SYNC_MUTEX_LOCK` owner
field. Bit 31 flags waiters, bits 16 to 30 hold the low 15 bits of the owner's pid and bits 0 to
15 hold its tid. Deadline Doctor infers the owner from the thread whose unlock made the waiter
ready, then checks that against the field. In the committed pipeline snapshot,
`host/tests/data/qnx800-qemu/pipeline`, the two agree in 18 of 18 blamed mutex waits and the
report says "mutex owner confirmed by the kernel trace". Across the eight committed fixtures,
all 5,619 `SYNC_MUTEX_UNLOCK` owner values decode to the thread making the call.
`host/tests/test_mutex_owner.py` pins these counts.
