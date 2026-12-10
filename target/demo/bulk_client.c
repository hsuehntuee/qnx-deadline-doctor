/*
 * bulk_client - low-priority client that sends "long" requests to
 * sensor_srv (think: a calibration / logging task asking the same server
 * for an expensive operation).
 *
 * Priority inheritance does NOT save the control loop here: when ctrl_loop
 * sends while sensor_srv is busy with a 2 ms bulk request, the kernel
 * boosts the server to prio 60 - but the server still has to finish the
 * bulk request before it can MsgReceive() the control loop's message.
 * The control loop sits SEND-blocked behind it: HEAD_OF_LINE_BLOCKING.
 * (Fixes: a separate high-priority server thread/channel, chunked work, or
 * a server-side priority queue.)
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

#include "demo_common.h"

static void usage(const char *prog, FILE *f)
{
    fprintf(f,
        "usage: %s [-p prio] [-w work_us] [-i interval_us] [-c cpu] [-d seconds] [-s name] [-v]\n"
        "Low-priority bulk client of sensor_srv for the Deadline Doctor demo.\n"
        "  -p prio     SCHED_FIFO priority                (default 10)\n"
        "  -w us       server work requested per message  (default 2000)\n"
        "  -i us       time between requests (end->start)  (default 5000)\n"
        "  -c cpu      pin to CPU (-1 = no pinning)       (default 0)\n"
        "  -d sec      run time, 0 = until SIGINT/SIGTERM (default 0)\n"
        "  -s name     sensor server name                 (default %s)\n"
        "  -v          print a line per 100 requests\n",
        prog, SENSOR_DEFAULT_NAME);
}

int main(int argc, char *argv[])
{
    int prio = 10, cpu = 0, verbose = 0;
    uint32_t work_us = 2000;
    long interval_us = 5000, duration_s = 0;
    const char *sensor = SENSOR_DEFAULT_NAME;
    int opt;

    while ((opt = getopt(argc, argv, "p:w:i:c:d:s:vh")) != -1) {
        switch (opt) {
        case 'p': prio = (int)demo_arg_long("-p", optarg, 1, 254); break;
        case 'w': work_us = (uint32_t)demo_arg_long("-w", optarg, 1, 1000000); break;
        case 'i': interval_us = demo_arg_long("-i", optarg, 0, 60000000); break;
        case 'c': cpu = (int)demo_arg_long("-c", optarg, -1, 31); break;
        case 'd': duration_s = demo_arg_long("-d", optarg, 0, 86400); break;
        case 's': sensor = optarg; break;
        case 'v': verbose = 1; break;
        case 'h': usage(argv[0], stdout); return EXIT_SUCCESS;
        default:  usage(argv[0], stderr); return EXIT_FAILURE;
        }
    }

    demo_install_signals();
    demo_setup("bulk_client", cpu, prio);

    int coid = -1;
    for (int i = 0; i < 50 && !demo_quit && coid == -1; i++) {
        coid = name_open(sensor, 0);
        if (coid == -1) {
            struct timespec ts = { 0, 100000000L };
            nanosleep(&ts, NULL);
        }
    }
    if (coid == -1) {
        fprintf(stderr, "bulk_client: name_open(%s): %s\n", sensor, strerror(errno));
        return EXIT_FAILURE;
    }

    printf("bulk_client: prio %d, %u us requests every %ld us\n", prio, work_us, interval_us);
    fflush(stdout);

    const uint64_t t_end = duration_s ? ClockCycles() + demo_cps() * (uint64_t)duration_s : 0;
    uint32_t seq = 0;
    uint64_t sent = 0;

    while (!demo_quit) {
        struct sensor_req req = { .type = SENSOR_MSG_READ, .seq = ++seq, .work_us = work_us };
        struct sensor_reply rep;
        if (MsgSend(coid, &req, sizeof req, &rep, sizeof rep) == -1) {
            if (errno == EINTR) {
                continue;
            }
            fprintf(stderr, "bulk_client: MsgSend: %s\n", strerror(errno));
            break;
        }
        sent++;
        if (verbose && sent % 100 == 0) {
            printf("bulk_client: %" PRIu64 " requests (server ran at prio %d for our prio %d)\n",
                   sent, (int)rep.server_prio, (int)rep.client_prio);
            fflush(stdout);
        }
        if (interval_us > 0) {
            struct timespec ts = { interval_us / 1000000L, (interval_us % 1000000L) * 1000L };
            while (nanosleep(&ts, &ts) == -1 && errno == EINTR && !demo_quit) {
            }
        }
        if (t_end && ClockCycles() >= t_end) {
            break;
        }
    }

    name_close(coid);
    printf("bulk_client: exit after %" PRIu64 " requests\n", sent);
    return EXIT_SUCCESS;
}
