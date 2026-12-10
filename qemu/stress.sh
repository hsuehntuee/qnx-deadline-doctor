#!/usr/bin/env bash
# stress.sh - SMP suite + long run on a SEPARATE VM (its own image copy and ssh port), so it
# can run next to the default VM.
#
#   qemu/stress.sh                         8 vCPUs, port 2223, suite + 30 min long run
#   qemu/stress.sh --cpus 4 --minutes 60   other sizes
#   qemu/stress.sh --skip-suite            long run only
#   qemu/stress.sh --keep                  leave the VM running at the end
#
# 1. suite:    bringup.sh --from boot on the N-vCPU VM (all six scenarios, actors pinned)
# 2. unpinned: pipeline and pipeline-ok with nothing pinned and N diagnostics hogs
# 3. long run: the faulty pipeline (unpinned, N hogs) for --minutes; every 30 s the host
#              samples /dev/ddoc and ddocd's memory, pulls new snapshots and analyzes each
#              one at once (the trace is then truncated to save disk; every 25th is kept)
# Results: stress-logs/<timestamp>-smpN/ (SUMMARY.md, status.log, long/, analysis/)
#
# SPDX-License-Identifier: MIT
set -uo pipefail
. "$(dirname "$0")/common.sh"

CPUS=8; PORT=2223; MINUTES=30; SUITE=1; KEEP=0; COOLDOWN=5000
while [ $# -gt 0 ]; do
    case "$1" in
    --cpus) CPUS=$2; shift ;;
    --port) PORT=$2; shift ;;
    --minutes) MINUTES=$2; shift ;;
    --cooldown) COOLDOWN=$2; shift ;;
    --skip-suite) SUITE=0 ;;
    --keep) KEEP=1 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) die "unknown argument: $1" ;;
    esac
    shift
done

BASE_IMAGE=$IMAGE_DIR
export IMAGE_DIR=${STRESS_IMAGE_DIR:-$HOME/qnx800-images/ddoc-x86_64-smp$CPUS}
export TARGET_IP=127.0.0.1 TARGET_PORT=$PORT QEMU_CPUS=$CPUS QEMU_NET=user
if [ ! -d "$IMAGE_DIR/output" ]; then
    [ -d "$BASE_IMAGE/output" ] || die "no base image in $BASE_IMAGE (run build_image.sh)"
    echo "copying $BASE_IMAGE -> $IMAGE_DIR"
    cp -a "$BASE_IMAGE" "$IMAGE_DIR"
fi

OUT="$REPO_ROOT/stress-logs/$(date +%Y%m%d-%H%M%S)-smp$CPUS"
mkdir -p "$OUT/long" "$OUT/analysis" "$OUT/unpinned"
SSHT="ssh $SSH_OPTS -o Port=$PORT -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 $TARGET_USER@127.0.0.1"
DDOC=(env "PYTHONPATH=$REPO_ROOT/host/src" python3 -m ddoc)
DSSH=(--target "$TARGET_USER@127.0.0.1:$PORT" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null
      -o "IdentityFile=$SSH_KEY")
log() { echo "[stress $(date +%H:%M:%S)] $*" | tee -a "$OUT/stress.log"; }
qnx_env

# --- 1. suite -----------------------------------------------------------------------------
if [ "$SUITE" = 1 ]; then
    log "suite: bringup.sh --from boot on $CPUS vCPUs (port $PORT)"
    saved_ip=$(cat "$REPO_ROOT/bringup-logs/target_ip" 2>/dev/null)
    "$REPO_ROOT/qemu/bringup.sh" --from boot >"$OUT/suite.log" 2>&1
    # bringup records this VM as "the" target; give the default VM its entry back
    if [ -n "$saved_ip" ]; then echo "$saved_ip" >"$REPO_ROOT/bringup-logs/target_ip"
    else rm -f "$REPO_ROOT/bringup-logs/target_ip"; fi
    cp "$REPO_ROOT/bringup-logs/latest/SUMMARY.md" "$OUT/suite-SUMMARY.md" 2>/dev/null
    log "suite: $(grep -cE '\| PASS' "$OUT/suite-SUMMARY.md" 2>/dev/null) PASS rows, $(grep -cE '\| FAIL' "$OUT/suite-SUMMARY.md" 2>/dev/null) FAIL rows"
else
    "$REPO_ROOT/qemu/run_usernet.sh" start >>"$OUT/stress.log" 2>&1
    n=0; until $SSHT true 2>/dev/null; do n=$((n + 1)); [ $n -gt 30 ] && die "no ssh"; sleep 4; done
    "$REPO_ROOT/qemu/deploy.sh" -t 127.0.0.1 >>"$OUT/stress.log" 2>&1
fi
$SSHT "pidin info | head -4" >"$OUT/pidin-info.txt" 2>&1

# --- 2. unpinned --------------------------------------------------------------------------
for s in pipeline pipeline-ok; do
    log "unpinned: $s with $CPUS hogs"
    $SSHT "cd $REMOTE_DIR && rm -rf /tmp/ddoc/u-$s && DEMO_CPU=-1 HOG_COUNT=$CPUS ./run_demo.sh -s -q -t 20 -d /tmp/ddoc/u-$s $s" \
        >"$OUT/unpinned/$s.log" 2>&1
    "${DDOC[@]}" pull "${DSSH[@]}" --remote-dir "/tmp/ddoc/u-$s" --dest "$OUT/unpinned/$s" >>"$OUT/unpinned/$s.log" 2>&1
    if [ "$s" = pipeline ]; then exp=(--expect PRIORITY_INVERSION); else exp=(--expect-absent interference); fi
    "${DDOC[@]}" check "$OUT/unpinned/$s" "${exp[@]}" >>"$OUT/unpinned/$s.log" 2>&1
    log "  $(grep -m1 '^RESULT' "$OUT/unpinned/$s.log"); check exit $?: $(grep -E '^expect' "$OUT/unpinned/$s.log" | tail -n 1)"
done

# --- 3. long run --------------------------------------------------------------------------
SECS=$((MINUTES * 60))
log "long run: pipeline (fault), unpinned, $CPUS hogs, $MINUTES min, cooldown $COOLDOWN ms"
$SSHT "cd $REMOTE_DIR && rm -rf /tmp/ddoc/long && mkdir -p /tmp/ddoc/long && (DEMO_CPU=-1 HOG_COUNT=$CPUS nohup ./run_demo.sh -s -q -t $SECS -c $COOLDOWN -d /tmp/ddoc/long pipeline >/tmp/ddoc/long.out 2>&1 &)" \
    >>"$OUT/stress.log" 2>&1
T0=$(date +%s)
analyze_new() {
    local kev seq
    for kev in "$OUT"/long/snap-*.kev; do
        [ -s "$kev" ] || continue
        seq=$(basename "$kev" .kev); seq=${seq#snap-}
        "${DDOC[@]}" analyze "$kev" --json 2>>"$OUT/analysis/errors.log" | gzip >"$OUT/analysis/snap-$seq.json.gz"
        [ "${PIPESTATUS[0]}" = 0 ] || log "analyze failed on snap-$seq"
        # keep every 25th trace; truncate the rest (an empty file still marks it as pulled)
        [ $((seq % 25)) = 1 ] || : >"$kev"
    done
}
while :; do
    sleep 30
    el=$(( $(date +%s) - T0 ))
    {
        echo "=== t=${el}s $(date -Is)"
        $SSHT "cat /dev/ddoc; echo; pidin -p ddocd mem | grep -E 'ddocd|libc|ldqnx' | head -4; pidin -p tracelogger mem | head -2; df -k /tmp | tail -n 1; ls /tmp/ddoc/long | wc -l" 2>&1
    } >>"$OUT/status.log"
    "${DDOC[@]}" pull "${DSSH[@]}" --remote-dir /tmp/ddoc/long --dest "$OUT/long" >>"$OUT/pull.log" 2>&1 \
        || log "pull failed (t=${el}s)"
    analyze_new
    if $SSHT "grep -q '^RESULT' /tmp/ddoc/long.out" 2>/dev/null; then break; fi
    if [ $el -gt $((SECS + 300)) ]; then log "long run did not finish in time"; break; fi
done
sleep 5
$SSHT "cat /tmp/ddoc/long.out; echo ---; cat /tmp/ddoc/long/ddocd.log | tail -n 30" >"$OUT/long-target.out" 2>&1
"${DDOC[@]}" pull "${DSSH[@]}" --remote-dir /tmp/ddoc/long --dest "$OUT/long" >>"$OUT/pull.log" 2>&1
analyze_new
log "long run: $(grep -m1 '^RESULT' "$OUT/long-target.out")"
python3 "$REPO_ROOT/host/tools/stress_summary.py" "$OUT" >"$OUT/SUMMARY.md" 2>>"$OUT/stress.log"
log "summary: $OUT/SUMMARY.md"
[ "$KEEP" = 1 ] || "$REPO_ROOT/qemu/run_usernet.sh" stop >>"$OUT/stress.log" 2>&1
