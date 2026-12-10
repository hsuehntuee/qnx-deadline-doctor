/*
 * hog - periodic CPU burner (e.g. a diagnostics / logging / ML task that
 * was given "a bit more priority" than it should have).
 *
 * Burns the CPU for -b ms (wall clock) every -i ms at SCHED_FIFO -p.
 *   prio 30 (default): below the control loop, above sensor_srv's own
 *                      priority -> harmless with priority inheritance,
 *                      causes PRIORITY_INVERSION when sensor_srv runs -F.
 *   prio 70:           above the control loop -> PREEMPTION.
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include <sys/neutrino.h>

#include "demo_common.h"

static void usage(const char *prog, FILE *f)
{
    fprintf(f,
        "usage: %s [-p prio] [-b burst_ms] [-i interval_ms] [-c cpu] [-d seconds] [-v]\n"
        "Periodic CPU burner for the Deadline Doctor demo.\n"
        "  -p prio     SCHED_FIFO priority                (default 30)\n"
        "  -b ms       busy time per burst                (default 2)\n"
        "  -i ms       burst period                       (default 10)\n"
        "  -c cpu      pin to CPU (-1 = no pinning)       (default 0)\n"
        "  -d sec      run time, 0 = until SIGINT/SIGTERM (default 0)\n"
        "  -v          print a line per 100 bursts\n",
        prog);
}

int main(int argc, char *argv[])
{
    int prio = 30, cpu = 0, verbose = 0;
    long burst_ms = 2, interval_ms = 10, duration_s = 0;
    int opt;

    while ((opt = getopt(argc, argv, "p:b:i:c:d:vh")) != -1) {
        switch (opt) {
        case 'p': prio = (int)demo_arg_long("-p", optarg, 1, 254); break;
        case 'b': burst_ms = demo_arg_long("-b", optarg, 1, 10000); break;
        case 'i': interval_ms = demo_arg_long("-i", optarg, 1, 600000); break;
        case 'c': cpu = (int)demo_arg_long("-c", optarg, -1, 31); break;
        case 'd': duration_s = demo_arg_long("-d", optarg, 0, 86400); break;
        case 'v': verbose = 1; break;
        case 'h': usage(argv[0], stdout); return EXIT_SUCCESS;
        default:  usage(argv[0], stderr); return EXIT_FAILURE;
        }
    }
    if (burst_ms >= interval_ms) {
        fprintf(stderr, "hog: burst (%ld ms) must be shorter than interval (%ld ms) - "
                "a 100%% FIFO hog would lock up the CPU\n", burst_ms, interval_ms);
        return EXIT_FAILURE;
    }

    demo_install_signals();
    demo_setup("hog", cpu, prio);

    printf("hog: prio %d, %ld ms burst every %ld ms on CPU %d\n", prio, burst_ms, interval_ms, cpu);
    fflush(stdout);

    struct timespec next;
    clock_gettime(CLOCK_MONOTONIC, &next);
    const time_t t_stop = duration_s ? next.tv_sec + duration_s : 0;
    unsigned long bursts = 0;

    while (!demo_quit) {
        spin_wall_us((uint32_t)(burst_ms * 1000));
        bursts++;
        if (verbose && bursts % 100 == 0) {
            printf("hog: %lu bursts\n", bursts);
            fflush(stdout);
        }

        /* absolute-time sleep: no drift, no catch-up storms */
        next.tv_nsec += (interval_ms % 1000) * 1000000L;
        next.tv_sec += interval_ms / 1000;
        if (next.tv_nsec >= 1000000000L) {
            next.tv_nsec -= 1000000000L;
            next.tv_sec++;
        }
        struct timespec now;
        clock_gettime(CLOCK_MONOTONIC, &now);
        if (now.tv_sec > next.tv_sec || (now.tv_sec == next.tv_sec && now.tv_nsec > next.tv_nsec)) {
            next = now;          /* overran: restart the schedule from now */
        }
        int rc = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);
        if (rc != 0 && rc != EINTR) {
            fprintf(stderr, "hog: clock_nanosleep: %s\n", strerror(rc));
            break;
        }
        if (t_stop && next.tv_sec >= t_stop) {
            break;
        }
    }
    printf("hog: exit after %lu bursts\n", bursts);
    return EXIT_SUCCESS;
}
