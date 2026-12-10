/*
 * ddoc_stream.c - stream ddocd's live state and every new snapshot to stdout.
 *
 * The host runs it over ONE long-lived ssh channel (`ddoc live --target ...`):
 *
 *     ssh root@target ddoc/ddoc_stream -d /tmp/ddoc
 *
 * so the dashboard gets a status sample every 200 ms and each snapshot as soon as
 * ddocd has written it, without a new ssh/scp connection per poll.  It only reads
 * /dev/ddoc and the snapshot directory: no special abilities, it runs as any user
 * that can read them, at a low priority (default 10) so it never competes with the
 * real-time work it is watching.
 *
 * Framing (all headers are one ASCII line; <len> is a decimal byte count and the
 * payload is followed by one '\n'):
 *
 *     H ddoc-stream 1 <dir> <interval_ms>\n        once, at start
 *     S <len>\n<len bytes: the /dev/ddoc JSON>\n   every interval; S 0 = no ddocd
 *     F <name> <len>\n<len bytes>\n               snap-N.kev, then snap-N.json
 *     E <len>\n<message>\n                         a problem worth showing
 *
 * A snapshot is complete once ddocd has written its .json sidecar (it writes it
 * last), so .json is also what this program looks for; the .kev goes first on the
 * wire, the .json last, and the host treats the .json as "snapshot complete".
 *
 * SPDX-License-Identifier: MIT
 */
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <sched.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/stat.h>

#define MAX_STATUS   (256 * 1024)
#define MAX_PENDING  64
#define CHUNK        (64 * 1024)

static const char *g_dir = "/tmp/ddoc";
static const char *g_dev = "/dev/ddoc";

/* ------------------------------------------------------------------ output */
static void out_all(const void *buf, size_t len)
{
    const char *p = buf;
    while (len > 0) {
        ssize_t n = write(STDOUT_FILENO, p, len);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            exit(0);            /* the host went away (EPIPE): nothing left to do */
        }
        p += n;
        len -= (size_t)n;
    }
}

static void out_header(const char *fmt, ...)
{
    char line[512];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(line, sizeof line, fmt, ap);
    va_end(ap);
    if (n < 0) {
        return;
    }
    out_all(line, (size_t)n < sizeof line ? (size_t)n : sizeof line - 1);
}

static void out_error(const char *fmt, ...)
{
    char msg[400];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(msg, sizeof msg, fmt, ap);
    va_end(ap);
    if (n < 0) {
        return;
    }
    size_t len = (size_t)n < sizeof msg ? (size_t)n : sizeof msg - 1;
    out_header("E %zu\n", len);
    out_all(msg, len);
    out_all("\n", 1);
}

/* ------------------------------------------------------------------ status */
static char g_status[MAX_STATUS];

static void send_status(void)
{
    size_t len = 0;
    int fd = open(g_dev, O_RDONLY);
    if (fd != -1) {
        for (;;) {
            ssize_t n = read(fd, g_status + len, sizeof g_status - len);
            if (n < 0 && errno == EINTR) {
                continue;
            }
            if (n <= 0) {
                break;
            }
            len += (size_t)n;
            if (len == sizeof g_status) {
                break;
            }
        }
        close(fd);
    }
    while (len > 0 && (g_status[len - 1] == '\n' || g_status[len - 1] == '\0')) {
        len--;
    }
    out_header("S %zu\n", len);
    out_all(g_status, len);
    out_all("\n", 1);
}

/* ------------------------------------------------------------------ files */
/* Send one file as an F frame.  The size is taken once, from the open fd: a file that
 * ddocd prunes meanwhile stays readable through it.  Returns 0 or -1 (not sent). */
static int send_file(const char *name)
{
    char path[PATH_MAX];
    struct stat st;
    snprintf(path, sizeof path, "%s/%s", g_dir, name);
    int fd = open(path, O_RDONLY);
    if (fd == -1) {
        return -1;
    }
    if (fstat(fd, &st) == -1 || !S_ISREG(st.st_mode)) {
        close(fd);
        return -1;
    }
    size_t left = (size_t)st.st_size;
    out_header("F %s %zu\n", name, left);
    static char buf[CHUNK];
    while (left > 0) {
        ssize_t n = read(fd, buf, left < sizeof buf ? left : sizeof buf);
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n <= 0) {
            /* shrank under us: pad so the frame stays well-formed, and say so */
            memset(buf, 0, sizeof buf);
            while (left > 0) {
                size_t k = left < sizeof buf ? left : sizeof buf;
                out_all(buf, k);
                left -= k;
            }
            close(fd);
            out_all("\n", 1);
            out_error("%s: short read (file changed while streaming)", name);
            return 0;
        }
        out_all(buf, (size_t)n);
        left -= (size_t)n;
    }
    close(fd);
    out_all("\n", 1);
    return 0;
}

static int cmp_uint(const void *a, const void *b)
{
    unsigned x = *(const unsigned *)a, y = *(const unsigned *)b;
    return x < y ? -1 : x > y;
}

/* Complete snapshots (a snap-N.json exists) with N > after, ascending.  *max_seen gets
 * the highest complete N in the directory (0 if none). */
static int scan(unsigned after, unsigned *out, int cap, unsigned *max_seen)
{
    DIR *d = opendir(g_dir);
    int n = 0;
    *max_seen = 0;
    if (d == NULL) {
        return 0;
    }
    struct dirent *e;
    while ((e = readdir(d)) != NULL) {
        unsigned seq;
        char tail[8];
        if (sscanf(e->d_name, "snap-%u.%7s", &seq, tail) != 2 || strcmp(tail, "json") != 0) {
            continue;
        }
        if (seq > *max_seen) {
            *max_seen = seq;
        }
        if (seq > after && n < cap) {
            out[n++] = seq;
        }
    }
    closedir(d);
    qsort(out, (size_t)n, sizeof out[0], cmp_uint);
    return n;
}

/* ------------------------------------------------------------------ main */
static void usage(void)
{
    fprintf(stderr,
        "usage: ddoc_stream [-d dir] [-i interval_ms] [-a] [-p prio] [-n samples]\n"
        "  -d dir   ddocd snapshot directory        (default /tmp/ddoc)\n"
        "  -i ms    status interval                 (default 200)\n"
        "  -a       also send the snapshots already in dir (default: only new ones)\n"
        "  -p prio  own scheduling priority         (default 10)\n"
        "  -n N     stop after N status samples     (default: run until the host disconnects)\n"
        "Writes a framed stream to stdout; meant to be run by `ddoc live` over ssh.\n");
}

int main(int argc, char **argv)
{
    long interval_ms = 200, samples = -1;
    int all = 0, prio = 10, opt;
    while ((opt = getopt(argc, argv, "d:i:ap:n:D:h")) != -1) {
        switch (opt) {
        case 'd': g_dir = optarg; break;
        case 'i': interval_ms = strtol(optarg, NULL, 10); break;
        case 'a': all = 1; break;
        case 'p': prio = (int)strtol(optarg, NULL, 10); break;
        case 'n': samples = strtol(optarg, NULL, 10); break;
        case 'D': g_dev = optarg; break;      /* testing: another status file */
        default: usage(); return opt == 'h' ? 0 : 2;
        }
    }
    if (interval_ms < 20 || interval_ms > 60000) {
        fprintf(stderr, "ddoc_stream: -i must be 20..60000 ms\n");
        return 2;
    }
    struct sched_param sp = { .sched_priority = prio };
    if (sched_setscheduler(0, SCHED_OTHER, &sp) == -1) {
        /* not fatal: keep the inherited priority */
    }
    signal(SIGPIPE, SIG_DFL);

    unsigned seqs[MAX_PENDING], max_seen = 0, last = 0;
    scan(0, seqs, 0, &max_seen);
    last = all ? 0 : max_seen;
    out_header("H ddoc-stream 1 %s %ld\n", g_dir, interval_ms);

    struct timespec next;
    clock_gettime(CLOCK_MONOTONIC, &next);
    for (long i = 0; samples < 0 || i < samples; i++) {
        send_status();
        int n = scan(last, seqs, MAX_PENDING, &max_seen);
        if (max_seen < last) {
            /* the directory was emptied/reset (new run): start over from what is there */
            last = 0;
            n = scan(0, seqs, MAX_PENDING, &max_seen);
        }
        for (int k = 0; k < n; k++) {
            char kev[64], json[64];
            snprintf(kev, sizeof kev, "snap-%u.kev", seqs[k]);
            snprintf(json, sizeof json, "snap-%u.json", seqs[k]);
            if (send_file(kev) != 0) {
                out_error("%s: gone before it could be sent (pruned?)", kev);
            } else if (send_file(json) != 0) {
                out_error("%s: gone before it could be sent", json);
            }
            last = seqs[k];
        }
        next.tv_nsec += interval_ms * 1000000L;
        while (next.tv_nsec >= 1000000000L) {
            next.tv_nsec -= 1000000000L;
            next.tv_sec++;
        }
        struct timespec now;
        clock_gettime(CLOCK_MONOTONIC, &now);
        if (now.tv_sec > next.tv_sec + 1) {
            next = now;         /* fell behind (a big snapshot): don't burst */
        }
        while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL) == EINTR) {
        }
    }
    return 0;
}
