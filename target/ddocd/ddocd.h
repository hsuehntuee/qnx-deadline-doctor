/*
 * ddocd.h - internal interfaces of the Deadline Doctor daemon.
 *
 * Threads:
 *   main      - resource manager dispatch loop for /dev/ddoc (resmgr.c)
 *   recorder  - flight recorder: owns the tracelogger child (recorder.c)
 * Shared state (state.c) is protected by g_st.lock; the recorder sleeps on
 * g_st.cond and is woken by triggers / arm / disarm / shutdown.
 *
 * SPDX-License-Identifier: MIT
 */
#ifndef DDOCD_H
#define DDOCD_H

#include <limits.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <sys/types.h>
#include <time.h>

#include "ddoc/ddoc_proto.h"

#define DDOCD_MAX_DEADLINES   64
#define DDOCD_MAX_CMD         256      /* max bytes in one write() command */

enum ring_state {
    RING_DISARMED = 0,   /* not recording by request                        */
    RING_STARTING,       /* tracelogger spawned, tracing being configured   */
    RING_RECORDING,      /* ring buffer is live, triggers accepted          */
    RING_CAPTURING,      /* post-trigger window / flushing / renaming       */
    RING_ERROR,          /* could not record; retried after a back-off      */
};

#define DDOC_WINDOWS 32

struct ddoc_deadline {
    int       in_use;
    int       active;               /* registering client still has /dev/ddoc open */
    int32_t   id;
    char      name[DDOC_NAME_MAX];
    pid_t     pid;
    int32_t   tid;
    uint32_t  budget_us;
    uint64_t  cycles;
    uint64_t  misses;
    uint32_t  max_us;
    uint32_t  last_us;
    uint64_t  hist[DDOC_HIST_BUCKETS];
    uint64_t  miss_notifications;   /* DCMD_DDOC_MISS received */
    /* the last DDOC_WINDOWS reports (one per libddoc report period, 250 ms by default):
     * per-window worst latency for live charts.  win_seq counts reports ever received. */
    uint64_t  win_seq;
    struct { uint32_t max_us, cycles, misses; } win[DDOC_WINDOWS];
    const void *owner;              /* OCB that registered it (identity only) */
};

struct ddoc_trigger {
    char      kind[8];              /* "miss" | "manual" */
    int32_t   deadline_id;
    char      name[DDOC_NAME_MAX];
    pid_t     pid;
    int32_t   tid;
    uint32_t  elapsed_us;
    uint32_t  budget_us;
    uint64_t  end_cycles;
    struct timespec when;           /* CLOCK_REALTIME at trigger */
};

struct ddoc_config {
    const char *path;               /* /dev/ddoc */
    char        dir[PATH_MAX];      /* snapshot directory */
    const char *tracelogger;        /* tracelogger binary (PATH lookup if no '/') */
    unsigned    ring_mb;            /* ring buffer size */
    int         no_kercalls;        /* -K: drop kernel-call class (longer history) */
    unsigned    keep;               /* -k: keep the newest N snapshots (0 = all) */
    int         keep_abilities;     /* -a: do not drop abilities after setup */
    int         worker_prio;        /* recorder thread priority */
    int         start_disarmed;
    int         foreground;
    int         verbose;
};

struct ddoc_state {
    pthread_mutex_t lock;
    pthread_cond_t  cond;           /* CLOCK_MONOTONIC */

    struct ddoc_config cfg;
    unsigned  post_ms;              /* runtime-tunable (write "post_ms=") */
    unsigned  cooldown_ms;          /* runtime-tunable (write "cooldown_ms=") */

    int       armed;
    enum ring_state ring;
    volatile sig_atomic_t quit;

    int32_t   next_id;
    struct ddoc_deadline dl[DDOCD_MAX_DEADLINES];

    unsigned  snapshots;            /* completed snapshots this run */
    unsigned  next_seq;             /* next snapshot sequence number */
    uint64_t  triggers;             /* accepted */
    uint64_t  dropped_triggers;     /* rejected: cooldown / busy / disarmed */
    uint64_t  failed_snapshots;

    int       trigger_pending;
    struct ddoc_trigger trig;
    int       have_last_snapshot;
    struct timespec last_snapshot;  /* CLOCK_MONOTONIC, end of last capture */

    pid_t     logger_pid;           /* running tracelogger, or -1 */
    char      last_snapshot_file[64];
    char      last_error[160];

    uint64_t  cps;                  /* SYSPAGE cycles_per_sec */
    unsigned  ncpu;
};

extern struct ddoc_state g_st;

/* --- logging (ddocd.c) --- */
void dd_log(int verbose_only, const char *fmt, ...) __attribute__((format(printf, 2, 3)));

/* --- state.c (all functions lock g_st.lock internally) --- */
void     st_init(void);
int32_t  st_register(const struct ddoc_reg *reg, pid_t pid, int32_t tid, const void *owner);
int      st_report(const struct ddoc_report *rep, pid_t pid);
int      st_trigger(const char *kind, const struct ddoc_miss *m, pid_t pid);
int      st_fill_miss(struct ddoc_miss *m, pid_t *pid);
void     st_owner_closed(const void *owner);
int      st_command(const char *cmd, pid_t pid);
char    *st_status_json(size_t *len);           /* malloc'd, caller frees */
void     st_trace_registrations(void);          /* re-emit DDOC_EV_REGISTER */
int      st_sidecar_json(const struct ddoc_trigger *t, unsigned seq,
                         const char *kev_name, char **out, size_t *len);
const char *st_ring_name(enum ring_state r);

/* --- recorder.c --- */
void    *recorder_main(void *arg);
void     recorder_init_seq(void);

/* --- resmgr.c --- */
int      resmgr_run(void);

/* --- small growable string buffer (state.c) --- */
struct sbuf {
    char  *buf;
    size_t len;
    size_t cap;
    int    oom;
};
void sb_printf(struct sbuf *sb, const char *fmt, ...) __attribute__((format(printf, 2, 3)));
void sb_json_str(struct sbuf *sb, const char *s);

/* --- time helpers --- */
static inline void ts_add_ms(struct timespec *t, unsigned ms)
{
    t->tv_sec  += ms / 1000u;
    t->tv_nsec += (long)(ms % 1000u) * 1000000L;
    if (t->tv_nsec >= 1000000000L) {
        t->tv_nsec -= 1000000000L;
        t->tv_sec++;
    }
}

static inline int64_t ts_diff_ms(const struct timespec *a, const struct timespec *b)
{
    return (int64_t)(a->tv_sec - b->tv_sec) * 1000 + (a->tv_nsec - b->tv_nsec) / 1000000L;
}

#endif /* DDOCD_H */
