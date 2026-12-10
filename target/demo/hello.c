/*
 * hello.c - first program to run on a fresh QNX 8.0 target.
 *
 * It is the "hello world" of the bring-up, and it also prints the facts the
 * rest of Deadline Doctor depends on, all in one run:
 *
 *   - OS release / machine (uname)
 *   - CPU count and ClockCycles() rate from the system page
 *   - our scheduling policy and priority (SchedGet)
 *   - whether TraceEvent() accepts a user event (instrumented kernel?)
 *
 * `hello -b` adds two microbenchmarks you can run on your own target:
 * the cost of one TraceEvent() user event (libddoc emits two per job), and a native
 * message-passing round trip between two threads.  Run it with and without ddocd
 * recording to see what kernel tracing costs.
 *
 * `hello -l SECS` measures the SYSTEM-WIDE cost instead: it spins at priority 1 on
 * CPU 0 for SECS seconds and prints how many fixed work units it completed per second,
 * i.e. the CPU time left over by everything else on that CPU.  Run it next to a
 * workload with the recorder armed and disarmed (echo arm|disarm > /dev/ddoc): the
 * difference is what tracing every event of every thread on that CPU costs.
 *
 * Exit status is 0 even if TraceEvent fails: this is a report, not a test.
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <inttypes.h>
#include <pthread.h>
#include <stdlib.h>
#include <sched.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>
#include <sys/trace.h>
#include <sys/utsname.h>

#define HELLO_EVENT 999   /* outside the 900-910 range used by libddoc */

#define N_TRACE 100000
#define N_IPC   20000

static int bench_chid;

static void *echo_server(void *arg)
{
    (void)arg;
    for (;;) {
        int msg;
        int rcvid = MsgReceive(bench_chid, &msg, sizeof msg, NULL);
        if (rcvid <= 0) {
            continue;
        }
        MsgReply(rcvid, EOK, &msg, sizeof msg);
        if (msg < 0) {
            return NULL;
        }
    }
}

static double us_per(uint64_t cycles, uint64_t cps, unsigned n)
{
    return (double)cycles * 1e6 / (double)cps / n;
}

/* -l: work units per second completed at the lowest priority on CPU 0 */
static int leftover(int secs)
{
    if (secs < 1 || secs > 600) {
        fprintf(stderr, "hello -l: seconds must be 1..600\n");
        return 2;
    }
    uintptr_t mask = 1;
    struct sched_param sp = { .sched_priority = 1 };
    if (ThreadCtl(_NTO_TCTL_RUNMASK, (void *)mask) == -1 ||
        pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp) != 0) {
        fprintf(stderr, "hello -l: cannot pin to CPU 0 at priority 1: %s\n", strerror(errno));
        return 1;
    }
    const uint64_t cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    const uint64_t end = ClockCycles() + (uint64_t)secs * cps;
    volatile uint32_t x = 1;
    uint64_t units = 0;
    while (ClockCycles() < end) {
        for (int i = 0; i < 1000; i++) {          /* one work unit: ~1000 multiply-adds */
            x = x * 1664525u + 1013904223u;
        }
        units++;
    }
    printf("leftover: %.0f work units/s on CPU 0 over %d s (x=%u)\n", (double)units / secs, secs, x);
    return 0;
}

static void bench(uint64_t cps)
{
    uint64_t t0 = ClockCycles();
    for (int i = 0; i < N_TRACE; i++) {
        (void)TraceEvent(_NTO_TRACE_INSERTSUSEREVENT, HELLO_EVENT, i, i);
    }
    printf("bench: TraceEvent(user event)      %.3f us/call  (%d calls)\n",
           us_per(ClockCycles() - t0, cps, N_TRACE), N_TRACE);

    bench_chid = ChannelCreate(_NTO_CHF_PRIVATE);
    int coid = ConnectAttach(0, 0, bench_chid, _NTO_SIDE_CHANNEL, 0);
    pthread_t th;
    if (bench_chid == -1 || coid == -1 || pthread_create(&th, NULL, echo_server, NULL) != 0) {
        printf("bench: IPC setup failed: %s\n", strerror(errno));
        return;
    }
    int msg = 0, rep;
    MsgSend(coid, &msg, sizeof msg, &rep, sizeof rep);       /* warm up */
    t0 = ClockCycles();
    for (int i = 0; i < N_IPC; i++) {
        msg = i;
        MsgSend(coid, &msg, sizeof msg, &rep, sizeof rep);
    }
    printf("bench: MsgSend/Receive/Reply round trip %.3f us  (%d round trips)\n",
           us_per(ClockCycles() - t0, cps, N_IPC), N_IPC);
    msg = -1;
    MsgSend(coid, &msg, sizeof msg, &rep, sizeof rep);
    pthread_join(th, NULL);
}

int main(int argc, char *argv[])
{
    const int do_bench = argc > 1 && strcmp(argv[1], "-b") == 0;
    if (argc > 2 && strcmp(argv[1], "-l") == 0) {
        return leftover(atoi(argv[2]));
    }
    struct utsname u;
    if (uname(&u) == 0) {
        printf("hello from %s %s (%s) on %s\n", u.sysname, u.release, u.version, u.machine);
    } else {
        printf("hello from QNX (uname failed: %s)\n", strerror(errno));
    }

    uint64_t cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    printf("cpus=%u cycles_per_sec=%" PRIu64 "\n", (unsigned)_syspage_ptr->num_cpu, cps);

    uint64_t t0 = ClockCycles();
    usleep(10000);
    printf("ClockCycles() advances: %s\n", ClockCycles() > t0 ? "yes" : "no");

    struct sched_param sp;
    int policy = SchedGet(0, 0, &sp);
    if (policy == -1) {
        printf("SchedGet: %s\n", strerror(errno));
    } else {
        /* sched_curpriority: the current (possibly boosted) priority. */
        printf("pid=%d policy=%d priority=%d current=%d\n", (int)getpid(), policy,
               sp.sched_priority, sp.sched_curpriority);
    }

    if (TraceEvent(_NTO_TRACE_INSERTUSRSTREVENT, HELLO_EVENT, "ddoc hello") == -1) {
        printf("TraceEvent(user string event): FAILED: %s\n", strerror(errno));
    } else {
        printf("TraceEvent(user string event): ok\n");
    }
    if (do_bench) {
        bench(cps);
    }
    return 0;
}
