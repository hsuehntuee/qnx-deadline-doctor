# SPDX-License-Identifier: MIT
"""Long-form explanations of each finding kind (used by ``explain_finding`` in the MCP server)."""

from __future__ import annotations

from .analyzer import FIX_HINTS

EXPLANATIONS: dict[str, dict[str, str]] = {
    "PREEMPTION": {
        "title": "Preemption by higher-priority work",
        "what": ("The real-time thread was READY (runnable) but another thread of equal or higher "
                 "priority held the CPU. On QNX the scheduler is strictly priority-preemptive per "
                 "CPU, so this is the scheduler doing exactly what the priorities asked for."),
        "how_detected": ("While the job's thread (or a server it waited on) was in the READY state, "
                         "the analyzer looks at which thread was RUNNING on that CPU. Time is blamed on "
                         "that thread when its priority is >= the job's priority."),
        "qnx_notes": ("`pidin` shows each thread's priority and scheduling policy. "
                      "ThreadCtl(_NTO_TCTL_RUNMASK) pins threads to CPUs; adaptive partitioning "
                      "(APS) can bound a group's CPU share."),
    },
    "PRIORITY_INVERSION": {
        "title": "Priority inversion through a dependency",
        "what": ("A thread the job depended on (a message-passing server, or a mutex owner) was "
                 "preempted by a thread whose priority is LOWER than the job's. The high-priority job "
                 "is therefore effectively running at the dependency's (low) priority."),
        "how_detected": ("The job's thread was REPLY- or SEND-blocked on a server, or blocked on a mutex "
                         "or semaphore (the owner is the thread whose unlock or post made it READY); "
                         "during that time the server or lock holder was READY while a thread with "
                         "priority below the job's ran. Extra evidence: the server or lock holder ran at "
                         "a priority below the client's, so priority inheritance did not happen."),
        "qnx_notes": ("QNX servers normally inherit the priority of the client whose message they "
                      "receive. ChannelCreate(_NTO_CHF_FIXED_PRIORITY) disables that. For mutexes, "
                      "QNX uses priority inheritance by default (PTHREAD_PRIO_INHERIT); "
                      "PTHREAD_PRIO_NONE or semaphores give no protection."),
    },
    "HEAD_OF_LINE_BLOCKING": {
        "title": "Head-of-line blocking on a busy server",
        "what": ("The job sent a message to a server that was still busy with another client's request, "
                 "so the job sat SEND-blocked in the channel's queue until that request finished."),
        "how_detected": ("The job's thread was SEND-blocked (message not yet received) while the server "
                         "held a received-but-unreplied message from a different client."),
        "qnx_notes": ("QNX queues send-blocked clients in priority order and boosts the server, but it "
                      "cannot abort the request in progress. Use a thread pool (thread_pool_create / "
                      "several threads in MsgReceive), a dedicated channel for real-time clients, or "
                      "split long operations into bounded chunks."),
    },
    "SYNC_CONTENTION": {
        "title": "Synchronisation contention",
        "what": "The job's thread was blocked on a mutex, semaphore, condition variable or join.",
        "how_detected": "Time spent in THMUTEX / THSEM / THCONDVAR / THJOIN states within the job window.",
        "qnx_notes": ("Time lands here when ddoc cannot name the thread that ended the wait "
                      "(a timeout, a release before the snapshot began, a chain too deep); otherwise "
                      "the waker is blamed as the mutex owner or semaphore/condvar poster. For a "
                      "mutex, wide-mode traces also record the owner in the KER_CALL "
                      "SYNC_MUTEX_LOCK owner field, and ddoc cross-checks the two."),
    },
    "INTERRUPT_LOAD": {
        "title": "Interrupt load",
        "what": "CPU time went to interrupt handlers while the job (or its server) needed the CPU.",
        "how_detected": "INT_ENTR / INT_EXIT intervals on the relevant CPU inside the job window.",
        "qnx_notes": ("Prefer InterruptAttachEvent + an interrupt service thread at a chosen priority "
                      "over long ISRs; check for interrupt storms with the INT classes in the trace."),
    },
    "SELF_EXECUTION": {
        "title": "The job's own execution exceeds the budget",
        "what": "Even without any interference, the job's own running time is larger than its budget.",
        "how_detected": "Sum of the job thread's RUNNING time (minus interrupts) in the job window > budget.",
        "qnx_notes": "Profile the job (e.g. with the QNX Momentics profiler) or revisit the budget.",
    },
    "SLOW_SERVER": {
        "title": "A server's own execution dominates",
        "what": ("The job waited (REPLY-blocked) while the server it called executed the request "
                 "itself, and that work alone used more than half of the job's budget."),
        "how_detected": ("Sum of the server's RUNNING time while serving the job, compared with the "
                         "server's median receive-to-reply time across the whole trace."),
        "qnx_notes": ("A request that takes several times the server's median, with nothing "
                      "preempting the server, means the CPU was lost outside QNX's view (common "
                      "under a hypervisor) or the request took a slow path."),
    },
    "RELEASE_LATENCY": {
        "title": "Late release (timer / interrupt latency)",
        "what": ("The job's nominal release time had passed but its wake-up (the timer pulse) had "
                 "not reached the thread yet."),
        "how_detected": ("libddoc logs the release lag (user event 904) for jobs started with "
                         "ddoc_cycle_begin_at(); the job window opens at the release, and time the "
                         "thread spends still blocked before it first runs is release latency."),
        "qnx_notes": ("Timers are rounded to the clock tick unless they are high-resolution "
                      "(TIMER_TOLERANCE below the tick). Interrupt latency of the platform adds "
                      "to it; virtual machines add a lot."),
    },
    "UNCLASSIFIED": {
        "title": "Unclassified overrun",
        "what": "The trace did not contain enough information to attribute the overrun to one cause.",
        "how_detected": "No category exceeded the reporting threshold.",
        "qnx_notes": "Trace THREAD, COMM, KER_CALL and INT classes in wide mode, and capture a longer window.",
    },
}

for _k, _v in EXPLANATIONS.items():
    _v["fix"] = FIX_HINTS[_k]
