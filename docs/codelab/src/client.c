#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <sys/neutrino.h>
#include <sys/trace.h>
#include "common.h"

int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "usage: client <server_pid> <chid>\n"); return 1; }
    int coid = ConnectAttach(0, atoi(argv[1]), atoi(argv[2]), _NTO_SIDE_CHANNEL, 0);
    if (coid == -1) { perror("ConnectAttach"); return 1; }

    const unsigned budget_us = 500;
    unsigned cycles = 0, misses = 0, worst = 0;
    struct timespec next;
    clock_gettime(CLOCK_MONOTONIC, &next);

    while (cycles < 5000) {                       /* 5 seconds */
        next.tv_nsec += 1000000;                  /* +1 ms */
        if (next.tv_nsec >= 1000000000) { next.tv_nsec -= 1000000000; next.tv_sec++; }
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);

        uint64_t t0 = ClockCycles();
        int req = cycles, value;
        MsgSend(coid, &req, sizeof req, &value, sizeof value);
        spin_us(100);                             /* "compute brake pressure" */
        unsigned us = (unsigned)cycles_to_us(ClockCycles() - t0);

        cycles++;
        if (us > worst) worst = us;
        if (us > budget_us) {
            misses++;
            if (misses == 1) TraceEvent(_NTO_TRACE_INSERTUSRSTREVENT, 100, "DEADLINE MISS");
        }
    }
    printf("client: cycles=%u misses=%u worst=%uus (budget %uus)\n", cycles, misses, worst, budget_us);
    return 0;
}
