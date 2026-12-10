/*
 * av_node.c - a small automated-driving pipeline for the Deadline Doctor demo.
 *
 * One source, four programs (the Makefile builds it with -DAV_ROLE=...):
 *
 *   av_sensor    prio 50, every 5 ms: sends a lidar/radar packet to av_fusion (MsgSend)
 *   av_fusion    prio 20, server: acknowledges each frame, then 1.5 ms of preprocessing
 *                and an update of the shared world model inside its mutex (0.4 ms)
 *   av_control   prio 60, 1 kHz, instrumented with libddoc: reads the world model
 *                (same mutex), plans, sends a command to av_actuator (MsgSend)
 *   av_actuator  prio 55, server: applies the command (50 us)
 *
 * The world model lives in shared memory (shm_open "/ddoc_world") and is protected by
 * a process-shared pthread mutex.  QNX mutexes use priority inheritance by default
 * (PTHREAD_PRIO_INHERIT).  The injected fault, `av_fusion -N`, creates the mutex with
 * PTHREAD_PRIO_NONE - the kind of change that slips in when init code is copied from
 * a generic POSIX example.  Then a medium-priority job (`hog`, a diagnostics upload)
 * can preempt av_fusion while it holds the lock, and the 1 kHz control loop waits
 * behind a priority-20 process: a priority inversion through a mutex.
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <pthread.h>
#include <semaphore.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/dispatch.h>
#include <sys/mman.h>
#include <sys/neutrino.h>

#include "ddoc/ddoc.h"
#include "demo_common.h"

#define ROLE_SENSOR   1
#define ROLE_FUSION   2
#define ROLE_CONTROL  3
#define ROLE_ACTUATOR 4
#ifndef AV_ROLE
#error "build with -DAV_ROLE=ROLE_..."
#endif

#define WORLD_SHM      "/ddoc_world"
#define FUSION_NAME    "av_fusion"
#define ACTUATOR_NAME  "av_actuator"
#define AV_MSG_FRAME   (_IO_MAX + 0x200)
#define AV_MSG_CMD     (_IO_MAX + 0x201)
#define PULSE_TICK     (_PULSE_CODE_MINAVAIL + 1)

struct world {
    pthread_mutex_t lock;
    volatile int    ready;
    uint32_t        frame;          /* last fused frame */
    int32_t         obstacles[64];
};

struct av_msg {
    uint16_t type;
    uint16_t subtype;
    uint32_t seq;
    int32_t  data[8];
};

static uint64_t mono_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000u + (uint64_t)ts.tv_nsec;
}

static struct world *map_world(int create, int prio_none)
{
    int fd = shm_open(WORLD_SHM, create ? (O_RDWR | O_CREAT) : O_RDWR, 0666);
    if (fd == -1) {
        return NULL;
    }
    if (create && ftruncate(fd, sizeof(struct world)) == -1) {
        close(fd);
        return NULL;
    }
    struct world *w = mmap(NULL, sizeof *w, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (w == MAP_FAILED) {
        return NULL;
    }
    if (create) {
        pthread_mutexattr_t a;
        pthread_mutexattr_init(&a);
        pthread_mutexattr_setpshared(&a, PTHREAD_PROCESS_SHARED);
        /* The fault under test: PTHREAD_PRIO_NONE switches off QNX's default
         * priority inheritance for this mutex. */
        pthread_mutexattr_setprotocol(&a, prio_none ? PTHREAD_PRIO_NONE : PTHREAD_PRIO_INHERIT);
        pthread_mutex_init(&w->lock, &a);
        pthread_mutexattr_destroy(&a);
        w->frame = 0;
        w->ready = 1;
    }
    return w;
}

static struct world *wait_world(void)
{
    for (int i = 0; i < 100 && !demo_quit; i++) {
        struct world *w = map_world(0, 0);
        if (w != NULL && w->ready) {
            return w;
        }
        usleep(50000);
    }
    return NULL;
}

static int open_server(const char *name)
{
    for (int i = 0; i < 100 && !demo_quit; i++) {
        int coid = name_open(name, 0);
        if (coid != -1) {
            return coid;
        }
        usleep(50000);
    }
    return -1;
}

/*
 * Serve messages of one type on a name_attach()ed channel; `work` handles each.
 * reply_first: acknowledge before working (fusion: the sensor must not wait for the
 * fusion work - and the work then runs at fusion's own priority, not at the
 * sensor's priority inherited through the message).
 */
static int serve(const char *name, uint16_t type, void (*work)(struct av_msg *m), int reply_first)
{
    name_attach_t *att = name_attach(NULL, name, 0);
    if (att == NULL) {
        fprintf(stderr, "%s: name_attach: %s\n", name, strerror(errno));
        return EXIT_FAILURE;
    }
    while (!demo_quit) {
        struct av_msg m;
        int rcvid = MsgReceive(att->chid, &m, sizeof m, NULL);
        if (rcvid == -1) {
            if (errno == EINTR) {
                continue;
            }
            break;
        }
        if (rcvid == 0) {                       /* pulse: disconnects etc. */
            struct _pulse *p = (struct _pulse *)&m;
            if (p->code == _PULSE_CODE_DISCONNECT) {
                ConnectDetach(p->scoid);
            }
            continue;
        }
        if (m.type == _IO_CONNECT) {            /* name_open() handshake */
            MsgReply(rcvid, EOK, NULL, 0);
            continue;
        }
        if (m.type != type) {
            MsgError(rcvid, ENOSYS);
            continue;
        }
        if (reply_first) {
            MsgReply(rcvid, EOK, &m, sizeof m);
            work(&m);
        } else {
            work(&m);
            MsgReply(rcvid, EOK, &m, sizeof m);
        }
    }
    name_detach(att, 0);
    return EXIT_SUCCESS;
}

/* ------------------------------------------------------------------ roles */
static uint32_t opt_work_us, opt_crit_us;
static struct world *g_world;

/*
 * Fusion is split like a real node: the receive thread acknowledges each packet and
 * hands it to a worker thread that runs at fusion's own priority.  (Doing the work in
 * the receive thread would run it at the sensor's priority: a QNX server keeps the
 * priority it inherited from a client until its next MsgReceive(), even after replying.)
 */
static sem_t           frames;                  /* packets waiting for the worker */
static volatile uint32_t frame_seq;
static int             fusion_prio, fusion_cpu;

static void fusion_work(struct av_msg *m);

static void *fusion_worker(void *arg)
{
    (void)arg;
    demo_set_name("fusion-worker");
    struct sched_param sp = { .sched_priority = fusion_prio };
    pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);
    demo_pin_cpu(fusion_cpu);                /* -1: not pinned (SMP runs) */
    while (!demo_quit) {
        if (sem_wait(&frames) == -1) {
            continue;
        }
        struct av_msg m = { .seq = frame_seq };
        fusion_work(&m);
    }
    return NULL;
}

static void fusion_enqueue(struct av_msg *m)
{
    frame_seq = m->seq;
    int pending = 0;
    sem_getvalue(&frames, &pending);
    if (pending < 2) {                          /* drop packets if the worker is behind */
        sem_post(&frames);
    }
}

static void fusion_work(struct av_msg *m)
{
    burn_us(opt_work_us);                       /* point-cloud preprocessing */
    pthread_mutex_lock(&g_world->lock);
    burn_us(opt_crit_us);                       /* update the world model */
    g_world->frame = m->seq;
    for (int i = 0; i < 64; i++) {
        g_world->obstacles[i] = (int32_t)(m->seq * 31u + (uint32_t)i);
    }
    pthread_mutex_unlock(&g_world->lock);
}

static void actuator_work(struct av_msg *m)
{
    burn_us(opt_work_us);
    m->data[0] = 0;                             /* ack */
}

static void usage(void)
{
    fprintf(stderr,
        "usage: av_sensor   [-p prio] [-P period_us] [-c cpu] [-d sec]\n"
        "       av_fusion   [-p prio] [-w work_us] [-m crit_us] [-N] [-c cpu]\n"
        "       av_control  [-p prio] [-P period_us] [-b budget_us] [-w work_us] [-c cpu] [-d sec]\n"
        "       av_actuator [-p prio] [-w work_us] [-c cpu]\n"
        "  -N  (fusion) create the world-model mutex with PTHREAD_PRIO_NONE (the fault)\n");
}

int main(int argc, char *argv[])
{
    int role = AV_ROLE, cpu = 0, prio_none = 0, opt;
    int prio = role == ROLE_SENSOR ? 50 : role == ROLE_FUSION ? 20 : role == ROLE_CONTROL ? 60 : 55;
    uint32_t period_us = role == ROLE_SENSOR ? 5000 : 1000, budget_us = 800;
    long duration_s = 0;
    opt_work_us = role == ROLE_FUSION ? 1500 : role == ROLE_CONTROL ? 100 : 50;
    opt_crit_us = 400;

    while ((opt = getopt(argc, argv, "p:P:b:w:m:c:d:Nh")) != -1) {
        switch (opt) {
        case 'p': prio = (int)demo_arg_long("-p", optarg, 1, 254); break;
        case 'P': period_us = (uint32_t)demo_arg_long("-P", optarg, 100, 10000000); break;
        case 'b': budget_us = (uint32_t)demo_arg_long("-b", optarg, 1, 10000000); break;
        case 'w': opt_work_us = (uint32_t)demo_arg_long("-w", optarg, 0, 1000000); break;
        case 'm': opt_crit_us = (uint32_t)demo_arg_long("-m", optarg, 0, 1000000); break;
        case 'c': cpu = (int)demo_arg_long("-c", optarg, -1, 31); break;
        case 'd': duration_s = demo_arg_long("-d", optarg, 0, 86400); break;
        case 'N': prio_none = 1; break;
        default: usage(); return opt == 'h' ? EXIT_SUCCESS : EXIT_FAILURE;
        }
    }
    const char *name = role == ROLE_SENSOR ? "av_sensor" : role == ROLE_FUSION ? "av_fusion"
                     : role == ROLE_CONTROL ? "av_control" : "av_actuator";
    demo_install_signals();
    demo_setup(name, cpu, prio);
    burn_calibrate();

    if (role == ROLE_FUSION) {
        shm_unlink(WORLD_SHM);
        if ((g_world = map_world(1, prio_none)) == NULL) {
            fprintf(stderr, "av_fusion: world model: %s\n", strerror(errno));
            return EXIT_FAILURE;
        }
        printf("av_fusion: prio %d, %u us preprocessing + %u us in the world-model mutex "
               "(protocol %s)\n", prio, opt_work_us, opt_crit_us,
               prio_none ? "PTHREAD_PRIO_NONE - no priority inheritance" : "PTHREAD_PRIO_INHERIT");
        fflush(stdout);
        fusion_prio = prio;
        fusion_cpu = cpu;
        sem_init(&frames, 0, 0);
        pthread_t worker;
        if (pthread_create(&worker, NULL, fusion_worker, NULL) != 0) {
            fprintf(stderr, "av_fusion: worker thread: %s\n", strerror(errno));
            return EXIT_FAILURE;
        }
        int rc = serve(FUSION_NAME, AV_MSG_FRAME, fusion_enqueue, 1);
        shm_unlink(WORLD_SHM);
        return rc;
    }
    if (role == ROLE_ACTUATOR) {
        printf("av_actuator: prio %d, %u us per command\n", prio, opt_work_us);
        fflush(stdout);
        return serve(ACTUATOR_NAME, AV_MSG_CMD, actuator_work, 0);
    }

    /* ---- periodic roles: sensor and control ---- */
    const char *peer = role == ROLE_SENSOR ? FUSION_NAME : ACTUATOR_NAME;
    int coid = open_server(peer);
    if (coid == -1) {
        fprintf(stderr, "%s: name_open(%s): %s\n", name, peer, strerror(errno));
        return EXIT_FAILURE;
    }
    struct world *w = NULL;
    int h = -1;
    if (role == ROLE_CONTROL) {
        if ((w = wait_world()) == NULL) {
            fprintf(stderr, "av_control: world model not available (is av_fusion running?)\n");
            return EXIT_FAILURE;
        }
        if (ddoc_init() != 0 || (h = ddoc_register("av_control", budget_us)) < 0) {
            fprintf(stderr, "av_control: libddoc: %s\n", strerror(errno));
            return EXIT_FAILURE;
        }
    }

    /* one-shot high-resolution timer re-armed every period (see ctrl_loop.c) */
    int chid = ChannelCreate(_NTO_CHF_PRIVATE);
    int tcoid = ConnectAttach(0, 0, chid, _NTO_SIDE_CHANNEL, 0);
    struct sigevent ev;
    SIGEV_PULSE_INIT(&ev, tcoid, prio, PULSE_TICK, 0);
    timer_t timer;
    if (chid == -1 || tcoid == -1 || timer_create(CLOCK_MONOTONIC, &ev, &timer) == -1) {
        fprintf(stderr, "%s: timer setup: %s\n", name, strerror(errno));
        return EXIT_FAILURE;
    }
    struct itimerspec its;
    memset(&its, 0, sizeof its);
    its.it_value.tv_nsec = 1;
    (void)timer_settime(timer, TIMER_TOLERANCE, &its, NULL);

    printf("%s: prio %d, period %u us%s\n", name, prio, period_us,
           role == ROLE_CONTROL ? ", deadline-monitored by libddoc" : "");
    fflush(stdout);
    const uint64_t period_ns = (uint64_t)period_us * 1000u;
    uint64_t release_ns = mono_ns() + 10u * period_ns;
    const uint64_t t_end = duration_s ? mono_ns() + (uint64_t)duration_s * 1000000000u : 0;
    uint32_t seq = 0;
    uint64_t jobs = 0;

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
        if (role == ROLE_CONTROL) {
            const uint64_t cyc = ClockCycles(), now = mono_ns();
            const uint64_t lag = now > release_ns ? (now - release_ns) * demo_cps() / 1000000000u : 0;
            ddoc_cycle_begin_at(h, lag < cyc ? cyc - lag : cyc);

            int32_t snapshot[8];
            pthread_mutex_lock(&w->lock);        /* read the world model */
            memcpy(snapshot, (const void *)w->obstacles, sizeof snapshot);
            pthread_mutex_unlock(&w->lock);
            burn_us(opt_work_us);                /* plan a trajectory */
            struct av_msg m = { .type = AV_MSG_CMD, .seq = ++seq };
            memcpy(m.data, snapshot, sizeof m.data);
            (void)MsgSend(coid, &m, sizeof m, &m, sizeof m);   /* command the actuator */

            (void)ddoc_cycle_end(h);
        } else {
            struct av_msg m = { .type = AV_MSG_FRAME, .seq = ++seq };
            (void)MsgSend(coid, &m, sizeof m, &m, sizeof m);   /* lidar frame to fusion */
        }
        jobs++;
        if (t_end && mono_ns() >= t_end) {
            break;
        }
    }
    if (role == ROLE_CONTROL) {
        struct ddoc_totals t;
        ddoc_get_totals(h, &t);
        ddoc_shutdown();
        printf("av_control: done: cycles=%" PRIu64 " misses=%" PRIu64 " (%.2f%%) max=%" PRIu32
               "us budget=%" PRIu32 "us\n", t.cycles, t.misses,
               t.cycles ? 100.0 * (double)t.misses / (double)t.cycles : 0.0, t.max_us, budget_us);
    } else {
        printf("%s: sent %" PRIu64 " frames\n", name, jobs);
    }
    timer_delete(timer);
    return EXIT_SUCCESS;
}
