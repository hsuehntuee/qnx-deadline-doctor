/*
 * resmgr.c - /dev/ddoc, a QNX resource manager.
 *
 * Why a resource manager?  On QNX every "device" is just a process that
 * registers a pathname with the process manager and answers messages.
 * That gives ddocd, for free:
 *   - a POSIX interface: `cat /dev/ddoc`, `echo snapshot > /dev/ddoc`,
 *     usable from the shell, ssh, scripts, the host tool;
 *   - a typed binary interface (devctl) for libddoc on the same fd;
 *   - client lifetime tracking: when a client process dies the kernel
 *     closes its fds, we get a close and mark its deadlines inactive;
 *   - priority inheritance: each request is serviced at the client's
 *     priority, so a prio-60 control loop's MISS notification is not
 *     stuck behind a prio-10 `cat`.
 *
 * The OCB is extended so that each open() gets a private, consistent JSON
 * snapshot for read(): the document is rendered once at offset 0 and served
 * in chunks, no matter how small the reader's buffer is.
 *
 * SPDX-License-Identifier: MIT
 */
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

/* Extended OCB: must be declared before <sys/iofunc.h>. */
struct ddoc_ocb;
#define IOFUNC_OCB_T struct ddoc_ocb
#include <sys/iofunc.h>
#include <sys/dispatch.h>
#include <sys/neutrino.h>
#include <sys/procmgr.h>

#include "ddocd.h"

struct ddoc_ocb {
    iofunc_ocb_t hdr;      /* must be first: the iofunc layer uses it */
    char        *doc;      /* rendered JSON status (read side) */
    size_t       doc_len;
};

/*
 * The iofunc helpers are declared in terms of the generic OCB; our OCB
 * starts with it, so passing it through void * is the documented way to
 * use an extended OCB with the helper functions.
 * <sys/iofunc.h> maps RESMGR_OCB_T to IOFUNC_OCB_T, so the io_funcs slots accept
 * our struct ddoc_ocb handlers without casts (QNX 8.0.0: builds warning-free).
 */
#define HDR(ocb) ((void *)(ocb))

static resmgr_connect_funcs_t connect_funcs;
static resmgr_io_funcs_t      io_funcs;
static iofunc_attr_t          dev_attr;
static iofunc_mount_t         dev_mount;

/* ------------------------------------------------------------------------ */
/* OCB lifetime                                                              */
/* ------------------------------------------------------------------------ */

static IOFUNC_OCB_T *ddoc_ocb_calloc(resmgr_context_t *ctp, IOFUNC_ATTR_T *attr)
{
    (void)ctp;
    (void)attr;
    return calloc(1, sizeof(struct ddoc_ocb));
}

static void ddoc_ocb_free(IOFUNC_OCB_T *ocb)
{
    /* Last close of this open (explicit close() or process death). */
    st_owner_closed(ocb);
    free(ocb->doc);
    free(ocb);
}

/* attr_lock / attr_unlock / attr_trylock stay NULL: use the iofunc defaults. */
static iofunc_funcs_t ocb_funcs = {
    .nfuncs     = _IOFUNC_NFUNCS,
    .ocb_calloc = ddoc_ocb_calloc,
    .ocb_free   = ddoc_ocb_free,
};

/* ------------------------------------------------------------------------ */
/* read: JSON status                                                         */
/* ------------------------------------------------------------------------ */

static int ddoc_io_read(resmgr_context_t *ctp, io_read_t *msg, RESMGR_OCB_T *ocb)
{
    int status;

    if ((status = iofunc_read_verify(ctp, msg, HDR(ocb), NULL)) != EOK) {
        return status;
    }
    if ((msg->i.xtype & _IO_XTYPE_MASK) != _IO_XTYPE_NONE) {
        return ENOSYS;
    }

    /* (Re)render at offset 0: each fresh read pass sees a fresh document. */
    if (ocb->hdr.offset == 0 || ocb->doc == NULL) {
        size_t len = 0;
        char *doc = st_status_json(&len);
        if (doc == NULL) {
            return ENOMEM;
        }
        free(ocb->doc);
        ocb->doc = doc;
        ocb->doc_len = len;
    }

    size_t off = (size_t)ocb->hdr.offset;
    size_t avail = off < ocb->doc_len ? ocb->doc_len - off : 0;
    size_t want = (size_t)_IO_READ_GET_NBYTES(msg);
    size_t nbytes = avail < want ? avail : want;

    _IO_SET_READ_NBYTES(ctp, nbytes);
    if (nbytes == 0) {
        return _RESMGR_NPARTS(0);           /* EOF */
    }
    SETIOV(ctp->iov, ocb->doc + off, nbytes);
    ocb->hdr.offset += (off_t)nbytes;
    ocb->hdr.attr->flags |= IOFUNC_ATTR_ATIME;
    return _RESMGR_NPARTS(1);
}

/* ------------------------------------------------------------------------ */
/* write: text commands                                                      */
/* ------------------------------------------------------------------------ */

static int ddoc_io_write(resmgr_context_t *ctp, io_write_t *msg, RESMGR_OCB_T *ocb)
{
    int status;

    /* Requires the fd to be open for writing; /dev/ddoc is 0644 root:root,
     * so only root can arm/disarm/trigger. */
    if ((status = iofunc_write_verify(ctp, msg, HDR(ocb), NULL)) != EOK) {
        return status;
    }
    if ((msg->i.xtype & _IO_XTYPE_MASK) != _IO_XTYPE_NONE) {
        return ENOSYS;
    }

    size_t nbytes = (size_t)_IO_WRITE_GET_NBYTES(msg);
    if (nbytes >= DDOCD_MAX_CMD) {
        return E2BIG;
    }

    char buf[DDOCD_MAX_CMD];
    if (nbytes > 0) {
        /* The payload follows the io_write header in the client's message;
         * read it directly from the client's address space. */
        ssize_t got = resmgr_msgread(ctp, buf, nbytes, sizeof(msg->i));
        if (got < 0) {
            return errno;
        }
        if ((size_t)got != nbytes) {
            return EBADMSG;
        }
    }
    buf[nbytes] = '\0';

    /* One command per line ("arm\npost_ms=30\n" works too). */
    char *save = NULL;
    for (char *line = strtok_r(buf, "\n;", &save); line != NULL;
         line = strtok_r(NULL, "\n;", &save)) {
        int rc = st_command(line, ctp->info.pid);
        if (rc != EOK) {
            return rc;
        }
    }

    _IO_SET_WRITE_NBYTES(ctp, nbytes);
    if (nbytes > 0) {
        ocb->hdr.attr->flags |= IOFUNC_ATTR_MTIME | IOFUNC_ATTR_CTIME;
    }
    return _RESMGR_NPARTS(0);
}

/* ------------------------------------------------------------------------ */
/* devctl: binary API for libddoc                                            */
/* ------------------------------------------------------------------------ */

/* Copy exactly `len` payload bytes from the client, whatever our receive
 * buffer size is (resmgr_msgread reads straight from the sender). */
static int devctl_payload(resmgr_context_t *ctp, io_devctl_t *msg, void *dst, size_t len)
{
    if ((size_t)msg->i.nbytes < len) {
        return EINVAL;
    }
    ssize_t got = resmgr_msgread(ctp, dst, len, sizeof(msg->i));
    if (got < 0) {
        return errno;
    }
    return (size_t)got == len ? EOK : EBADMSG;
}

static int ddoc_io_devctl(resmgr_context_t *ctp, io_devctl_t *msg, RESMGR_OCB_T *ocb)
{
    int status;

    /* Let the iofunc layer handle the generic DCMD_ALL_* commands. */
    if ((status = iofunc_devctl_default(ctp, msg, HDR(ocb))) != _RESMGR_DEFAULT) {
        return status;
    }
    /* The default handler performs no permission checks: require an fd
     * that was at least opened for reading. */
    if ((ocb->hdr.ioflag & _IO_FLAG_RD) == 0) {
        return EPERM;
    }

    const pid_t   pid  = ctp->info.pid;
    const int32_t ctid = (int32_t)ctp->info.tid;
    int32_t ret_val = 0;
    size_t  out_nbytes = 0;
    int32_t out_id = 0;

    switch ((unsigned)msg->i.dcmd) {
    case DCMD_DDOC_REGISTER: {
        struct ddoc_reg reg;
        if ((status = devctl_payload(ctp, msg, &reg, sizeof reg)) != EOK) {
            return status;
        }
        /* The kernel tells us who is really sending (ctp->info.pid/tid);
         * the tid in the payload only lets a thread register on behalf of
         * another thread of the same process. */
        int32_t id = st_register(&reg, pid, reg.tid > 0 ? reg.tid : ctid, ocb);
        if (id < 0) {
            return -id;
        }
        ret_val = id;
        out_id = id;
        out_nbytes = sizeof out_id;
        break;
    }
    case DCMD_DDOC_REPORT: {
        struct ddoc_report rep;
        if ((status = devctl_payload(ctp, msg, &rep, sizeof rep)) != EOK) {
            return status;
        }
        if ((status = st_report(&rep, pid)) != EOK) {
            return status;
        }
        break;
    }
    case DCMD_DDOC_MISS: {
        struct ddoc_miss m;
        if ((status = devctl_payload(ctp, msg, &m, sizeof m)) != EOK) {
            return status;
        }
        if (m.tid <= 0) {
            m.tid = ctid;
        }
        /*
         * Fire-and-forget: st_trigger() only records the trigger and
         * signals the recorder thread, then we reply.  The client (an RT
         * thread that just missed) is unblocked within microseconds; the
         * post-trigger capture happens asynchronously.
         * ret_val: 1 = snapshot scheduled, 0 = suppressed (cooldown/busy).
         */
        ret_val = st_trigger("miss", &m, pid) == EOK ? 1 : 0;
        break;
    }
    default:
        return ENOSYS;
    }

    /* Reply: io_devctl reply header + optional output payload. */
    memset(&msg->o, 0, sizeof msg->o);
    msg->o.ret_val = ret_val;
    msg->o.nbytes = (uint32_t)out_nbytes;
    if (out_nbytes > 0) {
        memcpy(_DEVCTL_DATA(msg->o), &out_id, out_nbytes);
    }
    return _RESMGR_PTR(ctp, &msg->o, sizeof msg->o + out_nbytes);
}

/* ------------------------------------------------------------------------ */
/* Setup + dispatch loop                                                     */
/* ------------------------------------------------------------------------ */

/*
 * Miss notification pulse from libddoc (DDOC_PULSE_MISS).  The sender never waits
 * for us; the dispatch thread handles it at the pulse's priority.
 */
static int ddoc_pulse_miss(message_context_t *ctp, int code, unsigned flags, void *handle)
{
    (void)code;
    (void)flags;
    (void)handle;
    const int v = ctp->msg->pulse.value.sival_int;
    struct ddoc_miss m;
    memset(&m, 0, sizeof m);
    m.id = DDOC_PULSE_ID(v);
    m.elapsed_us = DDOC_PULSE_US(v);
    m.end_cycles = ClockCycles();       /* receipt: a few us after the job ended */
    pid_t pid = 0;
    if (st_fill_miss(&m, &pid) == EOK) {
        (void)st_trigger("miss", &m, pid);
    }
    return 0;
}

/*
 * Least privilege.  ddocd starts as root because it needs PROCMGR_AID_PATHSPACE to
 * attach /dev/ddoc.  Once attached, it keeps only what the flight recorder still
 * uses and denies - and locks - every other ability for root, so a bug in ddocd
 * cannot, say, reboot the system, map physical memory or attach interrupts.
 * Signalling and reaping its own child (tracelogger, same user) need no ability, so
 * fork/signal/wait are not kept: secpolgenerate on QNX 8.0 recorded no use of them.
 * The changes are not inherited (PROCMGR_AOP_INHERIT_NO, the default), so the
 * tracelogger it spawns is unaffected.  On a system with a security policy (secpol)
 * the policy should grant the same set: see target/secpol/.
 */
static void drop_abilities(void)
{
    const unsigned keep = PROCMGR_ADN_ROOT | PROCMGR_AOP_ALLOW | PROCMGR_AOP_LOCK;
    int rc = procmgr_ability(0,
        keep | PROCMGR_AID_TRACE,            /* TraceEvent(): classes, START/STOP, markers */
        keep | PROCMGR_AID_SPAWN,            /* posix_spawn() of tracelogger */
        keep | PROCMGR_AID_CHANNEL_CONNECT,  /* open/rename snapshot files */
        keep | PROCMGR_AID_CONNECTION,
        PROCMGR_ADN_ROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK | PROCMGR_AID_EOL);
    if (rc != EOK) {
        dd_log(0, "procmgr_ability (dropping privileges): %s", strerror(rc));
    } else {
        dd_log(0, "abilities reduced to trace, spawn, connect (locked)");
    }
}

int resmgr_run(void)
{
    dispatch_t *dpp;
    resmgr_attr_t rattr;
    dispatch_context_t *ctp;
    int id;

    /* dispatch_create() makes a channel with the flags a resource manager
     * needs (_NTO_CHF_DISCONNECT | _NTO_CHF_UNBLOCK). */
    if ((dpp = dispatch_create()) == NULL) {
        dd_log(0, "dispatch_create: %s", strerror(errno));
        return -1;
    }

    memset(&rattr, 0, sizeof rattr);
    rattr.nparts_max = 1;
    rattr.msg_max_size = 4096;   /* covers io_devctl hdr + our largest payload */

    iofunc_func_init(_RESMGR_CONNECT_NFUNCS, &connect_funcs,
                     _RESMGR_IO_NFUNCS, &io_funcs);
    io_funcs.read   = ddoc_io_read;
    io_funcs.write  = ddoc_io_write;
    io_funcs.devctl = ddoc_io_devctl;

    /* Character device, rw for root, read (+devctl) for everybody. */
    iofunc_attr_init(&dev_attr, S_IFCHR | 0644, NULL, NULL);
    memset(&dev_mount, 0, sizeof dev_mount);
    dev_mount.funcs = &ocb_funcs;      /* our extended-OCB allocator */
    dev_attr.mount = &dev_mount;

    /* Requires PROCMGR_AID_PATHSPACE (root has it by default). */
    id = resmgr_attach(dpp, &rattr, g_st.cfg.path, _FTYPE_ANY, 0,
                       &connect_funcs, &io_funcs, &dev_attr);
    if (id == -1) {
        dd_log(0, "resmgr_attach(%s): %s", g_st.cfg.path, strerror(errno));
        dispatch_destroy(dpp);
        return -1;
    }
    dd_log(0, "resource manager attached at %s", g_st.cfg.path);

    if (pulse_attach(dpp, 0, DDOC_PULSE_MISS, ddoc_pulse_miss, NULL) == -1) {
        dd_log(0, "pulse_attach: %s (misses will arrive by devctl only)", strerror(errno));
    }
    if (!g_st.cfg.keep_abilities) {
        drop_abilities();
    }

    if ((ctp = dispatch_context_alloc(dpp)) == NULL) {
        dd_log(0, "dispatch_context_alloc: %s", strerror(errno));
        resmgr_detach(dpp, id, _RESMGR_DETACH_ALL);
        dispatch_destroy(dpp);
        return -1;
    }

    /*
     * Single-threaded dispatch loop.  Requests are short (no blocking work is
     * ever done here; snapshots run on the recorder thread), and QNX's
     * priority inheritance makes this one thread run at the priority of
     * whichever client it is serving - and, if it is busy when a higher
     * priority client sends, the kernel boosts it until it gets to that
     * client.  A thread pool (thread_pool_create) would only add locking.
     */
    while (!g_st.quit) {
        dispatch_context_t *n = dispatch_block(ctp);
        if (n == NULL) {
            if (errno == EINTR) {
                continue;         /* signal: re-check quit flag */
            }
            dd_log(0, "dispatch_block: %s", strerror(errno));
            break;
        }
        ctp = n;
        (void)dispatch_handler(ctp);
    }

    resmgr_detach(dpp, id, _RESMGR_DETACH_ALL);
    dispatch_context_free(ctp);
    dispatch_destroy(dpp);
    dd_log(0, "resource manager detached");
    return 0;
}
