# MCP session: investigating a deadline miss on QNX 8.0

Server: `ddoc` (MCP protocol 2025-11-25), started as `python -m ddoc mcp --snap-dir mcpsnaps2` over stdio.

## Tools the server offers

- `list_snapshots`: List deadline-miss snapshots (snap-N.kev/.txt with their JSON sidecars), newest first.
- `analyze_snapshot`: Root-cause analysis of a snapshot: verdict, deadline stats, per-miss findings and blame tree.
- `thread_timeline`: Scheduler state intervals for a thread ('pid:tid', pid, or name), times in ms from trace start.
- `ipc_transactions`: Reconstructed MsgSend/MsgReceive/MsgReply transactions, optionally for one thread and
        a time window (ms from trace start, e.g. a miss's t_begin_us/1000 .. t_end_us/1000).
- `explain_finding`: Explain a finding kind (e.g. PRIORITY_INVERSION) and how to fix it on QNX.

## 1. Which snapshots are there?

**→ `list_snapshots`** `{}`  (100 ms)

```json
[
  {
    "seq": 2,
    "trace": "snapshots/snap-2.txt.gz",
    "sidecar": "snapshots/snap-2.json",
    "trigger": {
      "kind": "miss",
      "deadline_id": 1,
      "name": "av_control",
      "pid": 6717468,
      "tid": 1,
      "elapsed_us": 2460,
      "budget_us": 800,
      "end_cycles": 1816082327978
    },
    "time": "2026-11-24T01:57:11.167Z"
  }
]
```

## 2. What happened?

**→ `analyze_snapshot`** `{"path": "snap-2.txt.gz", "include_blame_tree": false}`  (1848 ms)

```json
{
  "verdict": "av_control missed its deadline: 2452 us elapsed vs 800 us budget. Top cause: PRIORITY_INVERSION (2014 us, 82% of the job).",
  "trace": {
    "source": "snapshots/snap-2.txt.gz",
    "synthetic": null,
    "cpu_count": 2,
    "cycles_per_sec": 2981075459,
    "timestamp_bits": 64,
    "span_us": 1997837.663,
    "events": 82009,
    "threads": 132,
    "ipc_transactions": 2367,
    "lines_unparsed": 0
  },
  "deadlines": [
    {
      "id": 1,
      "name": "av_control",
      "budget_us": 800,
      "thread": "av_control[6717468:1]",
      "jobs": 1719,
      "misses": 213,
      "max_us": 4585.77,
      "mean_us": 443.151,
      "p99_us": 2670.193
    }
  ],
  "trigger_miss": {
    "name": "av_control",
    "thread": "av_control[6717468:1]",
    "priority": 60,
    "elapsed_us": 2451.817,
    "budget_us": 800,
    "findings": [
      {
        "kind": "PRIORITY_INVERSION",
        "confidence": "high",
        "blamed_us": 2014.025,
        "pct_of_elapsed": 82.1,
        "explanation": "av_control (prio 60) was blocked on a mutex held by av_fusion/fusion-worker, and the lock holder was preempted for 2014 us by hog (prio 30) - a thread of LOWER priority than av_control. Priority inversion through a mutex.",
        "fix_hint": "Let the server inherit its client's priority: do not create the channel with _NTO_CHF_FIXED_PRIORITY, or run the server above every thread that can preempt it. For mutexes keep priority inheritance enabled (PTHREAD_PRIO_INHERIT).",
        "culprits": [
          {
            "thread": "hog[6713371:1]",
            "priority": 30,
            "us": 2014.025
          }
        ],
        "evidence": [
          "
  ... (truncated)
```

## 3. What does that finding mean on QNX, and how is it fixed?

**→ `explain_finding`** `{"kind": "PRIORITY_INVERSION", "path": "snap-2.txt.gz"}`  (4 ms)

```json
{
  "kind": "PRIORITY_INVERSION",
  "title": "Priority inversion through a dependency",
  "what": "A thread the job depended on (a message-passing server, or a mutex owner) was preempted by a thread whose priority is LOWER than the job's. The high-priority job is therefore effectively running at the dependency's (low) priority.",
  "how_detected": "The job's thread was REPLY- or SEND-blocked on a server, or blocked on a mutex or semaphore (the owner is the thread whose unlock or post made it READY); during that time the server or lock holder was READY while a thread with priority below the job's ran. Extra evidence: the server or lock holder ran at a priority below the client's, so priority inheritance did not happen.",
  "qnx_notes": "QNX servers normally inherit the priority of the client whose message they receive. ChannelCreate(_NTO_CHF_FIXED_PRIORITY) disables that. For mutexes, QNX uses priority inheritance by default (PTHREAD_PRIO_INHERIT); PTHREAD_PRIO_NONE or semaphores give no protection.",
  "fix": "Let the server inherit its client's priority: do not create the channel with _NTO_CHF_FIXED_PRIORITY, or run the server above every thread that can preempt it. For mutexes keep priority inheritance enabled (PTHREAD_PRIO_INHERIT)."
}
```

## 4. Show me the message-passing round trips of the late task

**→ `ipc_transactions`** `{"path": "snap-2.txt.gz", "thread": "av_control", "start_ms": 1694.639, "end_ms": 1697.091, "limit": 4}`  (6 ms)

```json
[
  {
    "id": 2324,
    "client": [
      6717468,
      1
    ],
    "server": [
      6701081,
      1
    ],
    "server_pid": 6701081,
    "rcvid": 1,
    "coid": 1073741825,
    "t_send_us": 1697036.986,
    "t_receive_us": 1697037.949,
    "t_reply_us": 1697088.705,
    "send_blocked_us": 0.963,
    "service_us": 50.756,
    "complete": true,
    "client_label": "av_control[6717468:1]",
    "server_label": "av_actuator[6701081:1]"
  }
]
```

## 5. What were the threads it depended on doing during the late job?

**→ `thread_timeline`** `{"path": "snap-2.txt.gz", "thread": "av_fusion/fusion-worker", "start_ms": 1694.639, "end_ms": 1697.091, "limit": 12}`  (3 ms)

```json
{
  "window_ms": [
    1694.639,
    1697.091
  ],
  "threads": [
    {
      "thread": "av_fusion/fusion-worker[6688792:2]",
      "intervals": [
        {
          "start_ms": 1694.4359,
          "dur_us": 207.363,
          "state": "RUNNING",
          "priority": 20,
          "cpu": 0
        },
        {
          "start_ms": 1694.6433,
          "dur_us": 48.367,
          "state": "READY",
          "priority": 20,
          "cpu": 0
        },
        {
          "start_ms": 1694.6917,
          "dur_us": 190.367,
          "state": "RUNNING",
          "priority": 20,
          "cpu": 0
        },
        {
          "start_ms": 1694.882,
          "dur_us": 2048.21,
          "state": "READY",
          "priority": 20,
          "cpu": 0
        },
        {
          "start_ms": 1696.9302,
          "dur_us": 4.668,
          "state": "RUNNING",
          "priority": 20,
          "cpu": 0
        },
        {
          "start_ms": 1696.9349,
          "dur_us": 569.687,
          "state": "READY",
          "priority": 20,
          "cpu": 0
        }
      ],
      "truncated": false
    }
  ]
}
```

**→ `thread_timeline`** `{"path": "snap-2.txt.gz", "thread": "hog", "start_ms": 1694.639, "end_ms": 1697.091, "limit": 12}`  (3 ms)

```json
{
  "window_ms": [
    1694.639,
    1697.091
  ],
  "threads": [
    {
      "thread": "hog[6713371:1]",
      "intervals": [
        {
          "start_ms": 1691.9245,
          "dur_us": 2984.632,
          "state": "NANOSLEEP",
          "priority": 30,
          "cpu": 0
        },
        {
          "start_ms": 1694.9091,
          "dur_us": 6.849,
          "state": "READY",
          "priority": 30,
          "cpu": 0
        },
        {
          "start_ms": 1694.916,
          "dur_us": 2014.025,
          "state": "RUNNING",
          "priority": 30,
          "cpu": 0
        },
        {
          "start_ms": 1696.93,
          "dur_us": 2978.932,
          "state": "NANOSLEEP",
          "priority": 30,
          "cpu": 0
        }
      ],
      "truncated": false
    }
  ]
}
```

