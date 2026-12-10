/*
 * demo_common.h - helpers shared by the Deadline Doctor demo workload.
 *
 * Demo story (automotive): a 1 kHz brake-by-wire style control loop
 * (ctrl_loop, prio 60) asks a wheel-speed sensor server (sensor_srv) for a
 * reading every period over QNX native message passing.  Background load
 * (hog, bulk_client) creates the classic real-time failure modes.
 *
 * SPDX-License-Identifier: MIT
 */
#ifndef DEMO_COMMON_H
#define DEMO_COMMON_H

#include <signal.h>
#include <stdint.h>
#include <sys/iomsg.h>

/* ---- sensor_srv protocol (native QNX messages) ---------------------- */

#define SENSOR_DEFAULT_NAME   "ddoc_sensor"     /* /dev/name/local/ddoc_sensor */

/* Message types above _IO_MAX so they never collide with system (_IO_*)
 * messages that also arrive on a name_attach()ed channel. */
#define SENSOR_MSG_READ       (_IO_MAX + 0x100)

struct sensor_req {
    uint16_t type;        /* SENSOR_MSG_READ */
    uint16_t subtype;     /* 0 */
    uint32_t seq;
    uint32_t work_us;     /* 0 = server default; bulk_client asks for more */
};

struct sensor_reply {
    uint32_t seq;
    int32_t  wheel_speed_mrpm; /* fake reading */
    int32_t  server_prio;      /* priority the server ran at while serving */
    int32_t  client_prio;      /* sender priority as seen by the kernel */
};

/* ---- process / thread setup ------------------------------------------ */

extern volatile sig_atomic_t demo_quit;

void demo_install_signals(void);
int  demo_pin_cpu(int cpu);                 /* ThreadCtl(_NTO_TCTL_RUNMASK) */
int  demo_set_prio(int prio);               /* SCHED_FIFO, calling thread */
int  demo_cur_prio(void);                   /* effective (possibly inherited) prio */
void demo_set_name(const char *name);       /* pthread_setname_np, shows in traces */
void demo_setup(const char *name, int cpu, int prio); /* all of the above, fatal on error */

/* ---- time & busy work ----------------------------------------------- */

uint64_t demo_cps(void);                    /* ClockCycles() per second */
uint64_t demo_us_to_cycles(uint64_t us);
double   demo_cycles_to_us(uint64_t cycles);

/*
 * burn_us(): a fixed amount of *CPU work* (iteration count), calibrated
 * once against ClockCycles().  If the thread is preempted mid-way the call
 * takes longer in wall-clock time - which is exactly what we want: the
 * analyzer must see the preemption, not have it absorbed by a wall-clock
 * spin.
 */
void burn_calibrate(void);
void burn_us(uint32_t us);

/* spin_wall_us(): occupy the CPU for a wall-clock duration (used by hog). */
void spin_wall_us(uint32_t us);

/* Parse helpers: exit with usage on bad input. */
long demo_arg_long(const char *opt, const char *s, long min, long max);

#endif /* DEMO_COMMON_H */
