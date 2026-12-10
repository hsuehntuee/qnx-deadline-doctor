/*
 * ddoc_proto.h - Deadline Doctor wire contract (QNX 8.0)
 *
 * Shared by libddoc (lib/ddoc.c), the ddocd resource manager (ddocd/) and,
 * by documentation, the host analyzer (host/).
 *
 * Two channels carry information off a measured thread:
 *
 *  1. Kernel trace user events (TraceEvent(_NTO_TRACE_INSERTSUSEREVENT ...)).
 *     These are timestamped by the kernel in the same time base (ClockCycles)
 *     as the scheduler / message-passing events, which is what lets the host
 *     reconstruct *why* a job was late.
 *
 *  2. devctl() messages to /dev/ddoc.  devctl() is a QNX native synchronous
 *     message (MsgSend under the hood), so the ddocd thread that handles it
 *     runs at the sender's priority (priority inheritance) - a prio-60 control
 *     loop reporting a miss is serviced at prio 60, not at ddocd's own priority.
 *
 * SPDX-License-Identifier: MIT
 */
#ifndef DDOC_PROTO_H
#define DDOC_PROTO_H

#include <stdint.h>
#include <devctl.h>
#include <sys/neutrino.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Path the resource manager registers in the pathname space. */
#define DDOC_DEFAULT_PATH      "/dev/ddoc"
#define DDOC_DEFAULT_SNAPDIR   "/tmp/ddoc"

#define DDOC_NAME_MAX          32   /* incl. terminating NUL */
#define DDOC_HIST_BUCKETS      24   /* bucket k: elapsed in [2^k, 2^(k+1)) us; 0 us -> bucket 0 */

/* ------------------------------------------------------------------------ */
/* 1. Trace user-event codes                          */
/*    All within _NTO_TRACE_USERFIRST.._NTO_TRACE_USERLAST.                  */
/* ------------------------------------------------------------------------ */
#define DDOC_EV_CYCLE_BEGIN    900  /* simple: d0 = deadline id, d1 = budget_us   */
#define DDOC_EV_CYCLE_END      901  /* simple: d0 = deadline id, d1 = elapsed_us  */
#define DDOC_EV_MISS           902  /* simple: d0 = deadline id, d1 = elapsed_us  */
#define DDOC_EV_SNAPSHOT       903  /* simple: d0 = snapshot seq, d1 = trigger id */
#define DDOC_EV_RELEASE        904  /* simple: d0 = deadline id, d1 = release lag us:
                                       logged right before CYCLE_BEGIN when the job was
                                       released earlier than it started running */
/*
 * Miss notification as a QNX pulse (libddoc -> ddocd): MsgSendPulse() never blocks,
 * so a real-time thread that has just missed is not delayed by the notification.
 * value = deadline id (12 bits) << 20 | elapsed us (20 bits, saturated).
 * ddocd fills in budget, pid and tid from its registry.  DCMD_DDOC_MISS remains as
 * the fallback (ids that don't fit, or a pulse that can't be sent).
 */
#define DDOC_PULSE_MISS         (_PULSE_CODE_MINAVAIL + 7)
#define DDOC_PULSE_ID_MAX       0xFFFu
#define DDOC_PULSE_VALUE(id, us) ((int)((((uint32_t)(id) & 0xFFFu) << 20) | \
                                        ((us) > 0xFFFFFu ? 0xFFFFFu : (uint32_t)(us))))
#define DDOC_PULSE_ID(v)        ((int32_t)(((uint32_t)(v) >> 20) & 0xFFFu))
#define DDOC_PULSE_US(v)        ((uint32_t)(v) & 0xFFFFFu)

#define DDOC_EV_REGISTER       910  /* string: "id=<n> name=<s> budget_us=<n> pid=<n> tid=<n>" */

/* ------------------------------------------------------------------------ */
/* 2. devctl() payloads                                */
/*    Fixed-size, naturally aligned, no pointers: safe to copy with          */
/*    resmgr_msgread() and identical on x86_64 and aarch64le.                */
/* ------------------------------------------------------------------------ */

/* DCMD_DDOC_REGISTER  in: struct ddoc_reg   out: int32_t id (also in dev_info) */
struct ddoc_reg {
    char     name[DDOC_NAME_MAX];  /* NUL-terminated deadline name            */
    uint32_t budget_us;            /* per-job budget (relative deadline)      */
    int32_t  tid;                  /* measured thread; <=0 -> sender's tid    */
};

/* DCMD_DDOC_REPORT    in: struct ddoc_report  (deltas since last report) */
struct ddoc_report {
    int32_t  id;
    uint32_t cycles;               /* jobs completed in this window           */
    uint32_t misses;               /* of which late                           */
    uint32_t max_us;               /* max elapsed in this window              */
    uint32_t last_us;              /* most recent elapsed                     */
    uint32_t hist[DDOC_HIST_BUCKETS];
};

/* DCMD_DDOC_MISS      in: struct ddoc_miss  (fire-and-forget snapshot trigger) */
struct ddoc_miss {
    int32_t  id;
    uint32_t elapsed_us;
    uint32_t budget_us;
    int32_t  tid;
    uint64_t end_cycles;           /* ClockCycles() at job end                */
};

/*
 * Command numbers.  _DCMD_MISC class, command codes 0xD0.. ("D" for Doctor).
 * __DIOTF = data to and from the device, __DIOT = data to the device only.
 * The struct size is encoded in the dcmd, so a layout change is detectable.
 */
#define DDOC_DCMD_BASE         0x0D0
#define DCMD_DDOC_REGISTER     __DIOTF(_DCMD_MISC, DDOC_DCMD_BASE + 0, struct ddoc_reg)
#define DCMD_DDOC_REPORT       __DIOT (_DCMD_MISC, DDOC_DCMD_BASE + 1, struct ddoc_report)
#define DCMD_DDOC_MISS         __DIOT (_DCMD_MISC, DDOC_DCMD_BASE + 2, struct ddoc_miss)

/* Layout guards: the wire format must not drift between lib and daemon. */
_Static_assert(sizeof(struct ddoc_reg)    == 40,  "ddoc_reg layout changed");
_Static_assert(sizeof(struct ddoc_report) == 116, "ddoc_report layout changed");
_Static_assert(sizeof(struct ddoc_miss)   == 24,  "ddoc_miss layout changed");

#ifdef __cplusplus
}
#endif

#endif /* DDOC_PROTO_H */
