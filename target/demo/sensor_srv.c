/*
 * sensor_srv - wheel-speed sensor server (QNX native message passing).
 *
 * A single-threaded server registered with name_attach("ddoc_sensor").
 * Each request costs ~150 us of CPU work.
 *
 * The interesting part is the channel flag:
 *
 *   default  - QNX priority inheritance: while serving a prio-60 client the
 *              server thread *runs at 60*, so a prio-30 CPU hog cannot
 *              preempt work done on behalf of the control loop.  If a
 *              message arrives while the server is busy, the kernel also
 *              boosts it so it gets to the waiting high-prio client sooner.
 *
 *   -F       - ChannelCreate(_NTO_CHF_FIXED_PRIORITY): inheritance is
 *              suppressed, the server stays at its own priority (10) while
 *              serving the prio-60 client, and any thread in between (the
 *              prio-30 hog) delays the control loop: textbook priority
 *              inversion.  This is the "bug" Deadline Doctor diagnoses.
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include <sys/dispatch.h>
#include <sys/iomsg.h>
#include <sys/neutrino.h>

#include "demo_common.h"

static void usage(const char *prog, FILE *f)
{
    fprintf(f,
        "usage: %s [-F] [-p prio] [-w work_us] [-c cpu] [-n name] [-v]\n"
        "Wheel-speed sensor server for the Deadline Doctor demo.\n"
        "  -F          create the channel with _NTO_CHF_FIXED_PRIORITY\n"
        "              (disables priority inheritance -> priority inversion)\n"
        "  -p prio     own SCHED_FIFO priority            (default 10)\n"
        "  -w us       default CPU work per request        (default 150)\n"
        "  -c cpu      pin to CPU (-1 = no pinning)        (default 0)\n"
        "  -n name     name_attach() name                  (default %s)\n"
        "  -v          print statistics every 5 s\n",
        prog, SENSOR_DEFAULT_NAME);
}

typedef union {
    uint16_t          type;
    struct _pulse     pulse;
    struct sensor_req req;
} recv_buf_t;

struct stats {
    uint64_t requests;
    uint64_t inverted;       /* served below the client's priority */
    uint64_t work_us;
    int      max_client_prio;
};

static void print_stats(const char *tag, const struct stats *s, int fixed)
{
    printf("sensor_srv[%s]: requests=%" PRIu64 " served_below_client_prio=%" PRIu64
           " (%s) work=%" PRIu64 "us max_client_prio=%d\n",
           tag, s->requests, s->inverted,
           fixed ? "inheritance OFF (-F)" : "inheritance on",
           s->work_us, s->max_client_prio);
    fflush(stdout);
}

int main(int argc, char *argv[])
{
    int fixed = 0, prio = 10, cpu = 0, verbose = 0;
    uint32_t def_work = 150;
    const char *name = SENSOR_DEFAULT_NAME;
    int opt;

    while ((opt = getopt(argc, argv, "Fp:w:c:n:vh")) != -1) {
        switch (opt) {
        case 'F': fixed = 1; break;
        case 'p': prio = (int)demo_arg_long("-p", optarg, 1, 254); break;
        case 'w': def_work = (uint32_t)demo_arg_long("-w", optarg, 0, 1000000); break;
        case 'c': cpu = (int)demo_arg_long("-c", optarg, -1, 31); break;
        case 'n': name = optarg; break;
        case 'v': verbose = 1; break;
        case 'h': usage(argv[0], stdout); return EXIT_SUCCESS;
        default:  usage(argv[0], stderr); return EXIT_FAILURE;
        }
    }

    demo_install_signals();
    demo_setup("sensor_srv", cpu, prio);
    burn_calibrate();

    /*
     * Build the channel ourselves instead of letting name_attach(NULL, ...)
     * create one, so that we control its flags.  DISCONNECT/UNBLOCK match
     * what name_attach() would use; FIXED_PRIORITY is the knob under test.
     */
    unsigned chflags = _NTO_CHF_DISCONNECT | _NTO_CHF_UNBLOCK;
    if (fixed) {
        chflags |= _NTO_CHF_FIXED_PRIORITY;
    }
    int chid = ChannelCreate(chflags);
    if (chid == -1) {
        fprintf(stderr, "sensor_srv: ChannelCreate: %s\n", strerror(errno));
        return EXIT_FAILURE;
    }
    /* dispatch_create_channel() adopts an existing chid (works on QNX 8.0.0)
     * (docs: "the ID of the channel to use ... or -1 to create"). */
    dispatch_t *dpp = dispatch_create_channel(chid, 0);
    if (dpp == NULL) {
        fprintf(stderr, "sensor_srv: dispatch_create_channel: %s\n", strerror(errno));
        return EXIT_FAILURE;
    }
    name_attach_t *att = name_attach(dpp, name, 0);
    if (att == NULL) {
        fprintf(stderr, "sensor_srv: name_attach(%s): %s\n", name, strerror(errno));
        return EXIT_FAILURE;
    }

    printf("sensor_srv: serving /dev/name/local/%s (chid %d) at prio %d, %u us/request, "
           "priority inheritance %s\n",
           name, att->chid, prio, def_work, fixed ? "DISABLED (_NTO_CHF_FIXED_PRIORITY)" : "enabled");
    fflush(stdout);

    struct stats st = { 0 };
    uint64_t last_print = ClockCycles();
    const uint64_t print_every = demo_cps() * 5u;
    uint32_t seq_seen = 0;

    while (!demo_quit) {
        recv_buf_t msg;
        struct _msg_info info;

        int rcvid = MsgReceive(att->chid, &msg, sizeof msg, &info);
        if (rcvid == -1) {
            if (errno == EINTR) {
                continue;
            }
            fprintf(stderr, "sensor_srv: MsgReceive: %s\n", strerror(errno));
            break;
        }

        if (rcvid == 0) {                      /* pulse */
            switch (msg.pulse.code) {
            case _PULSE_CODE_DISCONNECT:
                /* client went away: release its server connection */
                ConnectDetach(msg.pulse.scoid);
                break;
            case _PULSE_CODE_UNBLOCK:
                /* a client wants out of REPLY-blocked; we always reply
                 * within one request, so nothing to do */
                break;
            default:
                break;
            }
            continue;
        }

        if (msg.type == _IO_CONNECT) {         /* name_open() handshake */
            MsgReply(rcvid, EOK, NULL, 0);
            continue;
        }
        if (msg.type != SENSOR_MSG_READ || (size_t)info.msglen < sizeof msg.req) {
            MsgError(rcvid, ENOSYS);
            continue;
        }

        /*
         * The priority we are running at *right now* (inherited unless -F),
         * vs. the sender's priority as reported by the kernel.
         */
        int my_prio = demo_cur_prio();
        st.requests++;
        if (my_prio >= 0 && my_prio < info.priority) {
            st.inverted++;
        }
        if (info.priority > st.max_client_prio) {
            st.max_client_prio = info.priority;
        }

        uint32_t work = msg.req.work_us ? msg.req.work_us : def_work;
        burn_us(work);
        st.work_us += work;
        seq_seen = msg.req.seq;

        struct sensor_reply rep = {
            .seq = msg.req.seq,
            .wheel_speed_mrpm = (int32_t)(850000 + (int32_t)(seq_seen % 1000u) * 7),
            .server_prio = my_prio,
            .client_prio = info.priority,
        };
        if (MsgReply(rcvid, EOK, &rep, sizeof rep) == -1) {
            fprintf(stderr, "sensor_srv: MsgReply: %s\n", strerror(errno));
        }

        if (verbose && ClockCycles() - last_print >= print_every) {
            last_print = ClockCycles();
            print_stats("5s", &st, fixed);
        }
    }

    print_stats("exit", &st, fixed);
    name_detach(att, NAME_FLAG_DETACH_SAVEDPP);
    dispatch_destroy(dpp);
    ChannelDestroy(chid);
    return EXIT_SUCCESS;
}
