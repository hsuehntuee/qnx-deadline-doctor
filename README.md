# Deadline Doctor for QNX 8.0

[![tests](https://github.com/hsuehntuee/qnx-deadline-doctor/actions/workflows/tests.yml/badge.svg)](https://github.com/hsuehntuee/qnx-deadline-doctor/actions/workflows/tests.yml)
![license: MIT](https://img.shields.io/badge/license-MIT-blue)
![QNX SDP 8.0](https://img.shields.io/badge/QNX%20SDP-8.0-0077BB)

It tells you *why* you missed the deadline.

[Codelab](docs/codelab/priority-inversion-qnx8-qemu.md) · [QNX features](#qnx-features-it-relies-on) · [For judges](#for-judges)

Deadline Doctor runs on the QNX target as a resource manager and records the kernel trace all the
time. The first time a real-time task misses its deadline, the evidence is already captured.
About a second later Deadline Doctor names the cause, the thread to blame and the fix. Nothing
has to be reproduced and no trace has to be captured by hand.

![A faulty build is deployed, the dashboard names the priority inversion, the fix is deployed](docs/submission/media/hero-live.gif)

The three-minute demo video, running on QNX 8.0 in QEMU: https://youtu.be/0XY29g5UWXc

## Quick start

Try it without QNX. You need Python 3.10 or newer on Linux, macOS or Windows.

```sh
git clone https://github.com/hsuehntuee/qnx-deadline-doctor.git && cd qnx-deadline-doctor
python3 -m venv .venv && . .venv/bin/activate && pip install ./host
ddoc live --replay host/tests/data/qnx800-qemu/pipeline --loop
```

Then open http://127.0.0.1:8765. The dashboard replays real snapshots recorded on QNX 8.0.
On Ubuntu or Debian, install `python3-venv` first if `python3 -m venv` fails. On Windows,
activate the environment with `.venv\Scripts\activate`.

Run it on QNX 8.0 in QEMU. Install QNX SDP 8.0 into `~/qnx800` with the free QNX Everywhere
license; on Windows, install the Linux version inside WSL2. Then:

```sh
sudo apt install -y qemu-system-x86 make openssh-client python3 python3-venv
sudo usermod -aG kvm $USER     # then log in again
qemu/bringup.sh --stop         # build, boot, run and check all eight scenarios
qemu/live_demo.sh              # the live demo from the animation above
```

From a fresh clone, `bringup.sh` passes every stage in about three and a half minutes. It writes
`bringup-logs/latest/SUMMARY.md`, which says which stage failed and where its log is.
`qemu/bringup.sh --from <stage>` resumes from a stage, and `--dry-run` prints the commands.

Tested with QNX SDP 8.0.0, the x86_64 QEMU target built by `mkqnximage`, `qcc` with gcc 12.2 from the SDP,
QEMU 8.2 with KVM, and WSL2 Ubuntu 24.04 as the host. If the host has no network
bridge, `bringup.sh` boots the image with user-mode networking and reaches it by ssh on
`127.0.0.1:2222`.

## How it works

![Real-time app, kernel trace, flight recorder and snapshot on the QNX target; analyzer, dashboard, report and AI assistant on the host](docs/submission/media/architecture.png)

1. The real-time app marks its deadlines. It calls a small C library at the start of each job,
   passing the scheduled release timestamp, and calls it again when the job ends.
2. `ddocd`, a QNX resource manager, records all the time. It keeps the kernel trace of every thread
   in a ring buffer.
3. When a job runs late, `ddocd` saves the moments around it as a snapshot.
4. On the host, the analyzer rebuilds what every thread was doing and follows
   the chain the late task waited on: messages to servers, mutexes, condition variables and
   semaphores. It names the cause, such as priority inversion, preemption, head-of-line blocking,
   a slow server, interrupt load, platform latency or the task's own work.
5. The result appears on a live dashboard, in an HTML report and a Perfetto timeline, and through
   a server that lets an AI assistant investigate a snapshot with you.

An example from a small automated-driving pipeline: one changed line creates the world-model
mutex without priority inheritance, and 28% of the control jobs are late. Deadline Doctor reports
that the control loop waited for a mutex held by the fusion worker, which a lower-priority
diagnostics job kept off the CPU, and that the fix is `PTHREAD_PRIO_INHERIT`.

## Results

The table below was measured in one fresh-clone run on QNX SDP 8.0 in QEMU. Each scenario ran
a 1 kHz task for ten seconds with an 800 µs budget. In the three healthy scenarios, no analyzed
miss showed interference from other threads.

| Scenario | Fault | Jobs late | Misses given the right cause |
|---|---|---|---|
| Automated-driving pipeline | mutex without priority inheritance | 28% | 82% |
| Same pipeline, fixed | none | 0.9% | no interference |
| Worker signals a condition variable | worker below the waiting task | 25% | 93% |
| Sensor server | channel without priority inheritance | 27% | 91% |
| Shared server | long requests from a low-priority client | 29% | 96% |
| Control loop | higher-priority bursts | 9% | 92% |
| Healthy control loop | none | 0.4% | no interference |
| Condition variable, fixed | none | 0.9% | no interference |

The whole campaign was then repeated ten times on the same host, 80 scenario runs and nearly
800,000 jobs, with `qemu/repeat.sh`:

- All 50 fault runs named the expected cause. Pooled over every analyzed miss, the right cause
  was given for 95.8% of the mutex inversion, 95.9% of the shared server, 88.9% of the bursts,
  91.5% of the pipeline and 95.4% of the condition variable misses.
- In the healthy scenarios, 6 of 1,511 analyzed misses, or 0.4%, were blamed on another thread,
  each a single PREEMPTION finding. Their strict gate allows none, so 24 of the 30 healthy runs
  passed it.
- In the faulty pipeline, the kernel trace confirmed the inferred mutex owner in 825 of 830
  blamed waits and contradicted it in none.

The summary, every scenario log and the host load are in
[docs/results/repeat-10x](docs/results/repeat-10x/summary.txt).

Additional measurements from committed logs and regression tests:

- Across 37 snapshots in `docs/results/live-latency-20261124.txt`, a root-cause card reaches
  the dashboard a median 1.21 seconds after a miss, ranging from 1.09 to 1.45 seconds.
- On 8 vCPUs, two 30-minute runs completed without a single failed snapshot.
- 6,000 damaged text traces and 150 damaged `.kev` files were analyzed without a crash.
- `ddocd` runs under an enforced QNX security policy that lets it attach only `/dev/ddoc`.
- The mutex owner Deadline Doctor infers is confirmed by the kernel trace. In the committed
  `pipeline` snapshot, the `SYNC_MUTEX_LOCK` owner field names the same thread in 18 of 18
  blamed mutex waits.

Every number has its raw log in [docs/results](docs/results/README.md). Per-scenario detail is in
[docs/RESULTS.md](docs/RESULTS.md).

## For judges

| Criterion | Where to look |
|---|---|
| Technological Implementation | The resource manager in [resmgr.c](target/ddocd/resmgr.c), the flight recorder in [recorder.c](target/ddocd/recorder.c), the instrumentation library in [ddoc.c](target/lib/ddoc.c), the enforced security policy in [ddoc.policy](target/secpol/ddoc.policy), and the regression tests on real QNX 8.0 snapshots in [test_real_qnx800.py](host/tests/test_real_qnx800.py) |
| Design | The live dashboard in [dashboard.html](host/src/ddoc/dashboard.html) fed by [ddoc_stream.c](target/stream/ddoc_stream.c) and [live.py](host/src/ddoc/live.py). The [quick start](#quick-start) replays it without QNX. One command, [bringup.sh](qemu/bringup.sh), builds, boots and checks everything |
| Potential Impact | A fault that happens once in the field is diagnosed from that one occurrence. The recorder runs under an enforced security policy, shown in [secure-mode.txt](docs/results/secure-mode.txt), and survived two 30-minute runs, shown in [docs/RESULTS.md](docs/RESULTS.md) |
| Innovation & AI Creativity | Blame chains through messages, mutexes, condition variables and semaphores in [analyzer.py](host/src/ddoc/analyzer.py), deadlines counted from each job's release in [ddoc.c](target/lib/ddoc.c), and an AI assistant that investigates a snapshot through [mcp_server.py](host/src/ddoc/mcp_server.py), with a real session in [mcp-session-transcript.md](docs/submission/media/mcp-session-transcript.md) |

## QNX features it relies on

- `ddocd` is a resource manager. It attaches `/dev/ddoc` with `resmgr_attach()`. Reading the
  path returns status as JSON, and `devctl()` registers deadlines.
- The real-time task reports a miss with `MsgSendPulse()`, so it never blocks on the recorder.
- Recording uses `TraceEvent()` and `tracelogger` in ring mode. The analyzer reads the kernel's
  thread states, message-passing events, interrupt events and the `SYNC_MUTEX_LOCK` owner field.
- After attaching its path, `ddocd` calls `procmgr_ability()` to keep only the `trace`, `spawn`
  and connect abilities, locked. On an image built with `mkqnximage --secpol=secure`, the policy
  in `target/secpol/` refuses attaching another path, launching the recorder from a monitored task,
  and signalling other users' processes. The raw run is in `docs/results/secure-mode.txt`.

## Codelab

[Catch and fix a priority inversion on QNX 8.0 in QEMU](docs/codelab/priority-inversion-qnx8-qemu.md)
walks through finding a priority inversion in a kernel trace by hand, with the C sources in
`docs/codelab/src/`. Every step was run on QNX 8.0.

## Related work

- The QNX System Profiler shows the kernel trace, and finding a priority inversion in it is a
  [manual procedure](https://qnx.com/developers/docs/8.0/com.qnx.doc.ide.userguide/topic/detecting_priority_inversion.html).
  Deadline Doctor does it automatically, and its snapshots still open in the System Profiler.
- Percepio Tracealyzer does not list QNX among its supported systems.
- [rtla timerlat](https://docs.kernel.org/tools/rtla/rtla.html) breaks down scheduling latency into
  IRQ and thread components for its kernel probe thread on Linux. Deadline Doctor monitors QNX 8.0
  application tasks across servers, mutexes, condition variables and semaphores.

## Limits

- Tested in x86_64 QEMU. The `aarch64le` build compiles and has not been booted.
- Tracing every thread costs CPU time. Measure it on your own hardware.
- A condition variable or semaphore has no owner field in the trace, so for those the thread
  that woke the waiting task is the evidence.
- On many busy CPUs, more misses stay unclassified.

## License

MIT. See [LICENSE](LICENSE). Third-party notes: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
