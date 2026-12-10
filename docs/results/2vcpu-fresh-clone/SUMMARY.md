# Bring-up 20261125-012851

| stage | result | note |
|---|---|---|
| env | PASS | KVM ok |
| build | PASS | 0 warning(s), see build.log |
| image | PASS | ~/qnx800-images/ddoc-x86_64 |
| boot | PASS | target 127.0.0.1 port 2222 reachable over ssh |
| hello | PASS | hello from QNX 8.0.0 (2026/10/30-09:10:05EDT) on x86pc |
| deploy | PASS | to 127.0.0.1:ddoc |
| scenarios | PASS | healthy inversion hol preempt pipeline-ok pipeline condvar-ok condvar |
| calibrate | PASS | no FAIL items; check WARNs in calibrate.log |

| scenario | result | note |
|---|---|---|
| healthy | PASS | RESULT scenario=healthy misses=39 new_snapshots=4 ring=recording; expect absent interference: PASS (27 miss(es); top findings: RELEASE_LATENCY x20, SELF_EXECUTION x1, SLOW_SERVER x5, UNCLASSIFIED x1) |
| inversion | PASS | RESULT scenario=inversion misses=2733 new_snapshots=5 ring=recording; expect PRIORITY_INVERSION: PASS (PRIORITY_INVERSION in 193/211 misses; 5 snapshot(s)) |
| hol | PASS | RESULT scenario=hol misses=2916 new_snapshots=5 ring=recording; expect HEAD_OF_LINE_BLOCKING: PASS (HEAD_OF_LINE_BLOCKING in 206/214 misses; 5 snapshot(s)) |
| preempt | PASS | RESULT scenario=preempt misses=878 new_snapshots=5 ring=recording; expect PREEMPTION: PASS (PREEMPTION in 193/209 misses; 5 snapshot(s)) |
| pipeline-ok | PASS | RESULT scenario=pipeline-ok misses=91 new_snapshots=4 ring=recording; expect absent interference: PASS (65 miss(es); top findings: INTERRUPT_LOAD x4, RELEASE_LATENCY x16, SELF_EXECUTION x24, SLOW_SERVER x21) |
| pipeline | PASS | RESULT scenario=pipeline misses=2777 new_snapshots=5 ring=recording; expect PRIORITY_INVERSION: PASS (PRIORITY_INVERSION in 170/208 misses; 5 snapshot(s)) |
| condvar-ok | PASS | RESULT scenario=condvar-ok misses=91 new_snapshots=4 ring=recording; expect absent interference: PASS (41 miss(es); top findings: RELEASE_LATENCY x25, SELF_EXECUTION x9, SLOW_SERVER x7) |
| condvar | PASS | RESULT scenario=condvar misses=2505 new_snapshots=5 ring=recording; expect PRIORITY_INVERSION: PASS (PRIORITY_INVERSION in 198/212 misses; trigger miss: UNCLASSIFIED; 5 snapshot(s)) |

Logs: one file per stage in this directory. Snapshots, HTML and Perfetto files: snaps/<scenario>/.
Next steps per stage: docs/FIRST-RUN.md. Record findings in its Findings log.
