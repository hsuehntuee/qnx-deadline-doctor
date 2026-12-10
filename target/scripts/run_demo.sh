#!/bin/sh
# run_demo.sh - Deadline Doctor demo scenarios.  Runs ON the QNX 8.0 target
# (QNX /bin/sh is a POSIX/ksh shell).  Expects the demo binaries next to it.
#
#   healthy    sensor_srv (inheritance on) + ctrl_loop + hog(30)  -> no misses
#   inversion  sensor_srv -F + ctrl_loop + hog(30)                -> PRIORITY_INVERSION
#   hol        sensor_srv + ctrl_loop + bulk_client(2000us)       -> HEAD_OF_LINE_BLOCKING
#   preempt    sensor_srv + ctrl_loop + hog(70, 3ms bursts)       -> PREEMPTION
#   pipeline   AV pipeline: av_sensor -> av_fusion -> av_control -> av_actuator,
#              world-model mutex created with PTHREAD_PRIO_NONE + diagnostics
#              burst (hog 30)                                     -> PRIORITY_INVERSION (mutex)
#   pipeline-ok  same pipeline and load, mutex with priority inheritance -> no inversion
#   condvar    cv_offload: the 1 kHz planner waits on a condition variable for a worker
#              thread at prio 20 + diagnostics burst (hog 30)  -> PRIORITY_INVERSION (condvar)
#   condvar-ok   same, worker at the planner's priority (60)  -> no inversion
#
# SPDX-License-Identifier: MIT

usage() {
    cat <<EOF
usage: $0 [-t seconds] [-d snapdir] [-b budget_us] [-c cooldown_ms] [-P post_ms] [-s] [-q] [-v]
          healthy|inversion|hol|preempt|pipeline|pipeline-ok|condvar|condvar-ok

  -t sec   how long ctrl_loop runs                (default 10)
  -d dir   ddocd snapshot directory               (default /tmp/ddoc)
  -b us    ctrl_loop budget per job               (default 800, see below)
  -c ms    min time between snapshots             (default: ddocd's, 2000)
  -P ms    capture window after a miss            (default: ddocd's, 20)
  -s       stop ddocd at the end (default: leave the flight recorder running)
  -q       quiet report: no /dev/ddoc JSON dump or file listing, just the new snapshots
  -v       verbose demo processes

Tuning without editing this file (QEMU timing differs between hosts):
  HOG_INV_ARGS   hog args for 'healthy' and 'inversion'  (default "-p 30 -b 2 -i 10")
  HOG_PRE_ARGS   hog args for 'preempt'                  (default "-p 70 -b 3 -i 50")
  BULK_ARGS      bulk_client args for 'hol'              (default "-p 10 -w 2000 -i 5000")
  DIAG_ARGS      hog args for the pipeline's diagnostics (default "-p 30 -b 2 -i 5")
  DEMO_CPU       CPU every demo actor is pinned to; -1 = no pinning (SMP runs)  (default 0)
  HOG_COUNT      how many hog / diagnostics processes to start           (default 1)
  DDOCD_LAUNCH   prefix for starting ddocd, e.g. "on -T ddocd_t" (secpol images)
  TASK_LAUNCH    prefix for the deadline-monitored task, e.g. "on -T ddoc_task_t"
  DDOCD_ARGS     extra ddocd options when this script starts it, e.g. "-S 2" (2 MB ring:
                 smaller snapshots, faster to stream and analyze in live mode)

The last line printed is machine-readable:
  RESULT scenario=<s> misses=<n> new_snapshots=<n> ring=<state>
EOF
}

DUR=10
SNAPDIR=/tmp/ddoc
STOP_DDOCD=0
VFLAG=""
QUIET=0
# Deadlines are measured from each job's timer release.  Under QEMU (measured on
# WSL2 + KVM) the virtual timer interrupt arrives 50-300 us late, and a job's own
# work is ~270 us, so 800 us leaves the healthy run clean while every injected
# fault (2-3 ms bursts, 2 ms requests) still misses clearly.  On hardware, 500 us.
BUDGET="-b 800"
COOLDOWN=""
POSTMS=""
HOG_INV_ARGS=${HOG_INV_ARGS:-"-p 30 -b 2 -i 10"}
HOG_PRE_ARGS=${HOG_PRE_ARGS:-"-p 70 -b 3 -i 50"}
BULK_ARGS=${BULK_ARGS:-"-p 10 -w 2000 -i 5000"}
DIAG_ARGS=${DIAG_ARGS:-"-p 30 -b 2 -i 5"}
DEMO_CPU=${DEMO_CPU:-0}
HOG_COUNT=${HOG_COUNT:-1}
DDOCD_ARGS=${DDOCD_ARGS:-}
DDOCD_LAUNCH=${DDOCD_LAUNCH:-}
TASK_LAUNCH=${TASK_LAUNCH:-}
C="-c $DEMO_CPU"

while getopts "t:d:b:c:P:sqvh" opt; do
    case $opt in
    t) DUR=$OPTARG ;;
    d) SNAPDIR=$OPTARG ;;
    b) BUDGET="-b $OPTARG" ;;
    c) COOLDOWN=$OPTARG ;;
    P) POSTMS=$OPTARG ;;
    s) STOP_DDOCD=1 ;;
    q) QUIET=1 ;;
    v) VFLAG="-v" ;;
    h) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
    esac
done
shift $((OPTIND - 1))
SCENARIO=$1

case "$SCENARIO" in
healthy|inversion|hol|preempt|pipeline|pipeline-ok|condvar|condvar-ok) ;;
*) usage >&2; exit 2 ;;
esac

BIN=$(cd "$(dirname "$0")" && pwd)
SENSOR_NAME=ddoc_sensor
PIDS=""

die() { echo "run_demo: $*" >&2; exit 1; }

[ "$(id -u)" = "0" ] || die "must run as root (SCHED_FIFO priorities, CPU pinning, trace control)"
for b in ddocd ctrl_loop sensor_srv hog bulk_client av_sensor av_fusion av_control av_actuator cv_offload; do
    [ -x "$BIN/$b" ] || die "missing $BIN/$b (deploy target/build/<arch>/ first)"
done

run_bg() {
    "$@" &
    PIDS="$PIDS $!"
}

run_hogs() {   # HOG_COUNT copies of hog with the given args
    i=0
    while [ $i -lt "$HOG_COUNT" ]; do
        run_bg "$BIN/hog" $C "$@"
        i=$((i + 1))
    done
}

cleanup() {
    trap - EXIT INT TERM
    if [ -n "$PIDS" ]; then
        kill $PIDS 2>/dev/null
        sleep 1
        kill -9 $PIDS 2>/dev/null
        wait 2>/dev/null
    fi
    if [ "$STOP_DDOCD" = "1" ] && [ -e /dev/ddoc ]; then
        echo "run_demo: stopping ddocd"
        slay -f ddocd 2>/dev/null
        # ddocd stops its tracelogger before exiting (a few seconds); wait so the
        # next run starts a fresh daemon instead of talking to this one.
        n=0
        while [ -e /dev/ddoc ] && [ $n -lt 100 ]; do
            n=$((n + 1))
            sleep 0.1 2>/dev/null || sleep 1
        done
        [ -e /dev/ddoc ] && echo "run_demo: WARNING ddocd still running after 10 s" >&2
    fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

wait_for_path() {   # path, seconds
    n=0
    while [ ! -e "$1" ]; do
        n=$((n + 1))
        [ $n -gt $(($2 * 10)) ] && return 1
        sleep 0.1 2>/dev/null || sleep 1
    done
    return 0
}

# --- 1. flight recorder -----------------------------------------------------
if [ ! -e /dev/ddoc ]; then
    mkdir -p "$SNAPDIR" || die "cannot create $SNAPDIR"
    echo "run_demo: starting ddocd (snapshots in $SNAPDIR, log $SNAPDIR/ddocd.log)"
    $DDOCD_LAUNCH "$BIN/ddocd" -d "$SNAPDIR" -v $DDOCD_ARGS >>"$SNAPDIR/ddocd.log" 2>&1 || die "ddocd failed to start"
    wait_for_path /dev/ddoc 5 || die "/dev/ddoc did not appear (see $SNAPDIR/ddocd.log)"
fi
echo reset >/dev/ddoc
[ -n "$COOLDOWN" ] && echo "cooldown_ms=$COOLDOWN" >/dev/ddoc
[ -n "$POSTMS" ] && echo "post_ms=$POSTMS" >/dev/ddoc
echo arm >/dev/ddoc

n=0
until grep -q '"state":"recording"' /dev/ddoc; do
    n=$((n + 1))
    if [ $n -gt 50 ]; then
        echo "run_demo: WARNING flight recorder not recording yet:" >&2
        cat /dev/ddoc >&2
        break
    fi
    sleep 0.1 2>/dev/null || sleep 1
done
BEFORE=$(ls "$SNAPDIR"/snap-*.kev 2>/dev/null | wc -l)
OLD_SNAPS=$(ls "$SNAPDIR"/snap-*.kev 2>/dev/null)

# --- 2. scenario --------------------------------------------------------------
TASK=ctrl_loop
TASK_ARGS=""
echo "run_demo: scenario '$SCENARIO' for $DUR s"
case "$SCENARIO" in
healthy)
    run_bg "$BIN/sensor_srv" $C $VFLAG
    wait_for_path /dev/name/local/$SENSOR_NAME 5 || die "sensor_srv did not register"
    run_hogs $HOG_INV_ARGS
    ;;
inversion)
    run_bg "$BIN/sensor_srv" -F $C $VFLAG
    wait_for_path /dev/name/local/$SENSOR_NAME 5 || die "sensor_srv did not register"
    run_hogs $HOG_INV_ARGS
    ;;
hol)
    run_bg "$BIN/sensor_srv" $C $VFLAG
    wait_for_path /dev/name/local/$SENSOR_NAME 5 || die "sensor_srv did not register"
    run_bg "$BIN/bulk_client" $C $BULK_ARGS $VFLAG
    ;;
preempt)
    run_bg "$BIN/sensor_srv" $C $VFLAG
    wait_for_path /dev/name/local/$SENSOR_NAME 5 || die "sensor_srv did not register"
    run_hogs $HOG_PRE_ARGS
    ;;
pipeline|pipeline-ok)
    # the fault: av_fusion -N creates the world-model mutex without priority inheritance
    FAULT=""; [ "$SCENARIO" = pipeline ] && FAULT="-N"
    run_bg "$BIN/av_fusion" $C $FAULT
    wait_for_path /dev/name/local/av_fusion 5 || die "av_fusion did not register"
    run_bg "$BIN/av_actuator" $C
    wait_for_path /dev/name/local/av_actuator 5 || die "av_actuator did not register"
    run_bg "$BIN/av_sensor" $C
    run_hogs $DIAG_ARGS
    TASK=av_control
    ;;
condvar|condvar-ok)
    # the fault: the worker thread runs at a default priority (20); the fix runs it at 60
    run_hogs $HOG_INV_ARGS
    TASK=cv_offload
    [ "$SCENARIO" = condvar-ok ] && TASK_ARGS="-W 60"
    ;;
esac

# The task under test runs in the foreground and prints its own summary.
CTRL_OUT="$SNAPDIR/ctrl_loop.$SCENARIO.out"
if command -v tee >/dev/null 2>&1; then
    $TASK_LAUNCH "$BIN/$TASK" $C -d "$DUR" $BUDGET $TASK_ARGS $VFLAG 2>&1 | tee "$CTRL_OUT"
else
    $TASK_LAUNCH "$BIN/$TASK" $C -d "$DUR" $BUDGET $TASK_ARGS $VFLAG >"$CTRL_OUT" 2>&1
    cat "$CTRL_OUT"
fi

# Let an in-flight capture (post window + flush + logger restart) finish before reporting.
n=0
while grep -q -E '"state":"(capturing|starting)"' /dev/ddoc && [ $n -lt 100 ]; do
    n=$((n + 1))
    sleep 0.1 2>/dev/null || sleep 1
done

# --- 3. report ----------------------------------------------------------------
AFTER=$(ls "$SNAPDIR"/snap-*.kev 2>/dev/null | wc -l)
if [ "$QUIET" = 1 ]; then
    NEW=""
    for f in $(ls "$SNAPDIR"/snap-*.kev 2>/dev/null); do
        case " $(echo $OLD_SNAPS) " in *" $f "*) ;; *) NEW="$NEW $(basename "$f")" ;; esac
    done
    echo "run_demo: $((AFTER - BEFORE)) new snapshot(s) in $SNAPDIR:${NEW:- none}"
else
    echo
    echo "=== cat /dev/ddoc ==="
    cat /dev/ddoc
    echo
    echo "=== snapshots in $SNAPDIR ($((AFTER - BEFORE)) new) ==="
    ls -l "$SNAPDIR"/snap-* 2>/dev/null || echo "(none)"
    echo
    echo "Pull them to the host with:  ddoc pull --target root@<target-ip> --remote-dir $SNAPDIR"
fi

MISSES=$(sed -n 's/.*done: cycles=[0-9]* misses=\([0-9]*\).*/\1/p' "$CTRL_OUT" | tail -n 1)
RING=$(sed -n 's/.*"ring":{"state":"\([a-z_]*\)".*/\1/p' /dev/ddoc | head -n 1)
echo "RESULT scenario=$SCENARIO misses=${MISSES:-?} new_snapshots=$((AFTER - BEFORE)) ring=${RING:-?}"
