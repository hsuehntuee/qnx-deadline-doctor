/*
 * libddoc - client side of Deadline Doctor (QNX 8.0).
 *
 * Design notes
 * ------------
 * - Timing uses ClockCycles(): the free-running cycle counter the kernel also
 *   uses to timestamp trace events, so our elapsed_us and the host's trace
 *   timeline agree.  The rate comes from the system page
 *   (SYSPAGE_ENTRY(qtime)->cycles_per_sec).  On x86_64 this is the TSC; the
 *   demo pins measured threads to one CPU so begin/end are read on the same
 *   core.
 *
 * - Every job emits TraceEvent(_NTO_TRACE_INSERTSUSEREVENT) markers.  Inserting
 *   user events needs no special ability (PROCMGR_AID_TRACE is only needed to
 *   *control* tracing), so ordinary unprivileged RT tasks can be instrumented.
 *
 * - Statistics are accumulated lock-free with C11 atomics on the measuring
 *   thread and drained by a low-priority reporter thread that sends
 *   DCMD_DDOC_REPORT.  devctl() is a synchronous QNX message: if the hot path
 *   sent it, the control loop would block (briefly) on ddocd.  Moving it to a
 *   separate thread keeps the measured job free of IPC except for the miss
 *   notification, which happens after the job has been timed.
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include <devctl.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>
#include <sys/trace.h>

#include "ddoc/ddoc.h"
#include "ddoc/ddoc_proto.h"

/* The event codes must be valid user-event codes.
 * On QNX 8.0.0 _NTO_TRACE_USERFIRST/_NTO_TRACE_USERLAST are macros, so this
 * check runs (if a future SDP makes them enum constants it is skipped). */
#if defined(_NTO_TRACE_USERFIRST) && defined(_NTO_TRACE_USERLAST)
_Static_assert(DDOC_EV_CYCLE_BEGIN >= _NTO_TRACE_USERFIRST &&
               DDOC_EV_REGISTER    <= _NTO_TRACE_USERLAST,
               "DDOC_EV_* outside the user trace event range");
#endif

#ifndef O_CLOEXEC
#define O_CLOEXEC 0
#endif

/* Ids handed out without ddocd: high bit pattern + pid + slot, so they do not
 * collide with ddocd ids (which count up from 1) and rarely with each other. */
#define DDOC_LOCAL_ID(pid, slot) \
    ((int32_t)(0x40000000u | (((uint32_t)(pid) & 0xFFFFu) << 8) | ((uint32_t)(slot) & 0xFFu)))

#define DDOC_REREGISTER_MS 1000u   /* re-emit REGISTER strings into the trace */

struct ddoc_slot {
    _Atomic int       used;        /* published with release after init      */
    int32_t           gid;         /* global id written into trace events    */
    uint32_t          budget_us;
    int32_t           tid;
    char              name[DDOC_NAME_MAX];

    /* owned by the measuring thread */
    uint64_t          begin;       /* ClockCycles() at cycle_begin, 0 = none */
    uint64_t          last_miss_sent;

    /* deltas, drained (exchanged with 0) by the reporter thread */
    _Atomic uint32_t  d_cycles;
    _Atomic uint32_t  d_misses;
    _Atomic uint32_t  d_max_us;
    _Atomic uint32_t  d_hist[DDOC_HIST_BUCKETS];

    /* cumulative, written by measuring thread, read by anybody */
    _Atomic uint64_t  t_cycles;
    _Atomic uint64_t  t_misses;
    _Atomic uint32_t  t_max_us;
    _Atomic uint32_t  last_us;
};

static struct {
    pthread_mutex_t  lock;
    pthread_cond_t   cond;           /* reporter wakeup / shutdown */
    int              initialized;
    int              fd;             /* /dev/ddoc, or -1 (degraded) */
    int              trace_enabled;
    int              quiet;
    uint64_t         cps;            /* ClockCycles() per second */
    uint32_t         report_ms;
    uint64_t         miss_min_cycles;
    int              reporter_prio;
    int              pulse_prio;      /* priority of miss pulses (ddocd handles them at it) */
    pthread_t        reporter;
    int              reporter_running;
    int              stop;
    _Atomic int      nslots;
    struct ddoc_slot slots[DDOC_MAX_LOCAL];
} g = {
    .lock = PTHREAD_MUTEX_INITIALIZER,
    .fd   = -1,
};

/* ------------------------------------------------------------------------ */

static void dlog(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void dlog(const char *fmt, ...)
{
    if (g.quiet) {
        return;
    }
    va_list ap;
    va_start(ap, fmt);
    fputs("libddoc: ", stderr);
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    va_end(ap);
}

static uint32_t env_u32(const char *name, uint32_t def, uint32_t min, uint32_t max)
{
    const char *s = getenv(name);
    if (s == NULL || *s == '\0') {
        return def;
    }
    char *end;
    errno = 0;
    unsigned long v = strtoul(s, &end, 0);
    if (errno != 0 || *end != '\0' || v < min || v > max) {
        dlog("ignoring invalid %s=%s", name, s);
        return def;
    }
    return (uint32_t)v;
}

/* cycles -> microseconds without 64-bit overflow for any realistic delta */
static inline uint32_t cyc_to_us(uint64_t d)
{
    const uint64_t cps = g.cps;
    uint64_t us = (d / cps) * 1000000ull + ((d % cps) * 1000000ull) / cps;
    return us > UINT32_MAX ? UINT32_MAX : (uint32_t)us;
}

/* log2 histogram bucket: k such that us in [2^k, 2^(k+1)); 0 and 1 -> 0 */
static inline unsigned hist_bucket(uint32_t us)
{
    if (us < 2u) {
        return 0;
    }
    unsigned k = 31u - (unsigned)__builtin_clz(us);
    return k >= DDOC_HIST_BUCKETS ? DDOC_HIST_BUCKETS - 1 : k;
}

static inline void atomic_max_u32(_Atomic uint32_t *a, uint32_t v)
{
    uint32_t cur = atomic_load_explicit(a, memory_order_relaxed);
    while (v > cur &&
           !atomic_compare_exchange_weak_explicit(a, &cur, v,
                                                  memory_order_relaxed,
                                                  memory_order_relaxed)) {
        /* cur reloaded by the failed CAS */
    }
}

static inline struct ddoc_slot *slot_get(int h)
{
    if (h < 0 || h >= DDOC_MAX_LOCAL) {
        return NULL;
    }
    struct ddoc_slot *s = &g.slots[h];
    return atomic_load_explicit(&s->used, memory_order_acquire) ? s : NULL;
}

static void emit_register(const struct ddoc_slot *s)
{
    if (!g.trace_enabled) {
        return;
    }
    char buf[128];
    snprintf(buf, sizeof buf, "id=%" PRId32 " name=%s budget_us=%" PRIu32
             " pid=%d tid=%" PRId32,
             s->gid, s->name, s->budget_us, (int)getpid(), s->tid);
    (void)TraceEvent(_NTO_TRACE_INSERTUSRSTREVENT, DDOC_EV_REGISTER, buf);
}

/* ------------------------------------------------------------------------ */
/* Reporter thread                                                           */
/* ------------------------------------------------------------------------ */

static void send_reports(void)
{
    const int fd = g.fd;
    const int n = atomic_load_explicit(&g.nslots, memory_order_acquire);

    for (int h = 0; h < n; h++) {
        struct ddoc_slot *s = slot_get(h);
        if (s == NULL) {
            continue;
        }
        struct ddoc_report r;
        memset(&r, 0, sizeof r);
        r.id      = s->gid;
        r.cycles  = atomic_exchange_explicit(&s->d_cycles, 0, memory_order_relaxed);
        r.misses  = atomic_exchange_explicit(&s->d_misses, 0, memory_order_relaxed);
        r.max_us  = atomic_exchange_explicit(&s->d_max_us, 0, memory_order_relaxed);
        r.last_us = atomic_load_explicit(&s->last_us, memory_order_relaxed);
        for (unsigned k = 0; k < DDOC_HIST_BUCKETS; k++) {
            r.hist[k] = atomic_exchange_explicit(&s->d_hist[k], 0, memory_order_relaxed);
        }
        /*
         * Counters are drained one by one while the RT thread may be adding,
         * so a single report can be off by one job between cycles and hist;
         * the next report carries the remainder.  Totals stay exact.
         */
        if (fd < 0 || (r.cycles == 0 && r.misses == 0)) {
            continue;
        }
        int rc = devctl(fd, DCMD_DDOC_REPORT, &r, sizeof r, NULL);
        if (rc != EOK) {
            dlog("REPORT for id %" PRId32 " failed: %s", r.id, strerror(rc));
        }
    }
}

static void *reporter_main(void *arg)
{
    (void)arg;
    (void)pthread_setname_np(pthread_self(), "ddoc-reporter");

    struct timespec next;
    clock_gettime(CLOCK_MONOTONIC, &next);
    uint64_t last_rereg_ms = 0, now_ms = 0;

    pthread_mutex_lock(&g.lock);
    while (!g.stop) {
        next.tv_nsec += (long)g.report_ms * 1000000L;
        while (next.tv_nsec >= 1000000000L) {
            next.tv_nsec -= 1000000000L;
            next.tv_sec++;
        }
        int rc = 0;
        while (!g.stop && rc != ETIMEDOUT) {
            rc = pthread_cond_timedwait(&g.cond, &g.lock, &next);
        }
        if (g.stop) {
            break;
        }
        pthread_mutex_unlock(&g.lock);

        send_reports();

        /* Periodically re-emit REGISTER strings so that any ring-buffer
         * capture (ddocd's or a manual tracelogger run) contains the
         * id -> name mapping within its window. */
        now_ms += g.report_ms;
        if (now_ms - last_rereg_ms >= DDOC_REREGISTER_MS) {
            last_rereg_ms = now_ms;
            const int n = atomic_load_explicit(&g.nslots, memory_order_acquire);
            for (int h = 0; h < n; h++) {
                struct ddoc_slot *s = slot_get(h);
                if (s != NULL) {
                    emit_register(s);
                }
            }
        }
        pthread_mutex_lock(&g.lock);

        /* if we fell behind (suspended, debugger...), resync */
        struct timespec now;
        clock_gettime(CLOCK_MONOTONIC, &now);
        if (now.tv_sec > next.tv_sec + 1) {
            next = now;
        }
    }
    pthread_mutex_unlock(&g.lock);
    return NULL;
}

static int start_reporter(void)
{
    pthread_attr_t attr;
    struct sched_param sp;
    sigset_t all, old;
    int rc;

    pthread_attr_init(&attr);
    /*
     * Explicit scheduling: the reporter must not inherit the RT priority of
     * whichever thread called ddoc_init().  Its devctl() to ddocd then runs
     * at this (low) priority on the server side too, thanks to priority
     * inheritance over message passing.
     */
    pthread_attr_setinheritsched(&attr, PTHREAD_EXPLICIT_SCHED);
    pthread_attr_setschedpolicy(&attr, SCHED_RR);
    memset(&sp, 0, sizeof sp);
    sp.sched_priority = g.reporter_prio;
    pthread_attr_setschedparam(&attr, &sp);

    /* The reporter must never swallow SIGINT/SIGTERM meant for the app. */
    sigfillset(&all);
    pthread_sigmask(SIG_BLOCK, &all, &old);
    rc = pthread_create(&g.reporter, &attr, reporter_main, NULL);
    if (rc != EOK) {
        /* e.g. EPERM for the requested priority: fall back to defaults */
        rc = pthread_create(&g.reporter, NULL, reporter_main, NULL);
    }
    pthread_sigmask(SIG_SETMASK, &old, NULL);
    pthread_attr_destroy(&attr);

    if (rc != EOK) {
        dlog("cannot start reporter thread: %s", strerror(rc));
        return -1;
    }
    g.reporter_running = 1;
    return 0;
}

/* ------------------------------------------------------------------------ */
/* Public API                                                                */
/* ------------------------------------------------------------------------ */

int ddoc_init(void)
{
    pthread_mutex_lock(&g.lock);
    if (g.initialized) {
        pthread_mutex_unlock(&g.lock);
        return 0;
    }

    g.quiet = getenv("DDOC_QUIET") != NULL;
    g.cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    if (g.cps == 0) {
        pthread_mutex_unlock(&g.lock);
        errno = ENOTSUP;
        return -1;
    }

    pthread_condattr_t ca;
    pthread_condattr_init(&ca);
    pthread_condattr_setclock(&ca, CLOCK_MONOTONIC);
    pthread_cond_init(&g.cond, &ca);
    pthread_condattr_destroy(&ca);

    const char *nt = getenv("DDOC_NO_TRACE");
    g.trace_enabled = !(nt != NULL && strcmp(nt, "1") == 0);
    g.report_ms     = env_u32("DDOC_REPORT_MS", 250, 10, 60000);
    g.reporter_prio = (int)env_u32("DDOC_REPORTER_PRIO", 10, 1, 255);
    g.pulse_prio    = (int)env_u32("DDOC_PULSE_PRIO", 40, 1, 255);
    uint32_t miss_ms = env_u32("DDOC_MISS_MIN_MS", 100, 0, 600000);
    g.miss_min_cycles = (g.cps / 1000u) * miss_ms;

    const char *path = getenv("DDOC_PATH");
    if (path == NULL || *path == '\0') {
        path = DDOC_DEFAULT_PATH;
    }
    g.fd = open(path, O_RDONLY | O_CLOEXEC);
    if (g.fd < 0) {
        dlog("%s unavailable (%s): trace-only mode", path, strerror(errno));
    }

    g.stop = 0;
    (void)start_reporter();   /* degraded mode still re-emits REGISTER events */
    g.initialized = 1;
    pthread_mutex_unlock(&g.lock);
    return 0;
}

int ddoc_connected(void)
{
    return g.fd >= 0;
}

int ddoc_register(const char *name, uint32_t budget_us)
{
    if (name == NULL || *name == '\0' || budget_us == 0) {
        errno = EINVAL;
        return -1;
    }
    if (ddoc_init() != 0) {
        return -1;
    }

    pthread_mutex_lock(&g.lock);
    int h = atomic_load_explicit(&g.nslots, memory_order_relaxed);
    if (h >= DDOC_MAX_LOCAL) {
        pthread_mutex_unlock(&g.lock);
        errno = ENOSPC;
        return -1;
    }
    struct ddoc_slot *s = &g.slots[h];
    /* Slot is unpublished (used == 0): plain writes are fine here. */
    snprintf(s->name, sizeof s->name, "%s", name);
    s->budget_us = budget_us;
    /* On QNX a pthread_t *is* the kernel thread id within the process. */
    s->tid = (int32_t)pthread_self();
    s->begin = 0;
    s->last_miss_sent = 0;
    s->gid = DDOC_LOCAL_ID(getpid(), h);

    if (g.fd >= 0) {
        struct ddoc_reg reg;
        memset(&reg, 0, sizeof reg);
        memcpy(reg.name, s->name, sizeof reg.name);
        reg.budget_us = budget_us;
        reg.tid = s->tid;
        int id = -1;
        /* ddocd returns the id both in dev_info (ret_val) and in the buffer */
        int rc = devctl(g.fd, DCMD_DDOC_REGISTER, &reg, sizeof reg, &id);
        if (rc == EOK && id > 0) {
            s->gid = id;
        } else {
            dlog("REGISTER '%s' failed (%s): using local id",
                 s->name, rc != EOK ? strerror(rc) : "bad id");
        }
    }

    emit_register(s);
    atomic_store_explicit(&s->used, 1, memory_order_release);
    atomic_store_explicit(&g.nslots, h + 1, memory_order_release);
    pthread_mutex_unlock(&g.lock);
    return h;
}

void ddoc_cycle_begin_at(int handle, uint64_t release_cycles)
{
    struct ddoc_slot *s = slot_get(handle);
    if (s == NULL) {
        return;
    }
    const uint64_t now = ClockCycles();
    if (release_cycles == 0 || release_cycles > now) {
        release_cycles = now;
    }
    if (g.trace_enabled) {
        const uint32_t lag_us = cyc_to_us(now - release_cycles);
        if (lag_us > 0) {
            /* the analyzer opens the job window lag_us before CYCLE_BEGIN */
            (void)TraceEvent(_NTO_TRACE_INSERTSUSEREVENT, DDOC_EV_RELEASE,
                             (int)s->gid, (int)lag_us);
        }
        (void)TraceEvent(_NTO_TRACE_INSERTSUSEREVENT, DDOC_EV_CYCLE_BEGIN,
                         (int)s->gid, (int)s->budget_us);
    }
    s->begin = release_cycles;
}

void ddoc_cycle_begin(int handle)
{
    ddoc_cycle_begin_at(handle, 0);
}

/* Miss path: a pulse first (never blocks the real-time thread); the devctl fallback
 * may block briefly, but only after the job is already over. */
static void notify_miss(struct ddoc_slot *s, uint32_t us, uint64_t end)
{
    if (g.fd < 0) {
        return;
    }
    if (s->last_miss_sent != 0 && end - s->last_miss_sent < g.miss_min_cycles) {
        return;   /* ddocd has a cooldown anyway; don't flood it */
    }
    s->last_miss_sent = end;

    /*
     * Pulse first: asynchronous, so the late real-time thread goes straight on to
     * its next job.  (A synchronous devctl here was measured at 244 us of ddocd
     * service time on QNX 8.0 under QEMU - enough to make the next job late too.)
     */
    if (s->gid > 0 && (uint32_t)s->gid <= DDOC_PULSE_ID_MAX &&
        MsgSendPulse(g.fd, g.pulse_prio, DDOC_PULSE_MISS, DDOC_PULSE_VALUE(s->gid, us)) == 0) {
        return;
    }
    struct ddoc_miss m;
    memset(&m, 0, sizeof m);
    m.id = s->gid;
    m.elapsed_us = us;
    m.budget_us = s->budget_us;
    m.tid = s->tid;
    m.end_cycles = end;
    (void)devctl(g.fd, DCMD_DDOC_MISS, &m, sizeof m, NULL);
}

int ddoc_cycle_end(int handle)
{
    const uint64_t end = ClockCycles();
    struct ddoc_slot *s = slot_get(handle);
    if (s == NULL || s->begin == 0) {
        return -1;
    }
    const uint32_t us = cyc_to_us(end - s->begin);
    s->begin = 0;
    const int missed = us > s->budget_us;

    if (g.trace_enabled) {
        (void)TraceEvent(_NTO_TRACE_INSERTSUSEREVENT,
                         missed ? DDOC_EV_MISS : DDOC_EV_CYCLE_END,
                         (int)s->gid, (int)us);
    }

    atomic_fetch_add_explicit(&s->d_cycles, 1, memory_order_relaxed);
    atomic_fetch_add_explicit(&s->d_hist[hist_bucket(us)], 1, memory_order_relaxed);
    atomic_max_u32(&s->d_max_us, us);
    atomic_store_explicit(&s->last_us, us, memory_order_relaxed);
    atomic_fetch_add_explicit(&s->t_cycles, 1, memory_order_relaxed);
    atomic_max_u32(&s->t_max_us, us);

    if (missed) {
        atomic_fetch_add_explicit(&s->d_misses, 1, memory_order_relaxed);
        atomic_fetch_add_explicit(&s->t_misses, 1, memory_order_relaxed);
        notify_miss(s, us, end);
    }
    return missed;
}

uint32_t ddoc_last_elapsed_us(int handle)
{
    struct ddoc_slot *s = slot_get(handle);
    return s ? atomic_load_explicit(&s->last_us, memory_order_relaxed) : 0;
}

int32_t ddoc_deadline_id(int handle)
{
    struct ddoc_slot *s = slot_get(handle);
    return s ? s->gid : -1;
}

int ddoc_get_totals(int handle, struct ddoc_totals *out)
{
    struct ddoc_slot *s = slot_get(handle);
    if (s == NULL || out == NULL) {
        errno = EINVAL;
        return -1;
    }
    out->cycles      = atomic_load_explicit(&s->t_cycles, memory_order_relaxed);
    out->misses      = atomic_load_explicit(&s->t_misses, memory_order_relaxed);
    out->max_us      = atomic_load_explicit(&s->t_max_us, memory_order_relaxed);
    out->last_us     = atomic_load_explicit(&s->last_us, memory_order_relaxed);
    out->deadline_id = s->gid;
    return 0;
}

void ddoc_flush(void)
{
    if (g.initialized) {
        send_reports();
    }
}

void ddoc_shutdown(void)
{
    pthread_mutex_lock(&g.lock);
    if (!g.initialized) {
        pthread_mutex_unlock(&g.lock);
        return;
    }
    g.stop = 1;
    pthread_cond_broadcast(&g.cond);
    int running = g.reporter_running;
    g.reporter_running = 0;
    pthread_mutex_unlock(&g.lock);

    if (running) {
        pthread_join(g.reporter, NULL);
    }
    send_reports();

    pthread_mutex_lock(&g.lock);
    if (g.fd >= 0) {
        close(g.fd);   /* ddocd marks our deadlines inactive on close */
        g.fd = -1;
    }
    pthread_mutex_unlock(&g.lock);
}
