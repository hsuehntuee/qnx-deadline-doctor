/*
 * ctrl_loop - 1 kHz brake-by-wire style control loop (the task under test).
 *
 * Each period:
 *   release (one-shot high-resolution timer, re-armed with TIMER_ABSTIME)
 *   -> ddoc_cycle_begin_at(release)
 *   -> MsgSend(sensor_srv) -> ~100 us compute -> ddoc_cycle_end
 *
 * The deadline is measured from each job's *release*, so time spent READY
 * before the job got the CPU (preemption) or still finishing the previous,
 * overrunning job counts against it, as it does for a real periodic task.
 * Releases use a high-resolution timer (TIMER_TOLERANCE below the tick).
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include <sys/dispatch.h>
#include <sys/neutrino.h>
#include <sys/procmgr.h>

#include "ddoc/ddoc.h"
#include "demo_common.h"

#define PULSE_CODE_TICK  (_PULSE_CODE_MINAVAIL + 1)


/* CLOCK_MONOTONIC as nanoseconds */
static uint64_t mono_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000u + (uint64_t)ts.tv_nsec;
}

static void usage(const char *prog, FILE *f)
{
    fprintf(f,
        "usage: %s [-p prio] [-P period_us] [-b budget_us] [-w compute_us] [-c cpu]\n"
        "          [-d seconds] [-n name] [-s sensor] [-N] [-S] [-v]\n"
        "Periodic control loop instrumented with libddoc.\n"
        "  -p prio     SCHED_FIFO priority                (default 60)\n"
        "  -P us       period                             (default 1000)\n"
        "  -b us       deadline budget per job            (default 500)\n"
        "  -w us       CPU work per job after the sensor read (default 100)\n"
        "  -c cpu      pin to CPU (-1 = no pinning)       (default 0)\n"
        "  -d sec      run time, 0 = until SIGINT/SIGTERM (default 0)\n"
        "  -n name     deadline name                      (default ctrl_loop)\n"
        "  -s name     sensor server name                 (default %s)\n"
        "  -N          no sensor (pure compute loop)\n"
        "  -S          measure each job from when it starts running, not from its\n"
        "              timer release (hides release delay caused by preemption)\n"
        "  -v          print a status line every second\n",
        prog, SENSOR_DEFAULT_NAME);
}

int main(int argc, char *argv[])
{
    int prio = 60, cpu = 0, verbose = 0, no_sensor = 0, from_start = 0;
    uint32_t period_us = 1000, budget_us = 500, compute_us = 100;
    long duration_s = 0;
    const char *name = "ctrl_loop";
    const char *sensor = SENSOR_DEFAULT_NAME;
    int opt;

    while ((opt = getopt(argc, argv, "p:P:b:w:c:d:n:s:NSvh")) != -1) {
        switch (opt) {
        case 'p': prio = (int)demo_arg_long("-p", optarg, 1, 254); break;
        case 'P': period_us = (uint32_t)demo_arg_long("-P", optarg, 100, 10000000); break;
        case 'b': budget_us = (uint32_t)demo_arg_long("-b", optarg, 1, 10000000); break;
        case 'w': compute_us = (uint32_t)demo_arg_long("-w", optarg, 0, 10000000); break;
        case 'c': cpu = (int)demo_arg_long("-c", optarg, -1, 31); break;
        case 'd': duration_s = demo_arg_long("-d", optarg, 0, 86400); break;
        case 'n': name = optarg; break;
        case 's': sensor = optarg; break;
        case 'N': no_sensor = 1; break;
        case 'S': from_start = 1; break;
        case 'v': verbose = 1; break;
        case 'h': usage(argv[0], stdout); return EXIT_SUCCESS;
        default:  usage(argv[0], stderr); return EXIT_FAILURE;
        }
    }

    demo_install_signals();
    demo_setup("ctrl_loop", cpu, prio);
    burn_calibrate();

    /* Register from *this* thread: libddoc records the calling tid. */
    if (ddoc_init() != 0) {
        fprintf(stderr, "ctrl_loop: ddoc_init: %s\n", strerror(errno));
        return EXIT_FAILURE;
    }
    int h = ddoc_register(name, budget_us);
    if (h < 0) {
        fprintf(stderr, "ctrl_loop: ddoc_register: %s\n", strerror(errno));
        return EXIT_FAILURE;
    }

    /* Connect to the sensor server (it may still be starting). */
    int scoid = -1;
    if (!no_sensor) {
        for (int i = 0; i < 50 && !demo_quit; i++) {
            scoid = name_open(sensor, 0);
            if (scoid != -1) {
                break;
            }
            struct timespec ts = { 0, 100000000L };
            nanosleep(&ts, NULL);
        }
        if (scoid == -1) {
            fprintf(stderr, "ctrl_loop: name_open(%s): %s (is sensor_srv running?)\n",
                    sensor, strerror(errno));
            return EXIT_FAILURE;
        }
    }

    /*
     * Periodic release.  Job k is released at exactly release_ns = t0 + k * period on
     * CLOCK_MONOTONIC, and its deadline is measured from that instant: time spent
     * READY before the job got the CPU (preemption), or still finishing the previous,
     * overrunning job, counts against it, as it does for a real periodic task.
     *
     * The release is a one-shot POSIX timer re-armed for every job with TIMER_ABSTIME,
     * delivered as a pulse to a private channel (the pulse carries our priority).
     * One arm gives one pulse; if the release time has already passed (overrun), the
     * timer fires at once.  Measured on QNX 8.0 under QEMU, two other designs failed:
     *  - a periodic timer: after a stall several expiries arrive as ONE pulse, and its
     *    expiry grid has its own phase, so a job's release time can't be recovered;
     *  - clock_nanosleep(): rounded up to the clock tick even with a fine
     *    procmgr_timer_tolerance(), releases ~0.5 ms late on average.
     *
     * High resolution (QNX Programmer's Guide, "Tolerant and high-resolution timers"):
     * a timer tolerance below the tick size makes the kernel program the timer
     * hardware for each expiry instead of rounding it up to the next clock tick.
     * Needs PROCMGR_AID_HIGH_RESOLUTION_TIMER (root has it by default).
     */
    int chid = ChannelCreate(_NTO_CHF_PRIVATE);
    if (chid == -1) {
        fprintf(stderr, "ctrl_loop: ChannelCreate: %s\n", strerror(errno));
        return EXIT_FAILURE;
    }
    int coid = ConnectAttach(0, 0, chid, _NTO_SIDE_CHANNEL, 0);
    if (coid == -1) {
        fprintf(stderr, "ctrl_loop: ConnectAttach: %s\n", strerror(errno));
        return EXIT_FAILURE;
    }
    struct sigevent ev;
    SIGEV_PULSE_INIT(&ev, coid, prio, PULSE_CODE_TICK, 0);
    timer_t timer;
    if (timer_create(CLOCK_MONOTONIC, &ev, &timer) == -1) {
        fprintf(stderr, "ctrl_loop: timer_create: %s\n", strerror(errno));
        return EXIT_FAILURE;
    }
    struct itimerspec its;
    memset(&its, 0, sizeof its);
    its.it_value.tv_nsec = 1;
    if (timer_settime(timer, TIMER_TOLERANCE, &its, NULL) == -1) {
        fprintf(stderr, "ctrl_loop: high-resolution timer unavailable (%s); "
                "releases are rounded to the clock tick\n", strerror(errno));
    }
    const uint64_t period_ns = (uint64_t)period_us * 1000u;
    uint64_t release_ns = mono_ns() + 10u * period_ns;

    printf("ctrl_loop: prio %d, period %u us, budget %u us, compute %u us, sensor %s, "
           "deadline id %" PRId32 " (%s)\n",
           prio, period_us, budget_us, compute_us, no_sensor ? "none" : sensor,
           ddoc_deadline_id(h), ddoc_connected() ? "ddocd connected" : "trace-only");
    fflush(stdout);

    const uint64_t t_start = ClockCycles();
    const uint64_t t_end = duration_s ? t_start + demo_cps() * (uint64_t)duration_s : 0;
    uint64_t next_print = t_start + demo_cps();
    uint32_t seq = 0;
    int send_errors = 0;
    uint64_t prev_misses = 0;

    while (!demo_quit) {
        release_ns += period_ns;
        memset(&its, 0, sizeof its);           /* one-shot: no interval */
        its.it_value.tv_sec = (time_t)(release_ns / 1000000000u);
        its.it_value.tv_nsec = (long)(release_ns % 1000000000u);
        if (timer_settime(timer, TIMER_ABSTIME, &its, NULL) == -1) {
            fprintf(stderr, "ctrl_loop: timer_settime: %s\n", strerror(errno));
            break;
        }
        struct _pulse pulse;
        int got = 0;
        while (!demo_quit) {
            if (MsgReceivePulse(chid, &pulse, sizeof pulse, NULL) == -1) {
                if (errno == EINTR) {
                    continue;
                }
                fprintf(stderr, "ctrl_loop: MsgReceivePulse: %s\n", strerror(errno));
                break;
            }
            if (pulse.code == PULSE_CODE_TICK) {
                got = 1;
                break;
            }
        }
        if (!got) {
            break;
        }

        /* ---------------- one job ---------------- */
        if (from_start) {
            ddoc_cycle_begin(h);
        } else {
            /* only the short lag is converted between the two clocks */
            const uint64_t cyc = ClockCycles();
            const uint64_t now = mono_ns();
            const uint64_t lag = now > release_ns
                ? (now - release_ns) * demo_cps() / 1000000000u : 0;
            ddoc_cycle_begin_at(h, lag < cyc ? cyc - lag : cyc);
        }

        if (scoid != -1) {
            struct sensor_req req = { .type = SENSOR_MSG_READ, .seq = ++seq, .work_us = 0 };
            struct sensor_reply rep;
            /*
             * Synchronous send: we are SEND-blocked until sensor_srv
             * receives, then REPLY-blocked until it replies.  With
             * priority inheritance the server does this work at our prio.
             */
            if (MsgSend(scoid, &req, sizeof req, &rep, sizeof rep) == -1 && send_errors++ < 3) {
                fprintf(stderr, "ctrl_loop: MsgSend: %s\n", strerror(errno));
            }
        }
        burn_us(compute_us);

        (void)ddoc_cycle_end(h);
        /* ------------------------------------------ */

        uint64_t now = ClockCycles();
        if (verbose && now >= next_print) {
            struct ddoc_totals t;
            ddoc_get_totals(h, &t);
            printf("ctrl_loop: cycles=%" PRIu64 " misses=%" PRIu64 " (+%" PRIu64 ") "
                   "max=%" PRIu32 "us last=%" PRIu32 "us\n",
                   t.cycles, t.misses, t.misses - prev_misses, t.max_us, t.last_us);
            fflush(stdout);
            prev_misses = t.misses;
            next_print = now + demo_cps();
        }
        if (t_end && now >= t_end) {
            break;
        }
    }

    struct ddoc_totals t;
    ddoc_get_totals(h, &t);
    ddoc_shutdown();
    if (scoid != -1) {
        name_close(scoid);
    }
    timer_delete(timer);
    ConnectDetach(coid);
    ChannelDestroy(chid);

    printf("ctrl_loop: done: cycles=%" PRIu64 " misses=%" PRIu64 " (%.2f%%) max=%" PRIu32 "us "
           "budget=%" PRIu32 "us\n",
           t.cycles, t.misses, t.cycles ? 100.0 * (double)t.misses / (double)t.cycles : 0.0,
           t.max_us, budget_us);
    return EXIT_SUCCESS;
}
