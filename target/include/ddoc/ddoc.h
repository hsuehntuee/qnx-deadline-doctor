/*
 * ddoc.h - libddoc: instrument periodic real-time jobs for Deadline Doctor.
 *
 * Usage (from the thread that runs the periodic job):
 *
 *     ddoc_init();                                   // once per process
 *     int h = ddoc_register("ctrl_loop", 500);       // budget 500 us
 *     for (;;) {
 *         wait_for_period();
 *         ddoc_cycle_begin(h);
 *         do_the_job();
 *         if (ddoc_cycle_end(h) == 1) { ... late ... }
 *     }
 *
 * Hot-path cost (cycle_begin/cycle_end): one ClockCycles() read, one
 * TraceEvent() user-event kernel call and a handful of relaxed atomic adds.
 * No locks, no allocation, no blocking message passing.  Periodic statistics
 * are pushed to /dev/ddoc by a background reporter thread.  The only
 * synchronous message on the measured thread is the (rate-limited) MISS
 * notification, sent *after* the late job has already been measured.
 *
 * If /dev/ddoc (ddocd) is not running, libddoc degrades gracefully: it still
 * emits the trace user events, so a manual `tracelogger` capture can be
 * analysed by the host tool.
 *
 * Environment variables (read by ddoc_init()):
 *   DDOC_PATH          resource manager path              (default /dev/ddoc)
 *   DDOC_REPORT_MS     stats push period                  (default 250)
 *   DDOC_MISS_MIN_MS   min interval between MISS devctls  (default 100)
 *   DDOC_REPORTER_PRIO priority of the reporter thread    (default 10)
 *   DDOC_NO_TRACE=1    do not emit trace user events
 *   DDOC_QUIET=1       no diagnostics on stderr
 *
 * SPDX-License-Identifier: MIT
 */
#ifndef DDOC_H
#define DDOC_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Maximum number of deadlines one process can register. */
#define DDOC_MAX_LOCAL 16

/* Cumulative per-deadline totals as seen by this process. */
struct ddoc_totals {
    uint64_t cycles;
    uint64_t misses;
    uint32_t max_us;
    uint32_t last_us;
    int32_t  deadline_id;   /* global id (assigned by ddocd, or local fallback) */
};

/*
 * Initialise the library.  Safe to call more than once.
 * Returns 0 on success (connected or degraded), -1 on fatal error (errno set).
 */
int ddoc_init(void);

/* 1 if connected to ddocd, 0 if running in trace-only (degraded) mode. */
int ddoc_connected(void);

/*
 * Register a periodic deadline measured on the *calling* thread.
 * Returns a small non-negative handle for ddoc_cycle_begin/end, or -1
 * (errno: EINVAL, ENOSPC).  Calls ddoc_init() if needed.
 */
int ddoc_register(const char *name, uint32_t budget_us);

/* Mark the start of one job; the deadline is measured from now. */
void ddoc_cycle_begin(int handle);

/*
 * Mark the start of one job that was *released* at `release_cycles`
 * (a ClockCycles() value, e.g. when its periodic timer fired).  The deadline
 * is measured from the release, so time spent READY before the job got the
 * CPU (preemption, interrupt load) counts against it, as it does for a real
 * periodic task.  A release in the future is treated as "now".
 */
void ddoc_cycle_begin_at(int handle, uint64_t release_cycles);

/*
 * Mark the end of the job started by the last ddoc_cycle_begin().
 * Returns 1 if the job missed its budget, 0 if on time, -1 on bad handle or
 * missing begin.
 */
int ddoc_cycle_end(int handle);

/* Elapsed time of the last completed job, in microseconds. */
uint32_t ddoc_last_elapsed_us(int handle);

/* Global deadline id (as written into trace events) for a handle, or -1. */
int32_t ddoc_deadline_id(int handle);

/* Copy cumulative totals for a handle.  Returns 0 or -1. */
int ddoc_get_totals(int handle, struct ddoc_totals *out);

/* Push pending statistics to ddocd now (normally done by the reporter). */
void ddoc_flush(void);

/* Stop the reporter thread, flush, close /dev/ddoc. */
void ddoc_shutdown(void);

#ifdef __cplusplus
}
#endif

#endif /* DDOC_H */
