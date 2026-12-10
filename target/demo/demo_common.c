/*
 * demo_common.c - helpers shared by the demo workload (QNX 8.0).
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <sys/neutrino.h>
#include <sys/syspage.h>

#include "demo_common.h"

volatile sig_atomic_t demo_quit;

static void on_signal(int sig)
{
    (void)sig;
    demo_quit = 1;   /* blocking kernel calls return EINTR; loops check this */
}

void demo_install_signals(void)
{
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_signal;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);
}

/*
 * Pin the calling thread to one CPU.  All demo actors share CPU 0 so that
 * contention is deterministic and reproducible (on a multi-core target the
 * scheduler would otherwise just run the hog on another core).
 */
int demo_pin_cpu(int cpu)
{
    if (cpu < 0) {
        return 0;                     /* -1: leave unpinned */
    }
    unsigned ncpu = _syspage_ptr->num_cpu;
    if ((unsigned)cpu >= ncpu || cpu >= 32) {
        errno = EINVAL;
        return -1;
    }
    uintptr_t mask = (uintptr_t)1u << cpu;
    /* _NTO_TCTL_RUNMASK takes the mask by value in `data` (checked on QNX 8.0.0)
     * (affects the calling thread only; threads it creates later use the
     * inherit mask, which is why every demo thread pins itself). */
    if (ThreadCtl(_NTO_TCTL_RUNMASK, (void *)mask) == -1) {
        return -1;
    }
    return 0;
}

int demo_set_prio(int prio)
{
    struct sched_param sp;
    memset(&sp, 0, sizeof sp);
    sp.sched_priority = prio;
    int rc = pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);
    if (rc != EOK) {
        errno = rc;
        return -1;
    }
    return 0;
}

int demo_cur_prio(void)
{
    struct sched_param sp;
    /*
     * SchedGet() fills sched_curpriority, the priority the thread is
     * *currently* running at - including any boost inherited from a client
     * over message passing.  sched_priority is the assigned priority.
     * SchedGet() fills sched_curpriority on QNX 8.0.0 (hello prints both).
     */
    if (SchedGet(0, 0, &sp) == -1) {
        return -1;
    }
    return sp.sched_curpriority;
}

void demo_set_name(const char *name)
{
    (void)pthread_setname_np(pthread_self(), name);
}

void demo_setup(const char *name, int cpu, int prio)
{
    demo_set_name(name);
    if (demo_pin_cpu(cpu) != 0) {
        fprintf(stderr, "%s: cannot pin to CPU %d: %s\n", name, cpu, strerror(errno));
        exit(EXIT_FAILURE);
    }
    if (demo_set_prio(prio) != 0) {
        fprintf(stderr, "%s: cannot set SCHED_FIFO priority %d: %s (run as root)\n",
                name, prio, strerror(errno));
        exit(EXIT_FAILURE);
    }
}

/* ------------------------------------------------------------------------ */

uint64_t demo_cps(void)
{
    return SYSPAGE_ENTRY(qtime)->cycles_per_sec;
}

uint64_t demo_us_to_cycles(uint64_t us)
{
    const uint64_t cps = demo_cps();
    return (cps / 1000000u) * us + ((cps % 1000000u) * us) / 1000000u;
}

double demo_cycles_to_us(uint64_t cycles)
{
    return (double)cycles * 1e6 / (double)demo_cps();
}

/* ------------------------------------------------------------------------ */
/* Calibrated busy work                                                      */
/* ------------------------------------------------------------------------ */

static double iters_per_us;

static inline uint32_t work_kernel(uint64_t iters, uint32_t x)
{
    for (uint64_t i = 0; i < iters; i++) {
        x = x * 1664525u + 1013904223u;     /* LCG step */
        __asm__ __volatile__("" : "+r"(x));  /* keep the compiler honest */
    }
    return x;
}

static volatile uint32_t sink;

void burn_calibrate(void)
{
    const uint64_t probe = 200000;
    uint64_t best = UINT64_MAX;

    (void)work_kernel(probe, 1);             /* warm-up */
    /* Best of N: the minimum is the run with the least interference. */
    for (int i = 0; i < 9; i++) {
        uint64_t t0 = ClockCycles();
        sink = work_kernel(probe, (uint32_t)i);
        uint64_t dt = ClockCycles() - t0;
        if (dt > 0 && dt < best) {
            best = dt;
        }
    }
    iters_per_us = (double)probe / demo_cycles_to_us(best);
    if (iters_per_us <= 0.0) {
        iters_per_us = 1.0;
    }
}

void burn_us(uint32_t us)
{
    if (iters_per_us == 0.0) {
        burn_calibrate();
    }
    sink = work_kernel((uint64_t)(iters_per_us * (double)us), sink);
}

void spin_wall_us(uint32_t us)
{
    const uint64_t end = ClockCycles() + demo_us_to_cycles(us);
    while (ClockCycles() < end) {
        sink = work_kernel(64, sink);
    }
}

long demo_arg_long(const char *opt, const char *s, long min, long max)
{
    char *end;
    errno = 0;
    long v = strtol(s, &end, 0);
    if (errno != 0 || end == s || *end != '\0' || v < min || v > max) {
        fprintf(stderr, "invalid value for %s: '%s' (expected %ld..%ld)\n", opt, s, min, max);
        exit(EXIT_FAILURE);
    }
    return v;
}
