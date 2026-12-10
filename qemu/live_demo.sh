#!/usr/bin/env bash
# live_demo.sh - the live-mode demo: the AV pipeline runs healthy, a build with the mutex
# fault is deployed, Deadline Doctor diagnoses it on the dashboard within about a second,
# and the fixed build is deployed again.
#
#   qemu/live_demo.sh                  boot/deploy if needed, start `ddoc live`, run the phases
#   qemu/live_demo.sh --no-dashboard   only drive the target (a dashboard is already running)
#   qemu/live_demo.sh --phase-s 30     seconds per phase (default 25)
#
# Phases (each one is a fresh start of the whole pipeline, like a deploy):
#   1. build 1.4    world-model mutex with priority inheritance         -> healthy
#   2. build 1.5    the mutex created with PTHREAD_PRIO_NONE (the fault) -> PRIORITY_INVERSION
#   3. build 1.5.1  fix: PTHREAD_PRIO_INHERIT again                     -> healthy
# Snapshots, reports and traces go to $LIVE_OUT (default ~/.cache/ddoc-live/<time>: a native
# Linux directory, which matters on WSL where /mnt/c is slow).
# Each deploy is posted to the dashboard as an annotation (POST /api/annotate).
# ddocd runs with a 2 MB trace ring (LIVE_RING_MB=2): smaller snapshots stream and analyze
# faster, and still hold a few hundred ms of history on this pipeline.
#
# SPDX-License-Identifier: MIT
set -uo pipefail
. "$(dirname "$0")/common.sh"

PORT=${TARGET_PORT:-2222}
DASH_PORT=${DASH_PORT:-8765}
PHASE_S=25
DASH=1
while [ $# -gt 0 ]; do
    case "$1" in
    --no-dashboard) DASH=0 ;;
    --phase-s) PHASE_S=$2; shift ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) die "unknown argument: $1" ;;
    esac
    shift
done

SSHT="ssh $SSH_OPTS -o Port=$PORT -o BatchMode=yes -o ConnectTimeout=10 $TARGET_USER@127.0.0.1"
qnx_env
if ! $SSHT true 2>/dev/null; then
    echo "booting the VM (port $PORT)"
    TARGET_PORT=$PORT "$REPO_ROOT/qemu/run_usernet.sh" start
    n=0; until $SSHT true 2>/dev/null; do n=$((n + 1)); [ $n -gt 30 ] && die "no ssh on port $PORT"; sleep 4; done
fi
TARGET_IP=127.0.0.1 TARGET_PORT=$PORT "$REPO_ROOT/qemu/deploy.sh" -t 127.0.0.1 >/dev/null || die "deploy failed"
# a clean recorder with the small ring for this demo
$SSHT "slay -f ddocd 2>/dev/null; sleep 2; rm -rf /tmp/ddoc/live; mkdir -p /tmp/ddoc/live" || true

DASH_PID=""
if [ "$DASH" = 1 ]; then
    LOG="$REPO_ROOT/live-logs/live-demo-$(date +%Y%m%d-%H%M%S).log"
    mkdir -p "$REPO_ROOT/live-logs"
    env "PYTHONPATH=$REPO_ROOT/host/src" python3 -m ddoc live --target "$TARGET_USER@127.0.0.1:$PORT" \
        -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o "IdentityFile=$SSH_KEY" \
        --remote-dir /tmp/ddoc/live --port "$DASH_PORT" \
        --out "${LIVE_OUT:-$HOME/.cache/ddoc-live/$(date +%Y%m%d-%H%M%S)}" >"$LOG" 2>&1 &
    DASH_PID=$!
    trap '[ -n "$DASH_PID" ] && kill $DASH_PID 2>/dev/null' EXIT
    sleep 3
    kill -0 "$DASH_PID" 2>/dev/null || { cat "$LOG" >&2; die "ddoc live did not start (log above)"; }
    echo "dashboard: http://127.0.0.1:$DASH_PORT   (log $LOG)"
fi

note() {   # kind text
    curl -s -m 3 -X POST -H 'Content-Type: application/json' \
        -d "{\"kind\":\"$1\",\"text\":\"$2\"}" "http://127.0.0.1:$DASH_PORT/api/annotate" >/dev/null || true
    echo "[$(date +%H:%M:%S)] $2"
}
phase() {  # scenario
    $SSHT "cd $REMOTE_DIR && DDOCD_ARGS='-S ${LIVE_RING_MB:-2}' ./run_demo.sh -q -t $PHASE_S -d /tmp/ddoc/live $1" | grep -E '^(RESULT|av_control)'
}

note deploy "deploy build 1.4: world-model mutex with priority inheritance"
phase pipeline-ok
note fault "deploy build 1.5: world-model mutex created with PTHREAD_PRIO_NONE"
phase pipeline
note fix "deploy build 1.5.1: fix - PTHREAD_PRIO_INHERIT restored"
phase pipeline-ok
note note "demo finished"
sleep 3
$SSHT "slay -f ddocd 2>/dev/null" || true
if [ -n "$DASH_PID" ]; then
    echo "dashboard still up for 60 s (Ctrl-C to stop now)"
    sleep "${DASH_LINGER_S:-60}"
fi
