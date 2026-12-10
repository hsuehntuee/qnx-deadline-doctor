/*
 * recorder.c - the flight recorder.
 *
 * QNX's instrumented kernel can log every scheduling decision, message
 * pass, interrupt and kernel call into in-memory buffers.  `tracelogger`
 * in ring mode keeps only the most recent buffers (a ring) and writes them
 * out only when tracing is stopped - exactly the semantics of an aircraft
 * flight recorder.  ddocd keeps such a ring running permanently and "pulls
 * the plug" a few milliseconds after a deadline miss, so the .kev file
 * contains the history that *led to* the miss.
 *
 * Cycle:   spawn tracelogger -> configure classes -> _NTO_TRACE_START
 *          ... wait for trigger ...
 *          sleep post_ms -> insert DDOC_EV_SNAPSHOT -> _NTO_TRACE_STOP (freezes the ring)
 *          -> SIGINT after TL_STOP_WAIT_MS: tracelogger flushes the ring and exits
 *          -> rename -> sidecar -> repeat   (QNX 8.0: STOP alone does not end tracelogger)
 *
 * SPDX-License-Identifier: MIT
 */
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include <sys/neutrino.h>
#include <sys/trace.h>

#include "ddocd.h"

extern char **environ;

/* Timeouts (ms). */
#define TL_SETTLE_MS        300   /* let tracelogger allocate buffers & attach */
#define TL_START_RETRIES    10    /* _NTO_TRACE_START attempts, TL_RETRY_MS apart */
#define TL_RETRY_MS         100
/* QNX 8.0 (measured 2026-11-24): _NTO_TRACE_STOP from ddocd freezes the ring but
 * tracelogger does not exit until SIGINT, which then flushes it.  Wait only long enough
 * for STOP to take effect, so the recorder is back within ~0.5 s instead of ~3.5 s. */
#define TL_STOP_WAIT_MS      250  /* after _NTO_TRACE_STOP, before SIGINT */
#define TL_INT_WAIT_MS      3000  /* after SIGINT, before SIGKILL */
#define ERROR_BACKOFF_MS    5000  /* retry recording after a failure */
#define IDLE_POLL_MS        500   /* child liveness check while recording */

#define TL_BUF_KB           16    /* approx. size of one tracelogger kernel buffer */

static void sleep_ms(unsigned ms)
{
    struct timespec ts = { .tv_sec = ms / 1000u, .tv_nsec = (long)(ms % 1000u) * 1000000L };
    while (clock_nanosleep(CLOCK_MONOTONIC, 0, &ts, &ts) == EINTR) {
        /* recorder blocks signals, but be robust anyway */
    }
}

/* "<snapshot dir>/<name>" into dst.  ddocd -d rejects directories longer than
 * PATH_MAX - 32, so this only fails if a caller passes an absurd name. */
static int dir_path(char *dst, size_t n, const char *name)
{
    size_t dl = strlen(g_st.cfg.dir), nl = strlen(name);
    if (dl + 1 + nl + 1 > n) {
        if (n > 0) {
            dst[0] = '\0';
        }
        return -1;
    }
    memcpy(dst, g_st.cfg.dir, dl);
    dst[dl] = '/';
    memcpy(dst + dl + 1, name, nl + 1);
    return 0;
}

static void set_error(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void set_error(const char *fmt, ...)
{
    char buf[sizeof g_st.last_error];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    pthread_mutex_lock(&g_st.lock);
    memcpy(g_st.last_error, buf, sizeof buf);
    pthread_mutex_unlock(&g_st.lock);
    dd_log(0, "error: %s", buf);
}

/* Continue numbering after any snapshots already in the directory, so a
 * restarted ddocd never overwrites evidence. */
void recorder_init_seq(void)
{
    unsigned max = 0;
    DIR *d = opendir(g_st.cfg.dir);
    if (d != NULL) {
        struct dirent *e;
        while ((e = readdir(d)) != NULL) {
            unsigned n;
            char tail[8];
            if (sscanf(e->d_name, "snap-%u.%7s", &n, tail) == 2 && n > max) {
                max = n;
            }
        }
        closedir(d);
    }
    g_st.next_seq = max + 1;
}

/* ------------------------------------------------------------------------ */
/* tracelogger child management                                              */
/* ------------------------------------------------------------------------ */

/*
 * ALL tracelogger arguments live here.
 *
 * Checked on QNX 8.0.0 (QEMU) and against the 8.0 tracelogger page:
 *   -d1        "daemon" mode: tracelogger does not start/stop tracing itself;
 *              we drive it with TraceEvent(_NTO_TRACE_START/STOP).
 *   -r         ring mode: kernel buffers are overwritten circularly and only
 *              written to the file when tracing stops (or on SIGINT).
 *   -w         wide events (thread priorities, full kernel-call args).
 *   -k <n>     kernel buffers *per CPU* (~16 KB each).  In ring mode this is
 *              the ring, i.e. how much history we keep.
 *   -S <n>M    cap on the output file size (ring + start-state info).
 *   -f <file>  output file.
 * If tracelogger turns out to exit after N buffers even in ring mode, add
 * "-c" (continuous).  Not passed: -E (we configure classes ourselves).
 */
static int build_tracelogger_argv(const char *ring_path, char *kbufs, size_t kbufs_sz,
                                  char *fsize, size_t fsize_sz, const char *argv[], int max)
{
    unsigned ncpu = g_st.ncpu ? g_st.ncpu : 1;
    unsigned total_bufs = (g_st.cfg.ring_mb * 1024u) / TL_BUF_KB;
    unsigned per_cpu = total_bufs / ncpu;
    if (per_cpu < 8) {
        per_cpu = 8;
    }
    snprintf(kbufs, kbufs_sz, "%u", per_cpu);
    /* File cap: whole ring plus slack for the state dump done at stop. */
    snprintf(fsize, fsize_sz, "%uM", g_st.cfg.ring_mb * 2u + 4u);

    int i = 0;
    argv[i++] = g_st.cfg.tracelogger;
    argv[i++] = "-d1";
    argv[i++] = "-r";
    argv[i++] = "-w";
    argv[i++] = "-k";
    argv[i++] = kbufs;
    argv[i++] = "-S";
    argv[i++] = fsize;
    argv[i++] = "-f";
    argv[i++] = ring_path;
    argv[i] = NULL;
    return i < max ? 0 : -1;
}

static pid_t spawn_tracelogger(const char *ring_path)
{
    char kbufs[16], fsize[16], logpath[PATH_MAX];
    const char *argv[16];
    posix_spawn_file_actions_t fa;
    posix_spawnattr_t sa;
    sigset_t empty, defs;
    pid_t pid = -1;
    int rc;

    if (build_tracelogger_argv(ring_path, kbufs, sizeof kbufs, fsize, sizeof fsize,
                               argv, 16) != 0) {
        return -1;
    }
    (void)dir_path(logpath, sizeof logpath, "tracelogger.log");

    posix_spawn_file_actions_init(&fa);
    posix_spawn_file_actions_addopen(&fa, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_addopen(&fa, STDOUT_FILENO, logpath,
                                     O_WRONLY | O_CREAT | O_APPEND, 0644);
    posix_spawn_file_actions_adddup2(&fa, STDOUT_FILENO, STDERR_FILENO);

    /*
     * The recorder thread blocks all signals; a spawned child inherits the
     * caller's mask, and tracelogger needs SIGINT to flush its ring.  Give
     * it an empty mask and default dispositions.
     */
    posix_spawnattr_init(&sa);
    sigemptyset(&empty);
    sigemptyset(&defs);
    sigaddset(&defs, SIGINT);
    sigaddset(&defs, SIGTERM);
    sigaddset(&defs, SIGPIPE);
    sigaddset(&defs, SIGHUP);
    posix_spawnattr_setsigmask(&sa, &empty);
    posix_spawnattr_setsigdefault(&sa, &defs);
    posix_spawnattr_setflags(&sa, POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF);

    if (g_st.cfg.verbose) {
        char line[512];
        size_t off = 0;
        for (int i = 0; argv[i] != NULL && off < sizeof line; i++) {
            off += (size_t)snprintf(line + off, sizeof line - off, "%s%s", i ? " " : "", argv[i]);
        }
        dd_log(1, "spawn: %s", line);
    }

    rc = posix_spawnp(&pid, g_st.cfg.tracelogger, &fa, &sa, (char *const *)argv, environ);
    posix_spawn_file_actions_destroy(&fa);
    posix_spawnattr_destroy(&sa);
    if (rc != 0) {
        set_error("posix_spawn(%s): %s", g_st.cfg.tracelogger, strerror(rc));
        return -1;
    }
    return pid;
}

/* Wait up to `ms` for the child to exit.  Returns 1 if reaped. */
static int wait_child(pid_t pid, unsigned ms, int *status)
{
    for (unsigned waited = 0;; waited += 10) {
        pid_t r = waitpid(pid, status, WNOHANG);
        if (r == pid) {
            return 1;
        }
        if (r == -1 && errno == ECHILD) {
            return 1;     /* already gone */
        }
        if (waited >= ms) {
            return 0;
        }
        sleep_ms(10);
    }
}

/*
 * Stop tracing and make sure the tracelogger child is gone.  In ring mode,
 * _NTO_TRACE_STOP is what makes tracelogger write the ring to disk; SIGINT
 * does the same as a fallback; SIGKILL loses the data but frees the kernel
 * trace buffers so we can start again.
 */
static void stop_logger(pid_t pid)
{
    int status = 0;

    if (TraceEvent(_NTO_TRACE_STOP) == -1) {
        dd_log(0, "TraceEvent(_NTO_TRACE_STOP): %s", strerror(errno));
    }
    if (pid <= 0) {
        return;
    }
    if (wait_child(pid, TL_STOP_WAIT_MS, &status)) {
        dd_log(1, "tracelogger %d exited (status 0x%x)", (int)pid, status);
        return;
    }
    dd_log(0, "tracelogger %d still running after STOP: SIGINT", (int)pid);
    kill(pid, SIGINT);
    if (wait_child(pid, TL_INT_WAIT_MS, &status)) {
        return;
    }
    dd_log(0, "tracelogger %d ignored SIGINT: SIGKILL", (int)pid);
    kill(pid, SIGKILL);
    (void)waitpid(pid, &status, 0);
}

/*
 * Choose what the kernel logs.  Must be done after tracelogger attached
 * (it owns the buffers) and before _NTO_TRACE_START.  Requires
 * PROCMGR_AID_TRACE (root).
 */
static int configure_trace(void)
{
    if (TraceEvent(_NTO_TRACE_DELALLCLASSES) == -1 ||
        TraceEvent(_NTO_TRACE_ADDALLCLASSES) == -1 ||
        TraceEvent(_NTO_TRACE_SETALLCLASSESWIDE) == -1) {
        set_error("TraceEvent(class setup): %s", strerror(errno));
        return -1;
    }
    if (g_st.cfg.no_kercalls) {
        /*
         * Kernel calls are by far the noisiest class; dropping them makes the
         * ring cover a much longer time window.  The analyzer then relies on
         * COMM (SND/REC/REPLY message) and THREAD state events only.
         */
        if (TraceEvent(_NTO_TRACE_DELCLASS, _NTO_TRACE_KERCALL) == -1) {
            dd_log(0, "TraceEvent(DELCLASS KERCALL): %s", strerror(errno));
        }
    }
    return 0;
}

static int start_recording(void)
{
    char ring_path[PATH_MAX];
    int status = 0;

    (void)dir_path(ring_path, sizeof ring_path, "ring.kev");
    (void)unlink(ring_path);

    pthread_mutex_lock(&g_st.lock);
    g_st.ring = RING_STARTING;
    pthread_mutex_unlock(&g_st.lock);

    pid_t pid = spawn_tracelogger(ring_path);
    if (pid < 0) {
        return -1;
    }

    /*
     * There is no explicit "ready" signal from tracelogger -d1 (QNX 8.0.0);
     * give it time to allocate the kernel buffers, then retry START until it
     * succeeds or the child dies.
     */
    sleep_ms(TL_SETTLE_MS);
    if (wait_child(pid, 0, &status)) {
        set_error("tracelogger exited at startup (status 0x%x); see %s/tracelogger.log",
                  status, g_st.cfg.dir);
        return -1;
    }
    if (configure_trace() != 0) {
        stop_logger(pid);
        return -1;
    }
    int started = 0;
    for (int i = 0; i < TL_START_RETRIES && !started; i++) {
        if (TraceEvent(_NTO_TRACE_START) == 0) {
            started = 1;
        } else {
            dd_log(1, "TraceEvent(_NTO_TRACE_START) attempt %d: %s", i + 1, strerror(errno));
            sleep_ms(TL_RETRY_MS);
        }
    }
    if (!started) {
        set_error("TraceEvent(_NTO_TRACE_START): %s", strerror(errno));
        stop_logger(pid);
        return -1;
    }

    pthread_mutex_lock(&g_st.lock);
    g_st.logger_pid = pid;
    g_st.ring = RING_RECORDING;
    g_st.last_error[0] = '\0';
    pthread_mutex_unlock(&g_st.lock);
    dd_log(0, "flight recorder running (tracelogger pid %d, ring %u MB, post %u ms)",
           (int)pid, g_st.cfg.ring_mb, g_st.post_ms);
    return 0;
}

/*
 * rename(), with a copy+unlink fallback for filesystems that cannot rename
 * (some images put /tmp on /dev/shmem; on the mkqnximage QEMU image /tmp is on
 * /data and rename() works).  Returns EOK or an errno value.
 */
static int move_file(const char *src, const char *dst)
{
    if (rename(src, dst) == 0) {
        return EOK;
    }
    int e = errno;
    if (e != EXDEV && e != ENOSYS && e != ENOTSUP && e != EPERM) {
        return e;
    }
    int in = open(src, O_RDONLY);
    if (in < 0) {
        return errno;
    }
    int out = open(dst, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (out < 0) {
        e = errno;
        close(in);
        return e;
    }
    static char buf[64 * 1024];   /* recorder thread only: keep it off the stack */
    ssize_t n;
    e = EOK;
    while ((n = read(in, buf, sizeof buf)) > 0) {
        for (ssize_t off = 0; off < n;) {
            ssize_t w = write(out, buf + off, (size_t)(n - off));
            if (w < 0) {
                if (errno == EINTR) {
                    continue;
                }
                e = errno;
                break;
            }
            off += w;
        }
        if (e != EOK) {
            break;
        }
    }
    if (n < 0 && e == EOK) {
        e = errno;
    }
    close(in);
    if (close(out) != 0 && e == EOK) {
        e = errno;
    }
    if (e == EOK) {
        unlink(src);
    } else {
        unlink(dst);
    }
    return e;
}

/* Write `data` to `path` atomically (tmp + rename), so a host polling the
 * directory never reads a half-written sidecar. */
static int write_file_atomic(const char *path, const char *data, size_t len)
{
    char tmp[PATH_MAX];
    int n = snprintf(tmp, sizeof tmp, "%s.tmp", path);
    if (n < 0 || (size_t)n >= sizeof tmp) {
        return ENAMETOOLONG;
    }
    int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) {
        return errno;
    }
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, data + off, len - off);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            int e = errno;
            close(fd);
            unlink(tmp);
            return e;
        }
        off += (size_t)n;
    }
    if (fsync(fd) != 0 || close(fd) != 0) {
        int e = errno;
        unlink(tmp);
        return e;
    }
    int e = move_file(tmp, path);
    if (e != EOK) {
        unlink(tmp);
    }
    return e;
}

/*
 * Delete the oldest snapshots so that at most cfg.keep remain.  A flight recorder
 * runs for days, and the QEMU image's data partition is only 60 MB by default:
 * on 2026-11-24 an unbounded snapshot directory filled it, and every later capture
 * failed.  The .json goes first, so a half-deleted snapshot is never treated as complete.
 */
static void prune_snapshots(void)
{
    if (g_st.cfg.keep == 0) {
        return;
    }
    unsigned seqs[512];
    size_t n = 0;
    DIR *d = opendir(g_st.cfg.dir);
    if (d == NULL) {
        return;
    }
    struct dirent *e;
    while ((e = readdir(d)) != NULL && n < sizeof seqs / sizeof seqs[0]) {
        unsigned s;
        char tail[8];
        if (sscanf(e->d_name, "snap-%u.%7s", &s, tail) == 2 && strcmp(tail, "kev") == 0) {
            seqs[n++] = s;
        }
    }
    closedir(d);
    if (n <= g_st.cfg.keep) {
        return;
    }
    for (size_t i = 1; i < n; i++) {            /* insertion sort, oldest first */
        unsigned v = seqs[i];
        size_t j = i;
        while (j > 0 && seqs[j - 1] > v) {
            seqs[j] = seqs[j - 1];
            j--;
        }
        seqs[j] = v;
    }
    for (size_t i = 0; i + g_st.cfg.keep < n; i++) {
        char name[32], path[PATH_MAX];
        snprintf(name, sizeof name, "snap-%u.json", seqs[i]);
        if (dir_path(path, sizeof path, name) == 0) {
            (void)unlink(path);
        }
        snprintf(name, sizeof name, "snap-%u.kev", seqs[i]);
        if (dir_path(path, sizeof path, name) == 0) {
            (void)unlink(path);
        }
        dd_log(1, "pruned snapshot %u (keeping the newest %u)", seqs[i], g_st.cfg.keep);
    }
}

/* Post-trigger window, cut the ring, persist it.  Called without the lock. */
static void capture(const struct ddoc_trigger *t, pid_t pid, unsigned seq, unsigned post_ms)
{
    char ring_path[PATH_MAX], kev_path[PATH_MAX], json_path[PATH_MAX], kev_name[32];

    (void)dir_path(ring_path, sizeof ring_path, "ring.kev");
    char json_name[32];
    snprintf(kev_name, sizeof kev_name, "snap-%u.kev", seq);
    snprintf(json_name, sizeof json_name, "snap-%u.json", seq);
    (void)dir_path(kev_path, sizeof kev_path, kev_name);
    (void)dir_path(json_path, sizeof json_path, json_name);

    /* Keep recording a little after the miss: the tail of the late job and
     * what the system did right after are part of the story. */
    sleep_ms(post_ms);

    /* Make sure id -> name/pid/tid is inside the window, then mark the cut. */
    st_trace_registrations();
    (void)TraceEvent(_NTO_TRACE_INSERTSUSEREVENT, DDOC_EV_SNAPSHOT,
                     (int)seq, (int)t->deadline_id);

    stop_logger(pid);

    struct stat st;
    if (stat(ring_path, &st) != 0 || st.st_size == 0) {
        set_error("snapshot %u: %s missing or empty after stop", seq, ring_path);
        pthread_mutex_lock(&g_st.lock);
        g_st.failed_snapshots++;
        pthread_mutex_unlock(&g_st.lock);
        return;
    }
    int mv = move_file(ring_path, kev_path);
    if (mv != EOK) {
        set_error("rename %s -> %s: %s", ring_path, kev_path, strerror(mv));
        pthread_mutex_lock(&g_st.lock);
        g_st.failed_snapshots++;
        pthread_mutex_unlock(&g_st.lock);
        return;
    }

    /* Sidecar is written *after* the .kev is in place: its presence means
     * the snapshot is complete. */
    char *doc = NULL;
    size_t len = 0;
    int rc = st_sidecar_json(t, seq, kev_name, &doc, &len);
    if (rc == EOK) {
        rc = write_file_atomic(json_path, doc, len);
    }
    free(doc);
    if (rc != EOK) {
        set_error("sidecar %s: %s", json_path, strerror(rc));
    }

    pthread_mutex_lock(&g_st.lock);
    g_st.snapshots++;
    snprintf(g_st.last_snapshot_file, sizeof g_st.last_snapshot_file, "%s", kev_name);
    pthread_mutex_unlock(&g_st.lock);
    dd_log(0, "snapshot %u saved: %s (%lld bytes)", seq, kev_path, (long long)st.st_size);
    prune_snapshots();
}

/* ------------------------------------------------------------------------ */
/* Recorder thread                                                           */
/* ------------------------------------------------------------------------ */

void *recorder_main(void *arg)
{
    (void)arg;
    (void)pthread_setname_np(pthread_self(), "ddoc-recorder");

    struct timespec retry_at = {0, 0};

    pthread_mutex_lock(&g_st.lock);
    while (!g_st.quit) {
        struct timespec now;
        clock_gettime(CLOCK_MONOTONIC, &now);

        /* 1. armed but not recording: (re)start the ring */
        if (g_st.armed && (g_st.ring == RING_DISARMED || g_st.ring == RING_ERROR)) {
            if (g_st.ring == RING_ERROR && ts_diff_ms(&now, &retry_at) < 0) {
                struct timespec until = retry_at;
                pthread_cond_timedwait(&g_st.cond, &g_st.lock, &until);
                continue;
            }
            pthread_mutex_unlock(&g_st.lock);
            int rc = start_recording();
            pthread_mutex_lock(&g_st.lock);
            if (rc != 0) {
                g_st.ring = RING_ERROR;
                g_st.logger_pid = -1;
                clock_gettime(CLOCK_MONOTONIC, &retry_at);
                ts_add_ms(&retry_at, ERROR_BACKOFF_MS);
            }
            continue;
        }

        /* 2. disarmed while recording: stop and discard the ring */
        if (!g_st.armed && g_st.ring == RING_RECORDING) {
            pid_t pid = g_st.logger_pid;
            g_st.logger_pid = -1;
            g_st.trigger_pending = 0;
            pthread_mutex_unlock(&g_st.lock);
            stop_logger(pid);
            char ring_path[PATH_MAX];
            (void)dir_path(ring_path, sizeof ring_path, "ring.kev");
            (void)unlink(ring_path);
            dd_log(0, "flight recorder disarmed");
            pthread_mutex_lock(&g_st.lock);
            g_st.ring = RING_DISARMED;
            continue;
        }
        if (!g_st.armed && g_st.ring == RING_ERROR) {
            g_st.ring = RING_DISARMED;
        }

        /* 3. trigger: capture, then loop back to (1) to restart the ring */
        if (g_st.trigger_pending && g_st.ring == RING_RECORDING) {
            struct ddoc_trigger t = g_st.trig;
            pid_t pid = g_st.logger_pid;
            unsigned seq = g_st.next_seq++;
            unsigned post_ms = g_st.post_ms;
            g_st.ring = RING_CAPTURING;
            pthread_mutex_unlock(&g_st.lock);

            capture(&t, pid, seq, post_ms);

            pthread_mutex_lock(&g_st.lock);
            g_st.logger_pid = -1;
            g_st.trigger_pending = 0;
            g_st.ring = RING_DISARMED;      /* (1) restarts it if still armed */
            clock_gettime(CLOCK_MONOTONIC, &g_st.last_snapshot);
            g_st.have_last_snapshot = 1;
            continue;
        }

        /* 4. idle: sleep until poked, and watch the child */
        struct timespec until = now;
        ts_add_ms(&until, IDLE_POLL_MS);
        pthread_cond_timedwait(&g_st.cond, &g_st.lock, &until);

        if (g_st.ring == RING_RECORDING && g_st.logger_pid > 0) {
            int status = 0;
            pid_t r = waitpid(g_st.logger_pid, &status, WNOHANG);
            if (r == g_st.logger_pid || (r == -1 && errno == ECHILD)) {
                pid_t dead = g_st.logger_pid;
                g_st.logger_pid = -1;
                g_st.ring = RING_ERROR;
                clock_gettime(CLOCK_MONOTONIC, &retry_at);
                ts_add_ms(&retry_at, ERROR_BACKOFF_MS);
                pthread_mutex_unlock(&g_st.lock);
                set_error("tracelogger %d died unexpectedly (status 0x%x)", (int)dead, status);
                (void)TraceEvent(_NTO_TRACE_STOP);
                pthread_mutex_lock(&g_st.lock);
            }
        }
    }

    /* shutdown */
    pid_t pid = g_st.logger_pid;
    g_st.logger_pid = -1;
    int was_recording = (g_st.ring == RING_RECORDING);
    g_st.ring = RING_DISARMED;
    pthread_mutex_unlock(&g_st.lock);

    if (was_recording || pid > 0) {
        stop_logger(pid);
        char ring_path[PATH_MAX];
        (void)dir_path(ring_path, sizeof ring_path, "ring.kev");
        (void)unlink(ring_path);
    }
    dd_log(0, "flight recorder stopped");
    return NULL;
}
