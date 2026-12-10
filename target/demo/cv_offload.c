/*
 * cv_offload.c - a control loop that offloads work to a worker thread and waits for it
 * on a condition variable: the Deadline Doctor "condvar" scenario.
 *
 *   planner      prio 60, 1 kHz, deadline-monitored by libddoc: each job hands a path
 *                request to the worker (cond_signal), waits for the result
 *                (pthread_cond_wait), then finishes the plan (100 us)
 *   path-worker  prio -W (default 20): computes the request (200 us) and signals back
 *
 * The fault: the worker pool thread is created with a default priority (20), below a
 * medium-priority job (hog, prio 30, a diagnostics upload).  A condition variable has no
 * owner, so QNX cannot boost the thread that will signal it - unlike a mutex (priority
 * inheritance) or a message (the server runs at the client's priority).  When the hog
 * preempts the worker, the priority-60 planner waits behind a priority-30 job: a
 * priority inversion through a condvar.  The fix (`-W 60`): run the worker at the
 * planner's priority, or hand the work over with a message instead.
 *
 * Same options as ctrl_loop where they overlap (run_demo.sh passes -c -d -b -v).
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <inttypes.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/neutrino.h>

#include "ddoc/ddoc.h"
#include "demo_common.h"

#define PULSE_TICK (_PULSE_CODE_MINAVAIL + 1)

static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;   /* QNX default: PRIO_INHERIT */
static pthread_cond_t  g_req = PTHREAD_COND_INITIALIZER;
static pthread_cond_t  g_done = PTHREAD_COND_INITIALIZER;
static int g_pending, g_finished;
static uint32_t g_work_us = 200;
static int g_worker_prio = 20, g_cpu = 0;

static uint64_t mono_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000u + (uint64_t)ts.tv_nsec;
}

static void *worker(void *arg)
{
    (void)arg;
    demo_set_name("path-worker");
    if (g_cpu >= 0) {
        demo_pin_cpu(g_cpu);
    }
    demo_set_prio(g_worker_prio);
    for (;;) {
        pthread_mutex_lock(&g_lock);
        while (!g_pending && !demo_quit) {
            pthread_cond_wait(&g_req, &g_lock);
        }
        g_pending = 0;
        pthread_mutex_unlock(&g_lock);
        if (demo_quit) {
            break;
        }
        burn_us(g_work_us);                    /* compute the path request */
        pthread_mutex_lock(&g_lock);
        g_finished = 1;
        pthread_cond_signal(&g_done);
        pthread_mutex_unlock(&g_lock);
    }
    return NULL;
}

static void usage(void)
{
    fprintf(stderr,
        "usage: cv_offload [-p prio] [-P period_us] [-b budget_us] [-w work_us] [-W worker_prio]\n"
        "                  [-c cpu] [-d seconds] [-v]\n"
        "  -W prio  worker thread priority (default 20: the fault; 60 = the fix)\n");
}

int main(int argc, char **argv)
{
    int prio = 60, opt;
    uint32_t period_us = 1000, budget_us = 800;
    long duration_s = 0;
    while ((opt = getopt(argc, argv, "p:P:b:w:W:c:d:vh")) != -1) {
        switch (opt) {
        case 'p': prio = (int)demo_arg_long("-p", optarg, 1, 254); break;
        case 'P': period_us = (uint32_t)demo_arg_long("-P", optarg, 100, 10000000); break;
        case 'b': budget_us = (uint32_t)demo_arg_long("-b", optarg, 1, 10000000); break;
        case 'w': g_work_us = (uint32_t)demo_arg_long("-w", optarg, 0, 1000000); break;
        case 'W': g_worker_prio = (int)demo_arg_long("-W", optarg, 1, 254); break;
        case 'c': g_cpu = (int)demo_arg_long("-c", optarg, -1, 31); break;
        case 'd': duration_s = demo_arg_long("-d", optarg, 0, 86400); break;
        case 'v': break;
        default: usage(); return opt == 'h' ? EXIT_SUCCESS : EXIT_FAILURE;
        }
    }
    demo_install_signals();
    burn_calibrate();
    demo_setup("planner", g_cpu, prio);

    pthread_t wt;
    if (pthread_create(&wt, NULL, worker, NULL) != 0) {
        perror("cv_offload: pthread_create");
        return EXIT_FAILURE;
    }
    int h;
    if (ddoc_init() != 0 || (h = ddoc_register("cv_planner", budget_us)) < 0) {
        fprintf(stderr, "cv_offload: libddoc: %s\n", strerror(errno));
        return EXIT_FAILURE;
    }
    /* one-shot high-resolution timer re-armed every period (see ctrl_loop.c) */
    int chid = ChannelCreate(_NTO_CHF_PRIVATE);
    int tcoid = ConnectAttach(0, 0, chid, _NTO_SIDE_CHANNEL, 0);
    struct sigevent ev;
    SIGEV_PULSE_INIT(&ev, tcoid, prio, PULSE_TICK, 0);
    timer_t timer;
    if (chid == -1 || tcoid == -1 || timer_create(CLOCK_MONOTONIC, &ev, &timer) == -1) {
        fprintf(stderr, "cv_offload: timer setup: %s\n", strerror(errno));
        return EXIT_FAILURE;
    }
    struct itimerspec its;
    memset(&its, 0, sizeof its);
    its.it_value.tv_nsec = 1;
    (void)timer_settime(timer, TIMER_TOLERANCE, &its, NULL);

    printf("cv_offload: planner prio %d, period %u us, budget %u us; path-worker prio %d, %u us "
           "per request (handoff by condition variable)\n", prio, period_us, budget_us,
           g_worker_prio, g_work_us);
    fflush(stdout);
    const uint64_t period_ns = (uint64_t)period_us * 1000u;
    uint64_t release_ns = mono_ns() + 10u * period_ns;
    const uint64_t t_end = duration_s ? mono_ns() + (uint64_t)duration_s * 1000000000u : 0;

    while (!demo_quit) {
        release_ns += period_ns;
        memset(&its, 0, sizeof its);
        its.it_value.tv_sec = (time_t)(release_ns / 1000000000u);
        its.it_value.tv_nsec = (long)(release_ns % 1000000000u);
        if (timer_settime(timer, TIMER_ABSTIME, &its, NULL) == -1) {
            break;
        }
        struct _pulse p;
        if (MsgReceivePulse(chid, &p, sizeof p, NULL) == -1) {
            if (errno == EINTR) {
                continue;
            }
            break;
        }
        const uint64_t cyc = ClockCycles(), now = mono_ns();
        const uint64_t lag = now > release_ns ? (now - release_ns) * demo_cps() / 1000000000u : 0;
        ddoc_cycle_begin_at(h, lag < cyc ? cyc - lag : cyc);

        pthread_mutex_lock(&g_lock);
        g_pending = 1;
        g_finished = 0;
        pthread_cond_signal(&g_req);             /* hand the request to the worker */
        while (!g_finished && !demo_quit) {
            pthread_cond_wait(&g_done, &g_lock); /* ... and wait for its result */
        }
        pthread_mutex_unlock(&g_lock);
        burn_us(100);                            /* finish the plan */

        (void)ddoc_cycle_end(h);
        if (t_end && mono_ns() >= t_end) {
            break;
        }
    }
    struct ddoc_totals t;
    ddoc_get_totals(h, &t);
    ddoc_shutdown();
    printf("cv_planner: done: cycles=%" PRIu64 " misses=%" PRIu64 " (%.2f%%) max=%" PRIu32
           "us budget=%" PRIu32 "us\n", t.cycles, t.misses,
           t.cycles ? 100.0 * (double)t.misses / (double)t.cycles : 0.0, t.max_us, budget_us);
    demo_quit = 1;
    pthread_mutex_lock(&g_lock);
    pthread_cond_signal(&g_req);
    pthread_mutex_unlock(&g_lock);
    pthread_join(wt, NULL);
    timer_delete(timer);
    return EXIT_SUCCESS;
}
