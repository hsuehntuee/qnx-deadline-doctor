/*
 * ddocd - Deadline Doctor daemon for QNX 8.0.
 *
 * A resource manager at /dev/ddoc that
 *   - collects per-deadline statistics from instrumented RT tasks (libddoc),
 *   - keeps a kernel-trace flight recorder (tracelogger ring) running, and
 *   - cuts a snapshot (.kev + .json sidecar) shortly after a deadline miss.
 *
 * Must run as root: resmgr_attach() needs PROCMGR_AID_PATHSPACE and trace
 * control needs PROCMGR_AID_TRACE.
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <limits.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#include <sys/neutrino.h>
#include <sys/procmgr.h>
#include <sys/syspage.h>

#include "ddocd.h"

struct ddoc_state g_st;

static const char *progname = "ddocd";

void dd_log(int verbose_only, const char *fmt, ...)
{
    if (verbose_only && !g_st.cfg.verbose) {
        return;
    }
    struct timespec ts;
    struct tm tm;
    char stamp[32];
    clock_gettime(CLOCK_REALTIME, &ts);
    localtime_r(&ts.tv_sec, &tm);
    strftime(stamp, sizeof stamp, "%H:%M:%S", &tm);

    char msg[512];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(msg, sizeof msg, fmt, ap);
    va_end(ap);
    /* one fprintf per line: lines from both threads don't interleave */
    fprintf(stderr, "%s.%03ld ddocd: %s\n", stamp, ts.tv_nsec / 1000000L, msg);
}

static void usage(FILE *f)
{
    fprintf(f,
        "usage: %s [options]\n"
        "Deadline Doctor daemon: /dev/ddoc resource manager + kernel trace flight recorder.\n"
        "\n"
        "  -d dir      snapshot directory                 (default %s)\n"
        "  -S mb       trace ring size in MB              (default 8)\n"
        "  -p ms       post-trigger capture window        (default 20)\n"
        "  -c ms       min time between snapshots         (default 2000)\n"
        "  -T path     tracelogger binary                 (default: tracelogger in PATH)\n"
        "  -K          do not trace kernel calls (longer history, less IPC detail)\n"
        "  -k n        keep only the newest n snapshots, 0 = all (default 20)\n"
        "  -a          keep all abilities (default: drop everything not needed after setup)\n"
        "  -R prio     recorder thread priority           (default 40)\n"
        "  -D          start disarmed (write 'arm' to /dev/ddoc to start)\n"
        "  -P path     resource manager path              (default %s)\n"
        "  -f          stay in the foreground\n"
        "  -v          verbose logging\n"
        "  -h          this help\n"
        "\n"
        "Runtime control:  cat /dev/ddoc            JSON status\n"
        "                  echo arm|disarm|snapshot|reset > /dev/ddoc\n"
        "                  echo post_ms=30 > /dev/ddoc ; echo cooldown_ms=5000 > /dev/ddoc\n",
        progname, DDOC_DEFAULT_SNAPDIR, DDOC_DEFAULT_PATH);
}

static int parse_num(const char *s, long min, long max, long *out)
{
    char *end;
    errno = 0;
    long v = strtol(s, &end, 10);
    if (errno != 0 || end == s || *end != '\0' || v < min || v > max) {
        return -1;
    }
    *out = v;
    return 0;
}

static int mkdir_p(const char *path)
{
    char tmp[PATH_MAX];
    snprintf(tmp, sizeof tmp, "%s", path);
    for (char *p = tmp + 1; *p; p++) {
        if (*p == '/') {
            *p = '\0';
            if (mkdir(tmp, 0755) != 0 && errno != EEXIST) {
                return -1;
            }
            *p = '/';
        }
    }
    if (mkdir(tmp, 0755) != 0 && errno != EEXIST) {
        return -1;
    }
    return 0;
}

static void on_signal(int sig)
{
    (void)sig;
    g_st.quit = 1;    /* dispatch_block() returns EINTR, loop checks quit */
}

int main(int argc, char *argv[])
{
    int opt;
    long v;

    progname = argv[0];
    memset(&g_st, 0, sizeof g_st);
    st_init();

    g_st.cfg.path = DDOC_DEFAULT_PATH;
    snprintf(g_st.cfg.dir, sizeof g_st.cfg.dir, "%s", DDOC_DEFAULT_SNAPDIR);
    g_st.cfg.tracelogger = "tracelogger";
    g_st.cfg.ring_mb = 8;
    g_st.cfg.keep = 20;
    g_st.cfg.worker_prio = 40;
    g_st.post_ms = 20;
    g_st.cooldown_ms = 2000;

    while ((opt = getopt(argc, argv, "d:S:p:c:T:Kk:aR:DP:fvh")) != -1) {
        switch (opt) {
        case 'd':
            if (strlen(optarg) >= sizeof g_st.cfg.dir - 32 || optarg[0] != '/') {
                fprintf(stderr, "%s: -d needs an absolute path\n", progname);
                return EXIT_FAILURE;
            }
            snprintf(g_st.cfg.dir, sizeof g_st.cfg.dir, "%s", optarg);
            break;
        case 'S':
            if (parse_num(optarg, 1, 1024, &v) != 0) {
                fprintf(stderr, "%s: -S expects 1..1024 (MB)\n", progname);
                return EXIT_FAILURE;
            }
            g_st.cfg.ring_mb = (unsigned)v;
            break;
        case 'p':
            if (parse_num(optarg, 0, 10000, &v) != 0) {
                fprintf(stderr, "%s: -p expects 0..10000 (ms)\n", progname);
                return EXIT_FAILURE;
            }
            g_st.post_ms = (unsigned)v;
            break;
        case 'c':
            if (parse_num(optarg, 0, 3600000, &v) != 0) {
                fprintf(stderr, "%s: -c expects 0..3600000 (ms)\n", progname);
                return EXIT_FAILURE;
            }
            g_st.cooldown_ms = (unsigned)v;
            break;
        case 'T':
            g_st.cfg.tracelogger = optarg;
            break;
        case 'K':
            g_st.cfg.no_kercalls = 1;
            break;
        case 'k':
            if (parse_num(optarg, 0, 100000, &v) != 0) {
                fprintf(stderr, "%s: -k expects 0..100000\n", progname);
                return EXIT_FAILURE;
            }
            g_st.cfg.keep = (unsigned)v;
            break;
        case 'R':
            if (parse_num(optarg, 1, 254, &v) != 0) {
                fprintf(stderr, "%s: -R expects a priority 1..254\n", progname);
                return EXIT_FAILURE;
            }
            g_st.cfg.worker_prio = (int)v;
            break;
        case 'a':
            g_st.cfg.keep_abilities = 1;
            break;
        case 'D':
            g_st.cfg.start_disarmed = 1;
            break;
        case 'P':
            if (optarg[0] != '/') {
                fprintf(stderr, "%s: -P needs an absolute path\n", progname);
                return EXIT_FAILURE;
            }
            g_st.cfg.path = optarg;
            break;
        case 'f':
            g_st.cfg.foreground = 1;
            break;
        case 'v':
            g_st.cfg.verbose = 1;
            break;
        case 'h':
            usage(stdout);
            return EXIT_SUCCESS;
        default:
            usage(stderr);
            return EXIT_FAILURE;
        }
    }
    if (optind != argc) {
        usage(stderr);
        return EXIT_FAILURE;
    }

    if (geteuid() != 0) {
        fprintf(stderr, "%s: must run as root (pathname space + trace control)\n", progname);
        return EXIT_FAILURE;
    }
    /* resmgr_attach() would happily union-mount a second /dev/ddoc. */
    struct stat sbuf;
    if (stat(g_st.cfg.path, &sbuf) == 0) {
        fprintf(stderr, "%s: %s already exists - is ddocd already running?\n",
                progname, g_st.cfg.path);
        return EXIT_FAILURE;
    }
    if (mkdir_p(g_st.cfg.dir) != 0) {
        fprintf(stderr, "%s: cannot create %s: %s\n", progname, g_st.cfg.dir, strerror(errno));
        return EXIT_FAILURE;
    }

    g_st.cps  = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    g_st.ncpu = _syspage_ptr->num_cpu;
    g_st.armed = !g_st.cfg.start_disarmed;
    recorder_init_seq();

    /*
     * Daemonize before creating any channel or thread: procmgr_daemon()
     * forks, and channels/threads do not survive into the child.
     * NOCLOSE/NODEVNULL keep stderr so `ddocd -v > log 2>&1` keeps logging.
     */
    if (!g_st.cfg.foreground) {
        if (procmgr_daemon(EXIT_SUCCESS, PROCMGR_DAEMON_NOCHDIR |
                           PROCMGR_DAEMON_NOCLOSE | PROCMGR_DAEMON_NODEVNULL) == -1) {
            fprintf(stderr, "%s: procmgr_daemon: %s\n", progname, strerror(errno));
            return EXIT_FAILURE;
        }
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_signal;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);
    signal(SIGHUP, SIG_IGN);

    /* Recorder thread: blocks all signals (they must reach the dispatch
     * thread), fixed priority above the demo's background load but below
     * the RT control loop. */
    pthread_t rec;
    pthread_attr_t attr;
    struct sched_param sp;
    sigset_t all, old;
    pthread_attr_init(&attr);
    pthread_attr_setinheritsched(&attr, PTHREAD_EXPLICIT_SCHED);
    pthread_attr_setschedpolicy(&attr, SCHED_FIFO);
    memset(&sp, 0, sizeof sp);
    sp.sched_priority = g_st.cfg.worker_prio;
    pthread_attr_setschedparam(&attr, &sp);
    sigfillset(&all);
    pthread_sigmask(SIG_BLOCK, &all, &old);
    int rc = pthread_create(&rec, &attr, recorder_main, NULL);
    if (rc != EOK) {
        dd_log(0, "recorder at prio %d: %s; using default scheduling",
               g_st.cfg.worker_prio, strerror(rc));
        rc = pthread_create(&rec, NULL, recorder_main, NULL);
    }
    pthread_sigmask(SIG_SETMASK, &old, NULL);
    pthread_attr_destroy(&attr);
    if (rc != EOK) {
        dd_log(0, "pthread_create(recorder): %s", strerror(rc));
        return EXIT_FAILURE;
    }

    dd_log(0, "starting: dir=%s ring=%uMB post=%ums cooldown=%ums cpus=%u cps=%llu%s",
           g_st.cfg.dir, g_st.cfg.ring_mb, g_st.post_ms, g_st.cooldown_ms, g_st.ncpu,
           (unsigned long long)g_st.cps, g_st.armed ? "" : " (disarmed)");

    (void)pthread_setname_np(pthread_self(), "ddoc-resmgr");
    rc = resmgr_run();

    pthread_mutex_lock(&g_st.lock);
    g_st.quit = 1;
    pthread_cond_broadcast(&g_st.cond);
    pthread_mutex_unlock(&g_st.lock);
    pthread_join(rec, NULL);

    dd_log(0, "exiting");
    return rc == 0 ? EXIT_SUCCESS : EXIT_FAILURE;
}
