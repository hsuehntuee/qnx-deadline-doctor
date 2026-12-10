# Stress run `20261124-153927-smp8`

```
CPU:X86_64 Release:8.0.0  FreeMem:835MB/1023MB BootTime:Nov 24 07:39:27 UTC 2026
Processes: 22, Threads: 198
Processor1: 721582 Intel 686 F6M186S2 3267MHz FPU 
Processor2: 721582 Intel 686 F6M186S2 3267MHz FPU
```

## 1. Suite (all six scenarios, actors pinned)

| stage / scenario | result | note |
|---|---|---|
| boot | PASS | target 127.0.0.1 port 2223 reachable over ssh |
| hello | PASS | hello from QNX 8.0.0 (2026/10/30-09:10:05EDT) on x86pc |
| deploy | PASS | to 127.0.0.1:ddoc |
| scenarios | FAIL | 2 scenario(s) off |
| calibrate | PASS | no FAIL items; check WARNs in calibrate.log |
| healthy | FAIL | RESULT scenario=healthy misses=546 new_snapshots=5 ring=recording; expect absent interference: PASS (25 miss(es); top findings: RELEASE_LATENCY x19, SELF_EXECUTION x2, SLOW_SERVER x3, UNCLASSIFIED x1) |
| inversion | PASS | RESULT scenario=inversion misses=3198 new_snapshots=5 ring=recording; expect PRIORITY_INVERSION: PASS (PRIORITY_INVERSION in 205/211 misses; trigger miss: RELEASE_LATENCY; 5 snapshot(s)) |
| hol | PASS | RESULT scenario=hol misses=2975 new_snapshots=5 ring=recording; expect HEAD_OF_LINE_BLOCKING: PASS (HEAD_OF_LINE_BLOCKING in 185/212 misses; trigger miss: RELEASE_LATENCY; 5 snapshot(s)) |
| preempt | PASS | RESULT scenario=preempt misses=791 new_snapshots=5 ring=recording; expect PREEMPTION: PASS (PREEMPTION in 181/199 misses; trigger miss: RELEASE_LATENCY; 5 snapshot(s)) |
| pipeline-ok | FAIL | RESULT scenario=pipeline-ok misses=101 new_snapshots=4 ring=recording; expect absent interference: FAIL (15 miss(es); top findings: PREEMPTION x1, RELEASE_LATENCY x2, SLOW_SERVER x12) |
| pipeline | PASS | RESULT scenario=pipeline misses=1004 new_snapshots=5 ring=recording; expect PRIORITY_INVERSION: PASS (PRIORITY_INVERSION; 5 snapshot(s)) |

## 2. Unpinned (nothing pinned, one diagnostics hog per vCPU)

- **pipeline-ok**: `RESULT scenario=pipeline-ok misses=1616 new_snapshots=8 ring=recording`; expect absent interference: FAIL (358 miss(es); top findings: RELEASE_LATENCY x247, SELF_EXECUTION x35, SLOW_SERVER x71, SYNC_CONTENTION x1, UNCLASSIFIED x4)
- **pipeline**: `RESULT scenario=pipeline misses=1529 new_snapshots=9 ring=recording`; expect PRIORITY_INVERSION: FAIL (RELEASE_LATENCY; 9 snapshot(s))

## 3. Long run

- target: `RESULT scenario=pipeline misses=134858 new_snapshots=20 ring=recording`
- control loop: 1799990 jobs, 134858 misses (7.49%)
- snapshots analyzed: 180 (unreadable/failed: 0); misses analyzed: 9046

| top finding | misses | share |
|---|---|---|
| RELEASE_LATENCY | 4045 | 44.7% |
| SLOW_SERVER | 1529 | 16.9% |
| UNCLASSIFIED | 1268 | 14.0% |
| SYNC_CONTENTION | 918 | 10.1% |
| PREEMPTION | 828 | 9.2% |
| SELF_EXECUTION | 406 | 4.5% |
| PRIORITY_INVERSION | 41 | 0.5% |
| INTERRUPT_LOAD | 11 | 0.1% |

| dominant cause of a snapshot | snapshots |
|---|---|
| RELEASE_LATENCY | 163 |
| SLOW_SERVER | 5 |
| PREEMPTION | 5 |
| UNCLASSIFIED | 4 |
| SYNC_CONTENTION | 3 |

Top culprits: ? (4045), av_fusion/fusion-worker (1843), av_control (1265), hog (265), idle (256)

### ddocd over time

| t (s) | ring | snapshots | triggers | dropped | failed | misses (task) | ddocd/tracelogger mem lines |
|---|---|---|---|---|---|---|---|
| 33 | recording | 6 | 6 | 242 | 0 | 2089 | `8122370   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  432K    512K/768K / 8122370   2 data/home` |
| 114 | capturing | 19 | 20 | 885 | 0 | 7995 | `8122370   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  432K    512K/768K / 8122370   2 data/home` |
| 277 | recording | 46 | 46 | 2059 | 0 | 16468 | `8122370   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  432K    512K/768K / 8122370   2 data/home` |
| 486 | recording | 81 | 81 | 3531 | 0 | 26524 | `8122370   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  432K    512K/768K / 8122370   2 data/home` |
| 715 | starting | 119 | 119 | 5270 | 0 | 43268 | `8122370   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  432K    512K/768K / 8122370   2 data/home` |
| 939 | starting | 156 | 156 | 6930 | 0 | 55976 | `8122370   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  432K    512K/768K / 8122370   2 data/home` |
| 1175 | capturing | 194 | 195 | 8695 | 0 | 70918 | `8122370   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  432K    512K/768K / 8122370   2 data/home` |
| 1442 | starting | 239 | 239 | 10529 | 0 | 82824 | `8122370   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  432K    512K/768K / 8122370   2 data/home` |
| 1744 | recording | 288 | 288 | 12761 | 0 | 119438 | `8122370   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  432K    512K/768K / 8122370   2 data/home` |
