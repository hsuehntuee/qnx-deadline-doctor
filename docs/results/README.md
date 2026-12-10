# Evidence: raw outputs behind every number

Every quantitative claim in `README.md`, the Devpost text, the video and the evidence
slide comes from one of these files (or from a test that recomputes it from a committed fixture).
All runs: QNX SDP 8.0 (8.0.0) x86_64 in QEMU 8.2 + KVM, WSL2 Ubuntu 24.04, Windows 11 laptop.

| Claim | File |
|---|---|
| Fresh clone → all stages and all eight scenarios PASS, time taken | `2vcpu-fresh-clone/SUMMARY.md`, `2vcpu-fresh-clone/timing.txt`, `commit.txt` |
| Per-scenario miss rates (`done: cycles=… misses=…`) and dominant cause over every snapshot (`expect …: PASS (KIND in X/Y misses)`) | `2vcpu-fresh-clone/scenario-*.log` |
| Hello on the target (QNX 8.0.0, CPUs, cycle rate, TraceEvent works) | `2vcpu-fresh-clone/hello.log` |
| Parser calibration: no FAIL on a real trace | `2vcpu-fresh-clone/calibrate.log` |
| Secure-mode secpol: eight scenarios under `ddocd_t` / `ddoc_task_t`, five escalations denied, ddocd's ability drop | `secure-mode.txt` |
| 30-minute runs on 8 vCPUs (jobs, snapshots, 0 failed, ddocd memory over time, causes) | `8vcpu-stress-run1.md`, `8vcpu-stress-run2.md` |
| Ten repeats of all eight scenarios: expected-cause share, healthy false blame, mutex owner cross-check, host load per run | `repeat-10x/summary.txt`, `repeat-10x/run-*/` |
| Live mode: miss → root-cause card latency, per snapshot | `live-latency-20261124.txt` |
| Fuzzing: damaged text traces (two campaigns), damaged `.kev` files | `fuzz-text-run1-summary.json`, `fuzz-text-run2-summary.json`, `fuzz-kev.txt` |

The regression fixtures in `host/tests/data/qnx800-qemu*/` are real snapshots from these runs'
predecessors; `host/tests/test_real_qnx800.py` checks the diagnosis of each on every CI run.
