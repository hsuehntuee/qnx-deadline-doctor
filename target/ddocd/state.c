/*
 * state.c - ddocd shared state: deadline table, trigger arbitration,
 * text commands and JSON rendering.
 *
 * Every public function takes g_st.lock.  Callers come from two threads:
 * the resmgr dispatch thread (devctl/read/write/close) and the recorder.
 *
 * SPDX-License-Identifier: MIT
 */
#include <ctype.h>
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include <sys/neutrino.h>
#include <sys/trace.h>

#include "ddocd.h"

/* ------------------------------------------------------------------------ */
/* sbuf                                                                      */
/* ------------------------------------------------------------------------ */

void sb_printf(struct sbuf *sb, const char *fmt, ...)
{
    if (sb->oom) {
        return;
    }
    for (;;) {
        size_t room = sb->cap - sb->len;
        va_list ap;
        va_start(ap, fmt);
        int n = vsnprintf(sb->buf ? sb->buf + sb->len : NULL, room, fmt, ap);
        va_end(ap);
        if (n < 0) {
            sb->oom = 1;
            return;
        }
        if ((size_t)n < room) {
            sb->len += (size_t)n;
            return;
        }
        size_t ncap = sb->cap ? sb->cap * 2 : 1024;
        while (ncap - sb->len <= (size_t)n) {
            ncap *= 2;
        }
        char *nb = realloc(sb->buf, ncap);
        if (nb == NULL) {
            sb->oom = 1;
            return;
        }
        sb->buf = nb;
        sb->cap = ncap;
    }
}

void sb_json_str(struct sbuf *sb, const char *s)
{
    sb_printf(sb, "\"");
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        switch (*p) {
        case '"':  sb_printf(sb, "\\\""); break;
        case '\\': sb_printf(sb, "\\\\"); break;
        case '\n': sb_printf(sb, "\\n");  break;
        case '\t': sb_printf(sb, "\\t");  break;
        default:
            if (*p < 0x20) {
                sb_printf(sb, "\\u%04x", *p);
            } else {
                sb_printf(sb, "%c", *p);
            }
        }
    }
    sb_printf(sb, "\"");
}

/* ------------------------------------------------------------------------ */

const char *st_ring_name(enum ring_state r)
{
    switch (r) {
    case RING_DISARMED:  return "disarmed";
    case RING_STARTING:  return "starting";
    case RING_RECORDING: return "recording";
    case RING_CAPTURING: return "capturing";
    case RING_ERROR:     return "error";
    }
    return "unknown";
}

void st_init(void)
{
    pthread_mutexattr_t ma;
    pthread_mutexattr_init(&ma);
    /*
     * Priority-inheritance mutex: the dispatch thread may hold this lock
     * while running at a client's (inherited) RT priority, and the recorder
     * runs at a fixed lower priority.  PTHREAD_PRIO_INHERIT keeps a
     * low-priority holder from becoming a priority inversion of its own -
     * the very bug class Deadline Doctor diagnoses.
     */
    pthread_mutexattr_setprotocol(&ma, PTHREAD_PRIO_INHERIT);
    pthread_mutex_init(&g_st.lock, &ma);
    pthread_mutexattr_destroy(&ma);

    pthread_condattr_t ca;
    pthread_condattr_init(&ca);
    pthread_condattr_setclock(&ca, CLOCK_MONOTONIC);
    pthread_cond_init(&g_st.cond, &ca);
    pthread_condattr_destroy(&ca);

    g_st.next_id = 1;
    g_st.logger_pid = -1;
    g_st.ring = RING_DISARMED;
}

/* Copy a client-supplied name, forcing NUL and making it safe to embed in
 * the space-separated REGISTER trace string and in JSON. */
static void sanitize_name(char *dst, const char *src)
{
    size_t i;
    for (i = 0; i < DDOC_NAME_MAX - 1 && src[i] != '\0'; i++) {
        unsigned char c = (unsigned char)src[i];
        dst[i] = (isgraph(c) && c != '"' && c != '\\' && c != '=') ? (char)c : '_';
    }
    dst[i] = '\0';
    if (i == 0) {
        strcpy(dst, "unnamed");
    }
}

static struct ddoc_deadline *find_id(int32_t id)
{
    for (int i = 0; i < DDOCD_MAX_DEADLINES; i++) {
        if (g_st.dl[i].in_use && g_st.dl[i].id == id) {
            return &g_st.dl[i];
        }
    }
    return NULL;
}

int32_t st_register(const struct ddoc_reg *reg, pid_t pid, int32_t tid, const void *owner)
{
    char name[DDOC_NAME_MAX];
    char tmp[DDOC_NAME_MAX];

    if (reg->budget_us == 0) {
        return -EINVAL;
    }
    memcpy(tmp, reg->name, sizeof tmp);
    tmp[sizeof tmp - 1] = '\0';
    sanitize_name(name, tmp);

    pthread_mutex_lock(&g_st.lock);

    struct ddoc_deadline *d = NULL;
    /* Idempotent re-registration from the same thread. */
    for (int i = 0; i < DDOCD_MAX_DEADLINES; i++) {
        struct ddoc_deadline *x = &g_st.dl[i];
        if (x->in_use && x->pid == pid && x->tid == tid && strcmp(x->name, name) == 0) {
            d = x;
            break;
        }
    }
    if (d != NULL) {
        d->active = 1;
        d->owner = owner;
        d->budget_us = reg->budget_us;
        int32_t id = d->id;
        pthread_mutex_unlock(&g_st.lock);
        dd_log(1, "re-register id=%" PRId32 " name=%s pid=%d", id, name, (int)pid);
        return id;
    }

    /* Free slot, else recycle the oldest inactive one. */
    for (int i = 0; i < DDOCD_MAX_DEADLINES && d == NULL; i++) {
        if (!g_st.dl[i].in_use) {
            d = &g_st.dl[i];
        }
    }
    for (int i = 0; i < DDOCD_MAX_DEADLINES && d == NULL; i++) {
        struct ddoc_deadline *x = &g_st.dl[i];
        if (!x->active && (d == NULL || x->id < d->id)) {
            d = x;
        }
    }
    if (d == NULL) {
        pthread_mutex_unlock(&g_st.lock);
        return -ENOSPC;
    }

    memset(d, 0, sizeof *d);
    d->in_use = 1;
    d->active = 1;
    d->id = g_st.next_id++;
    memcpy(d->name, name, sizeof d->name);
    d->pid = pid;
    d->tid = tid;
    d->budget_us = reg->budget_us;
    d->owner = owner;
    int32_t id = d->id;

    pthread_mutex_unlock(&g_st.lock);
    dd_log(0, "registered id=%" PRId32 " name=%s pid=%d tid=%" PRId32 " budget=%" PRIu32 "us",
           id, name, (int)pid, tid, reg->budget_us);
    return id;
}

int st_report(const struct ddoc_report *rep, pid_t pid)
{
    pthread_mutex_lock(&g_st.lock);
    struct ddoc_deadline *d = find_id(rep->id);
    if (d == NULL) {
        pthread_mutex_unlock(&g_st.lock);
        return ENOENT;
    }
    if (d->pid != pid) {
        pthread_mutex_unlock(&g_st.lock);
        return EPERM;      /* only the registering process may report */
    }
    d->cycles += rep->cycles;
    d->misses += rep->misses;
    if (rep->max_us > d->max_us) {
        d->max_us = rep->max_us;
    }
    d->last_us = rep->last_us;
    for (int k = 0; k < DDOC_HIST_BUCKETS; k++) {
        d->hist[k] += rep->hist[k];
    }
    unsigned w = (unsigned)(d->win_seq++ % DDOC_WINDOWS);
    d->win[w].max_us = rep->max_us;
    d->win[w].cycles = rep->cycles;
    d->win[w].misses = rep->misses;
    pthread_mutex_unlock(&g_st.lock);
    return EOK;
}

/*
 * Arbitrate a snapshot trigger.  Returns EOK if accepted (the recorder
 * thread is woken), EBUSY if not recording / a capture is in progress,
 * EAGAIN if inside the cooldown window (miss triggers only).
 */
/* Complete a pulse-borne miss (id + elapsed only) from the registry. */
int st_fill_miss(struct ddoc_miss *m, pid_t *pid)
{
    int rc = ESRCH;
    pthread_mutex_lock(&g_st.lock);
    struct ddoc_deadline *d = find_id(m->id);
    if (d != NULL) {
        m->budget_us = d->budget_us;
        m->tid = d->tid;
        *pid = d->pid;
        rc = EOK;
    }
    pthread_mutex_unlock(&g_st.lock);
    return rc;
}

int st_trigger(const char *kind, const struct ddoc_miss *m, pid_t pid)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    const int manual = (m == NULL);
    int rc = EOK;

    pthread_mutex_lock(&g_st.lock);

    struct ddoc_deadline *d = m ? find_id(m->id) : NULL;
    if (d != NULL) {
        d->miss_notifications++;
    }

    if (!g_st.armed || g_st.ring != RING_RECORDING || g_st.trigger_pending) {
        rc = EBUSY;
    } else if (!manual && g_st.have_last_snapshot &&
               ts_diff_ms(&now, &g_st.last_snapshot) < (int64_t)g_st.cooldown_ms) {
        rc = EAGAIN;
    }

    if (rc != EOK) {
        g_st.dropped_triggers++;
        pthread_mutex_unlock(&g_st.lock);
        dd_log(1, "%s trigger dropped (%s)", kind, rc == EAGAIN ? "cooldown" : "busy");
        return rc;
    }

    struct ddoc_trigger *t = &g_st.trig;
    memset(t, 0, sizeof *t);
    snprintf(t->kind, sizeof t->kind, "%s", kind);
    clock_gettime(CLOCK_REALTIME, &t->when);
    if (m != NULL) {
        t->deadline_id = m->id;
        t->elapsed_us  = m->elapsed_us;
        t->budget_us   = m->budget_us;
        t->tid         = m->tid;
        t->end_cycles  = m->end_cycles;
        t->pid         = pid;
        if (d != NULL) {
            memcpy(t->name, d->name, sizeof t->name);
        } else {
            strcpy(t->name, "?");
        }
    } else {
        t->pid = pid;
        strcpy(t->name, "manual");
    }
    g_st.trigger_pending = 1;
    g_st.triggers++;
    pthread_cond_broadcast(&g_st.cond);
    pthread_mutex_unlock(&g_st.lock);

    dd_log(0, "%s trigger accepted: id=%" PRId32 " %s elapsed=%" PRIu32 "us budget=%" PRIu32 "us",
           kind, t->deadline_id, t->name, t->elapsed_us, t->budget_us);
    return EOK;
}

void st_owner_closed(const void *owner)
{
    pthread_mutex_lock(&g_st.lock);
    for (int i = 0; i < DDOCD_MAX_DEADLINES; i++) {
        struct ddoc_deadline *d = &g_st.dl[i];
        if (d->in_use && d->owner == owner) {
            d->active = 0;
            d->owner = NULL;
            dd_log(1, "deadline id=%" PRId32 " (%s) inactive: client closed", d->id, d->name);
        }
    }
    pthread_mutex_unlock(&g_st.lock);
}

static int parse_uint(const char *s, unsigned min, unsigned max, unsigned *out)
{
    char *end;
    errno = 0;
    unsigned long v = strtoul(s, &end, 10);
    if (errno != 0 || end == s || *end != '\0' || v < min || v > max) {
        return EINVAL;
    }
    *out = (unsigned)v;
    return EOK;
}

/* One text command (already NUL-terminated, may carry whitespace). */
int st_command(const char *cmd_in, pid_t pid)
{
    char cmd[DDOCD_MAX_CMD];
    size_t n = 0;

    while (isspace((unsigned char)*cmd_in)) {
        cmd_in++;
    }
    while (cmd_in[n] != '\0' && n < sizeof cmd - 1) {
        cmd[n] = cmd_in[n];
        n++;
    }
    while (n > 0 && isspace((unsigned char)cmd[n - 1])) {
        n--;
    }
    cmd[n] = '\0';
    if (n == 0) {
        return EOK;
    }

    unsigned v;
    if (strcmp(cmd, "arm") == 0) {
        pthread_mutex_lock(&g_st.lock);
        g_st.armed = 1;
        pthread_cond_broadcast(&g_st.cond);
        pthread_mutex_unlock(&g_st.lock);
    } else if (strcmp(cmd, "disarm") == 0) {
        pthread_mutex_lock(&g_st.lock);
        g_st.armed = 0;
        pthread_cond_broadcast(&g_st.cond);
        pthread_mutex_unlock(&g_st.lock);
    } else if (strcmp(cmd, "snapshot") == 0) {
        return st_trigger("manual", NULL, pid);
    } else if (strcmp(cmd, "reset") == 0) {
        pthread_mutex_lock(&g_st.lock);
        for (int i = 0; i < DDOCD_MAX_DEADLINES; i++) {
            struct ddoc_deadline *d = &g_st.dl[i];
            if (!d->in_use) {
                continue;
            }
            if (!d->active) {
                memset(d, 0, sizeof *d);
                continue;
            }
            d->cycles = d->misses = d->miss_notifications = 0;
            d->max_us = d->last_us = 0;
            memset(d->hist, 0, sizeof d->hist);
            d->win_seq = 0;
        }
        g_st.triggers = g_st.dropped_triggers = g_st.failed_snapshots = 0;
        pthread_mutex_unlock(&g_st.lock);
    } else if (strncmp(cmd, "post_ms=", 8) == 0) {
        if (parse_uint(cmd + 8, 0, 10000, &v) != EOK) {
            return EINVAL;
        }
        pthread_mutex_lock(&g_st.lock);
        g_st.post_ms = v;
        pthread_mutex_unlock(&g_st.lock);
    } else if (strncmp(cmd, "cooldown_ms=", 12) == 0) {
        if (parse_uint(cmd + 12, 0, 3600000, &v) != EOK) {
            return EINVAL;
        }
        pthread_mutex_lock(&g_st.lock);
        g_st.cooldown_ms = v;
        pthread_mutex_unlock(&g_st.lock);
    } else {
        dd_log(0, "unknown command '%s'", cmd);
        return EINVAL;
    }
    dd_log(0, "command: %s", cmd);
    return EOK;
}

static void json_deadline(struct sbuf *sb, const struct ddoc_deadline *d, int full)
{
    sb_printf(sb, "{\"id\":%" PRId32 ",\"name\":", d->id);
    sb_json_str(sb, d->name);
    sb_printf(sb, ",\"pid\":%d,\"tid\":%" PRId32 ",\"budget_us\":%" PRIu32 ",\"active\":%s",
              (int)d->pid, d->tid, d->budget_us, d->active ? "true" : "false");
    if (full) {
        sb_printf(sb, ",\"cycles\":%" PRIu64 ",\"misses\":%" PRIu64
                  ",\"max_us\":%" PRIu32 ",\"last_us\":%" PRIu32
                  ",\"miss_notifications\":%" PRIu64 ",\"hist_log2_us\":[",
                  d->cycles, d->misses, d->max_us, d->last_us, d->miss_notifications);
        for (int k = 0; k < DDOC_HIST_BUCKETS; k++) {
            sb_printf(sb, "%s%" PRIu64, k ? "," : "", d->hist[k]);
        }
        /* recent report windows, oldest first: [seq, max_us, jobs, misses] */
        sb_printf(sb, "],\"windows\":[");
        uint64_t n = d->win_seq < DDOC_WINDOWS ? d->win_seq : DDOC_WINDOWS;
        for (uint64_t s = d->win_seq - n; s < d->win_seq; s++) {
            unsigned w = (unsigned)(s % DDOC_WINDOWS);
            sb_printf(sb, "%s[%" PRIu64 ",%" PRIu32 ",%" PRIu32 ",%" PRIu32 "]", s > d->win_seq - n ? "," : "",
                      s, d->win[w].max_us, d->win[w].cycles, d->win[w].misses);
        }
        sb_printf(sb, "]");
    }
    sb_printf(sb, "}");
}

/* Deadlines ordered by id (table order is arbitrary after recycling). */
static void json_deadlines(struct sbuf *sb, int full)
{
    int32_t last = 0;
    int first = 1;
    sb_printf(sb, "[");
    for (;;) {
        const struct ddoc_deadline *next = NULL;
        for (int i = 0; i < DDOCD_MAX_DEADLINES; i++) {
            const struct ddoc_deadline *d = &g_st.dl[i];
            if (d->in_use && d->id > last && (next == NULL || d->id < next->id)) {
                next = d;
            }
        }
        if (next == NULL) {
            break;
        }
        if (!first) {
            sb_printf(sb, ",");
        }
        first = 0;
        json_deadline(sb, next, full);
        last = next->id;
    }
    sb_printf(sb, "]");
}

char *st_status_json(size_t *len)
{
    struct sbuf sb = {0};

    pthread_mutex_lock(&g_st.lock);
    sb_printf(&sb, "{\"armed\":%s,\"ring\":{\"state\":\"%s\",\"kbytes\":%u,\"logger_pid\":%d},",
              g_st.armed ? "true" : "false", st_ring_name(g_st.ring),
              g_st.cfg.ring_mb * 1024u, (int)g_st.logger_pid);
    sb_printf(&sb, "\"snapshots\":%u,\"snapshot_dir\":", g_st.snapshots);
    sb_json_str(&sb, g_st.cfg.dir);
    sb_printf(&sb, ",\"last_snapshot\":");
    sb_json_str(&sb, g_st.last_snapshot_file);
    sb_printf(&sb, ",\"post_ms\":%u,\"cooldown_ms\":%u,\"triggers\":%" PRIu64
              ",\"dropped_triggers\":%" PRIu64 ",\"failed_snapshots\":%" PRIu64
              ",\"cycles_per_sec\":%" PRIu64 ",\"cpus\":%u,\"now_cycles\":%" PRIu64
              ",\"last_error\":",
              g_st.post_ms, g_st.cooldown_ms, g_st.triggers, g_st.dropped_triggers,
              g_st.failed_snapshots, g_st.cps, g_st.ncpu, (uint64_t)ClockCycles());
    sb_json_str(&sb, g_st.last_error);
    sb_printf(&sb, ",\"deadlines\":");
    json_deadlines(&sb, 1);
    sb_printf(&sb, "}\n");
    pthread_mutex_unlock(&g_st.lock);

    if (sb.oom) {
        free(sb.buf);
        return NULL;
    }
    *len = sb.len;
    return sb.buf;
}

int st_sidecar_json(const struct ddoc_trigger *t, unsigned seq, const char *kev_name,
                    char **out, size_t *len)
{
    struct sbuf sb = {0};
    char iso[40];
    struct tm tm;

    gmtime_r(&t->when.tv_sec, &tm);
    size_t n = strftime(iso, sizeof iso, "%Y-%m-%dT%H:%M:%S", &tm);
    snprintf(iso + n, sizeof iso - n, ".%03ldZ", t->when.tv_nsec / 1000000L);

    pthread_mutex_lock(&g_st.lock);
    sb_printf(&sb, "{\"seq\":%u,\"kev\":", seq);
    sb_json_str(&sb, kev_name);
    sb_printf(&sb, ",\"time\":\"%s\",\"post_ms\":%u,\"ring_kbytes\":%u,"
              "\"cycles_per_sec\":%" PRIu64 ",\"cpus\":%u,",
              iso, g_st.post_ms, g_st.cfg.ring_mb * 1024u, g_st.cps, g_st.ncpu);
    sb_printf(&sb, "\"trigger\":{\"kind\":");
    sb_json_str(&sb, t->kind);
    sb_printf(&sb, ",\"deadline_id\":%" PRId32 ",\"name\":", t->deadline_id);
    sb_json_str(&sb, t->name);
    sb_printf(&sb, ",\"pid\":%d,\"tid\":%" PRId32 ",\"elapsed_us\":%" PRIu32
              ",\"budget_us\":%" PRIu32 ",\"end_cycles\":%" PRIu64 "},",
              (int)t->pid, t->tid, t->elapsed_us, t->budget_us, t->end_cycles);
    sb_printf(&sb, "\"deadlines\":");
    json_deadlines(&sb, 0);
    sb_printf(&sb, "}\n");
    pthread_mutex_unlock(&g_st.lock);

    if (sb.oom) {
        free(sb.buf);
        return ENOMEM;
    }
    *out = sb.buf;
    *len = sb.len;
    return EOK;
}

/*
 * Re-emit DDOC_EV_REGISTER for every active deadline.  Called just before a
 * snapshot is cut, so the id -> name/pid/tid mapping is guaranteed to be
 * inside the ring window even if the original registration scrolled out.
 * The string carries the client's pid/tid explicitly (the event itself is
 * attributed to ddocd).
 */
void st_trace_registrations(void)
{
    char buf[128];
    pthread_mutex_lock(&g_st.lock);
    for (int i = 0; i < DDOCD_MAX_DEADLINES; i++) {
        const struct ddoc_deadline *d = &g_st.dl[i];
        if (!d->in_use || !d->active) {
            continue;
        }
        snprintf(buf, sizeof buf, "id=%" PRId32 " name=%s budget_us=%" PRIu32
                 " pid=%d tid=%" PRId32,
                 d->id, d->name, d->budget_us, (int)d->pid, d->tid);
        (void)TraceEvent(_NTO_TRACE_INSERTUSRSTREVENT, DDOC_EV_REGISTER, buf);
    }
    pthread_mutex_unlock(&g_st.lock);
}
