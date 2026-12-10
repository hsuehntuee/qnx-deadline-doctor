# Stress run `20261124-171726-smp8`

```
CPU:X86_64 Release:8.0.0  FreeMem:840MB/1023MB BootTime:Nov 24 09:17:26 UTC 2026
Processes: 23, Threads: 197
Processor1: 721582 Intel 686 F6M186S2 2995MHz FPU 
Processor2: 721582 Intel 686 F6M186S2 2995MHz FPU
```

## 2. Unpinned (nothing pinned, one diagnostics hog per vCPU)

- **pipeline-ok**: `RESULT scenario=pipeline-ok misses=964 new_snapshots=8 ring=recording`; expect absent interference: FAIL (347 miss(es); top findings: RELEASE_LATENCY x202, SELF_EXECUTION x65, SLOW_SERVER x73, SYNC_CONTENTION x2, UNCLASSIFIED x5)
- **pipeline**: `RESULT scenario=pipeline misses=4417 new_snapshots=8 ring=recording`; expect PRIORITY_INVERSION: FAIL (RELEASE_LATENCY; 8 snapshot(s))

## 3. Long run

- target: `RESULT scenario=pipeline misses=146651 new_snapshots=20 ring=recording`
- control loop: 1799990 jobs, 146651 misses (8.15%)
- snapshots analyzed: 184 (unreadable/failed: 0); misses analyzed: 9047

| top finding | misses | share |
|---|---|---|
| RELEASE_LATENCY | 5707 | 63.1% |
| UNCLASSIFIED | 1241 | 13.7% |
| SYNC_CONTENTION | 1154 | 12.8% |
| SLOW_SERVER | 850 | 9.4% |
| SELF_EXECUTION | 60 | 0.7% |
| PREEMPTION | 16 | 0.2% |
| PRIORITY_INVERSION | 11 | 0.1% |
| INTERRUPT_LOAD | 8 | 0.1% |

| dominant cause of a snapshot | snapshots |
|---|---|
| RELEASE_LATENCY | 182 |
| UNCLASSIFIED | 1 |
| SYNC_CONTENTION | 1 |

Top culprits: ? (5707), av_control (1096), av_fusion/fusion-worker (931), av_actuator (45), hog (11)

### ddocd over time

| t (s) | ring | snapshots | triggers | dropped | failed | misses (task) | ddocd/tracelogger mem lines |
|---|---|---|---|---|---|---|---|
| 30 | recording | 6 | 6 | 258 | 0 | 2712 | `3158018   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  456K    512K/768K / 3158018   2 data/home` |
| 108 | recording | 20 | 20 | 933 | 0 | 9161 | `3158018   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  456K    512K/768K / 3158018   2 data/home` |
| 274 | recording | 50 | 50 | 2421 | 0 | 28266 | `3158018   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  456K    512K/768K / 3158018   2 data/home` |
| 483 | recording | 87 | 87 | 4174 | 0 | 45901 | `3158018   1 data/home/root/ddoc/ddocd     40r RECEIVE                   1040K  456K    512K/768K / 3158018   2 data/home` |
| 681 | recording | 123 | 123 | 5742 | 0 | 60194 | `3158018   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  456K    512K/768K / 3158018   2 data/home` |
| 876 | recording | 158 | 158 | 7316 | 0 | 71031 | `3158018   1 data/home/root/ddoc/ddocd     40r RECEIVE                   1040K  456K    512K/768K / 3158018   2 data/home` |
| 1077 | recording | 194 | 194 | 8973 | 0 | 84081 | `3158018   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  456K    512K/768K / 3158018   2 data/home` |
| 1281 | recording | 231 | 231 | 10719 | 0 | 101196 | `3158018   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  456K    512K/768K / 3158018   2 data/home` |
| 1338 | recording | 242 | 242 | 11247 | 0 | 108553 | `3158018   1 data/home/root/ddoc/ddocd     40r RECEIVE                   1040K  456K    512K/768K / 3158018   2 data/home` |
| 1560 | recording | 282 | 282 | 13238 | 0 | 133278 | `3158018   1 data/home/root/ddoc/ddocd     10r RECEIVE                   1040K  456K    512K/768K / 3158018   2 data/home` |
| 1779 | starting | 322 | 322 | 14954 | 0 | 145452 | `3158018   1 data/home/root/ddoc/ddocd     40r RECEIVE                   1040K  456K    512K/768K / 3158018   2 data/home` |
