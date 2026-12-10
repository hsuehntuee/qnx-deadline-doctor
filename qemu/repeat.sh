#!/usr/bin/env bash
# repeat.sh - run the demo scenarios N times each, to get distributions instead of one sample.
#
#   qemu/repeat.sh --setup --stop          build, image, boot, hello, deploy; 10 rounds; stop VM
#   qemu/repeat.sh --runs 3 --scenarios "healthy inversion"
#   qemu/repeat.sh --reanalyze DIR         re-run only the host-side `ddoc check` gates over
#                                          the snapshots kept in DIR (current host/src)
#   qemu/repeat.sh --dry-run               print the plan, run nothing
#
# Options:
#   --runs N             rounds (default 10)
#   --scenarios "..."    which demos (default: all eight, bringup.sh's order)
#   --duration SEC       passed to bringup.sh (default 10)
#   --budget US          passed to bringup.sh (default: run_demo.sh's)
#   --out DIR            results directory (default repeat-logs/<timestamp>)
#   --setup              first run bringup.sh's env build image boot hello deploy stages
#   --stop               stop the VM at the end (like bringup.sh --stop)
#
# Every scenario run is one `bringup.sh --only scenarios --scenarios S` call, so the run,
# the `ddoc pull` and the `ddoc check` gate are exactly the bringup ones. Rounds are
# interleaved (round 1 runs every scenario once, then round 2, ...) so a drift in host load
# spreads over all scenarios. Results: DIR/run-NN/scenario-S.log (bringup's log), the pulled
# snapshots in DIR/run-NN/snaps/S/, bringup's verdict in DIR/run-NN/gates.txt and the host
# load before/after each run (WSL load average, Windows CPU %) in DIR/run-NN/host-load.txt; DIR/summary.txt|json from
# host/tools/repeat_summary.py and DIR/environment.txt.
#
# The VM: its own image copy ($REPEAT_IMAGE_DIR, default ~/qnx800-images/ddoc-x86_64-repeat,
# copied from $IMAGE_DIR once), user-mode networking, ssh port $TARGET_PORT (default 2222),
# QEMU_CPUS (default 2). A qemu-system process that is not this VM pauses the campaign until
# it is gone; the runs it overlapped are marked FOREIGN_QEMU in host-load.txt.
#
# SPDX-License-Identifier: MIT
set -euo pipefail
. "$(dirname "$0")/common.sh"

RUNS=10
SCENARIOS="healthy inversion hol preempt pipeline-ok pipeline condvar-ok condvar"
DURATION=10
BUDGET=""
OUT=""
SETUP=0
STOP_VM=0
DRY=0
REANALYZE=""
CMDLINE="$0 $*"

usage() { sed -n '2,31p' "$0"; }
while [ $# -gt 0 ]; do
    case "$1" in
    --runs) RUNS=$2; shift ;;
    --scenarios) SCENARIOS=$2; shift ;;
    --duration) DURATION=$2; shift ;;
    --budget) BUDGET=$2; shift ;;
    --out) OUT=$2; shift ;;
    --setup) SETUP=1 ;;
    --stop) STOP_VM=1 ;;
    --reanalyze) REANALYZE=$2; shift ;;
    --dry-run|-n) DRY=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
    esac
    shift
done

BRINGUP="$REPO_ROOT/qemu/bringup.sh"
SUMMARY="$REPO_ROOT/host/tools/repeat_summary.py"
# qnxsdp-env.sh resets PYTHONPATH, so pass it explicitly (as bringup.sh does)
DDOC=(env "PYTHONPATH=$REPO_ROOT/host/src" python3 -m ddoc)

say() { echo "[repeat $(date +%H:%M:%S)] $*" | tee -a "$OUT/repeat.log"; }

# ------------------------------------------------------------------ --reanalyze
# Re-run the gate of every kept run with the current analyzer. The target-side part of each
# log (run_demo.sh output, pull) is kept; the check is re-run with the exact --expect /
# --expect-absent argument bringup.sh used for that run.
reanalyze() {
    local src=$1 dst rd log s run args new snaps
    [ -d "$src" ] || die "no such directory: $src"
    src=$(cd "$src" && pwd)
    dst="$src/reanalyze-$(date +%Y%m%d-%H%M%S)"
    OUT=$dst
    mkdir -p "$dst"
    load_sdp
    say "re-analyzing $src -> $dst (host/src at $(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo '?'))"
    for rd in "$src"/run-*/; do
        run=$(basename "$rd")
        mkdir -p "$dst/$run"
        [ ! -f "$rd/host-load.txt" ] || cp "$rd/host-load.txt" "$dst/$run/"
        for log in "$rd"/scenario-*.log; do
            [ -f "$log" ] || continue
            s=$(basename "$log" .log); s=${s#scenario-}
            new="$dst/$run/scenario-$s.log"
            snaps="$rd/snaps/$s"
            # everything up to (not including) the first `ddoc check` command line
            awk '/^\+ .* -m ddoc check /{exit} {print}' "$log" >"$new"
            args=$(sed -n 's/^+ .* -m ddoc check [^ ]* \(--expect[^ ]* [^ ]*\).*/\1/p' "$log" | head -n 1)
            if [ -z "$args" ]; then
                echo "(no ddoc check in the original run)" >>"$new"
                continue
            fi
            # shellcheck disable=SC2086  # args is "--expect KIND" / "--expect-absent KINDS"
            run_logged "$new" "${DDOC[@]}" check "$snaps" $args || true
            say "$run $s: $(grep -E '^expect' "$new" | tail -n 1)"
        done
    done
    python3 "$SUMMARY" "$dst" --json "$dst/summary.json" | tee "$dst/summary.txt"
    say "summary: $dst/summary.txt"
}

# run_logged LOG CMD...: like bringup.sh's x(): command line and output appended to LOG
run_logged() {
    local log=$1; shift
    echo "+ $*" >>"$log"
    "$@" >>"$log" 2>&1
}

load_sdp() {
    [ -f "$QNX_SDP/qnxsdp-env.sh" ] || { [ "$DRY" = 1 ] && return 0; die "no SDP at $QNX_SDP"; }
    set +u
    # shellcheck disable=SC1091
    . "$QNX_SDP/qnxsdp-env.sh" >/dev/null
    set -u
}

if [ -n "$REANALYZE" ]; then
    reanalyze "$REANALYZE"
    exit 0
fi

# ------------------------------------------------------------------ campaign
BASE_IMAGE=$IMAGE_DIR
export IMAGE_DIR=${REPEAT_IMAGE_DIR:-$HOME/qnx800-images/ddoc-x86_64-repeat}
export TARGET_PORT=${TARGET_PORT:-2222} QEMU_NET=user QEMU_CPUS=${QEMU_CPUS:-2}
SSHT=(ssh -i "$SSH_KEY" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR
      -o Port="$TARGET_PORT" -o BatchMode=yes -o ConnectTimeout=10 "$TARGET_USER@127.0.0.1")
PIDFILE="$IMAGE_DIR/output/qemu.pid"

OUT=${OUT:-$REPO_ROOT/repeat-logs/$(date +%Y%m%d-%H%M%S)}
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd)
BARGS=(--duration "$DURATION")
[ -n "$BUDGET" ] && BARGS+=(--budget "$BUDGET")

if [ "$DRY" = 1 ]; then
    echo "image: $IMAGE_DIR (copied from $BASE_IMAGE if missing); ssh port $TARGET_PORT; $QEMU_CPUS vCPUs"
    if [ "$SETUP" = 1 ]; then for st in env build image boot hello deploy; do echo "  $BRINGUP --only $st"; done; fi
    for r in $(seq 1 "$RUNS"); do
        for s in $SCENARIOS; do
            echo "  run-$(printf %02d "$r"): $BRINGUP --only scenarios --scenarios $s ${BARGS[*]}"
        done
    done
    echo "  python3 $SUMMARY $OUT --json $OUT/summary.json > $OUT/summary.txt"
    if [ "$STOP_VM" = 1 ]; then echo "  $REPO_ROOT/qemu/run_usernet.sh stop"; fi
    rmdir "$OUT" 2>/dev/null || true
    exit 0
fi

my_pid() { cat "$PIDFILE" 2>/dev/null || true; }

# qemu-system processes that are not this campaign's VM
foreign_qemu() {
    local mine p
    mine=$(my_pid)
    for p in $(pgrep qemu-system || true); do
        [ "$p" = "$mine" ] || echo "$p"
    done
}

wait_foreign() {   # wait_foreign NOTEFILE
    local f
    f=$(foreign_qemu)
    [ -z "$f" ] && return 0
    say "foreign qemu-system running (pid $f): pausing until it is gone"
    echo "$(date -Is) paused: foreign qemu-system pid $f" >>"$1"
    while [ -n "$(foreign_qemu)" ]; do sleep 60; done
    say "foreign qemu gone, resuming"
    echo "$(date -Is) resumed" >>"$1"
}

# bringup.sh writes each call to bringup-logs/<timestamp>/ (latest -> it); move the files of
# one call into DIR and drop the rest. Waits a second so two calls never share a timestamp.
collect_bringup() {   # collect_bringup DESTDIR
    local b
    b=$(readlink -f "$REPO_ROOT/bringup-logs/latest")
    mkdir -p "$1"
    if [ -d "$b" ]; then mv "$b"/* "$1"/ 2>/dev/null || true; rm -rf "$b"; fi
    sleep 1
}

bringup_stage() {   # bringup_stage DESTDIR STAGE [ARGS...]
    local dest=$1 st=$2; shift 2
    say "bringup.sh --only $st $*"
    "$BRINGUP" --only "$st" "$@" >>"$OUT/console.log" 2>&1 || true
    collect_bringup "$dest"
    grep -h "stage $st:" "$dest/bringup.log" 2>/dev/null | tail -n 1 | tee -a "$OUT/repeat.log" || true
}

reachable() { "${SSHT[@]}" true 2>/dev/null; }

# The VM died or ssh is gone: say so, keep the run's log, and boot + deploy again.
recover() {   # recover NOTEFILE
    say "INFRA: target not reachable over ssh: restarting the VM (boot + deploy)"
    echo "$(date -Is) INFRA: target unreachable before this run; VM restarted" >>"$1"
    "$REPO_ROOT/qemu/run_usernet.sh" stop >>"$OUT/console.log" 2>&1 || true
    local d="$OUT/recovery-$(date +%H%M%S)"
    bringup_stage "$d" boot
    bringup_stage "$d" deploy
    reachable
}

load_line() { echo "$(date -Is) $1 $(uptime | sed 's/.*load average/load average/')"; }

# WSL's load average does not see Windows-side load (other apps, video encoders), which also
# steals time from the VM: sample Windows' total CPU % every 2 s during a run (WSL interop).
TYPEPERF=/mnt/c/Windows/System32/typeperf.exe
wincpu_start() {   # wincpu_start CSV: ~30 s of samples in the background (sets WINCPU_PID)
    WINCPU_PID=""
    [ -x "$TYPEPERF" ] || return 0
    "$TYPEPERF" '\Processor(_Total)\% Processor Time' -si 2 -sc 15 >"$1" 2>/dev/null &
    WINCPU_PID=$!
}
wincpu_line() {   # wincpu_line CSV SCENARIO: "... wincpu mean=.. max=.. n=.." for host-load.txt
    [ -n "$WINCPU_PID" ] || return 0
    wait "$WINCPU_PID" 2>/dev/null || true
    tr -d '\r' <"$1" | awk -F'","' -v s="$2" -v t="$(date -Is)" '
        NF == 2 { v = $2; gsub(/"/, "", v); if (v ~ /^[0-9.]+$/) { n++; sum += v; if (v > mx) mx = v } }
        END { if (n) printf "%s %s wincpu mean=%.1f max=%.1f n=%d\n", t, s, sum / n, mx, n }'
}

if [ ! -d "$IMAGE_DIR" ]; then
    [ -d "$BASE_IMAGE/output" ] || die "no base image in $BASE_IMAGE (run build_image.sh)"
    echo "copying $BASE_IMAGE -> $IMAGE_DIR"
    cp -a "$BASE_IMAGE" "$IMAGE_DIR"
    rm -f "$IMAGE_DIR/output/qemu.pid"
fi

say "results in $OUT; image $IMAGE_DIR; port $TARGET_PORT; $QEMU_CPUS vCPUs; $RUNS round(s) of: $SCENARIOS"
echo "$CMDLINE" >"$OUT/cmdline.txt"
wait_foreign "$OUT/host-load-setup.txt"
load_line setup-start >>"$OUT/host-load-setup.txt"

if [ "$SETUP" = 1 ]; then
    for st in env build image boot hello deploy; do
        bringup_stage "$OUT/setup" "$st"
        mv "$OUT/setup/bringup.log" "$OUT/setup/bringup-$st.log" 2>/dev/null || true
        mv "$OUT/setup/SUMMARY.md" "$OUT/setup/SUMMARY-$st.txt" 2>/dev/null || true
        case "$st" in
        env|build|image|boot)
            grep -q "stage $st: \(PASS\|WARN\)" "$OUT/setup/bringup-$st.log" ||
                die "setup stage $st failed: see $OUT/setup/" ;;
        esac
    done
fi
reachable || recover "$OUT/host-load-setup.txt" || die "target not reachable on port $TARGET_PORT"

for r in $(seq 1 "$RUNS"); do
    rd="$OUT/run-$(printf %02d "$r")"
    mkdir -p "$rd/snaps"
    for s in $SCENARIOS; do
        wait_foreign "$rd/host-load.txt"
        reachable || recover "$rd/host-load.txt" || say "INFRA: still unreachable; running $s anyway (its log will show it)"
        load_line "$s start" >>"$rd/host-load.txt"
        say "round $r/$RUNS: $s"
        wincpu_start "$rd/wincpu-$s.csv"
        "$BRINGUP" --only scenarios --scenarios "$s" "${BARGS[@]}" >>"$OUT/console.log" 2>&1 || true
        load_line "$s end" >>"$rd/host-load.txt"
        wincpu_line "$rd/wincpu-$s.csv" "$s" >>"$rd/host-load.txt"
        if [ -n "$(foreign_qemu)" ]; then
            echo "$(date -Is) $s FOREIGN_QEMU: another qemu-system was running at the end of this run" >>"$rd/host-load.txt"
        fi
        b=$(readlink -f "$REPO_ROOT/bringup-logs/latest")
        mv "$b/scenario-$s.log" "$rd/" 2>/dev/null || echo "$(date -Is) $s INFRA: no scenario log" >>"$rd/host-load.txt"
        if [ -d "$b/snaps/$s" ]; then mv "$b/snaps/$s" "$rd/snaps/$s"; fi
        grep -h "scenario $s\|  -> " "$b/bringup.log" 2>/dev/null | sed "s/^/$s: /" >>"$rd/gates.txt" || true
        rm -rf "$b"
        sleep 1
        say "  $(grep -E '^expect' "$rd/scenario-$s.log" 2>/dev/null | tail -n 1)"
    done
done

# ------------------------------------------------------------------ environment + summary
{
    echo "date (end of campaign): $(date -Is)"
    echo "command line: $CMDLINE"
    echo "git commit of the clone that built the target binaries and ran the analyzer: $(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null)$(git -C "$REPO_ROOT" status --porcelain --untracked-files=no 2>/dev/null | grep -q . && echo ' (tracked files modified)')"
    echo "QNX (hello stage): $(grep -h -m1 '^hello from' "$OUT"/setup/hello.log 2>/dev/null || echo 'n/a (no --setup)')"
    echo "target uname: $(grep -h -m1 '^QNX ' "$OUT"/setup/hello.log 2>/dev/null || echo n/a)"
    echo "target cpus (hello): $(grep -h -m1 '^cpus=' "$OUT"/setup/hello.log 2>/dev/null || echo n/a)"
    echo "QEMU: $(qemu-system-x86_64 --version | head -n 1); vCPUs requested: $QEMU_CPUS; KVM: $([ -w /dev/kvm ] && echo yes || echo no)"
    echo "QEMU networking: user-mode (run_usernet.sh), ssh 127.0.0.1:$TARGET_PORT; image $IMAGE_DIR"
    echo "host: $(uname -sr); $(nproc) logical CPUs visible to WSL; python $(python3 -c 'import platform; print(platform.python_version())')"
    echo "scenario duration: $DURATION s; budget: ${BUDGET:-run_demo.sh default}; rounds: $RUNS; order per round: $SCENARIOS"
    echo
    echo "host load (WSL uptime) before and after every scenario run:"
    for f in "$OUT"/host-load-setup.txt "$OUT"/run-*/host-load.txt; do
        [ -f "$f" ] || continue
        echo "== $(basename "$(dirname "$f")")/$(basename "$f")"
        cat "$f"
    done
} >"$OUT/environment.txt"
python3 "$SUMMARY" "$OUT" --json "$OUT/summary.json" | tee "$OUT/summary.txt"
say "done: $OUT/summary.txt"

if [ "$STOP_VM" = 1 ]; then
    "$REPO_ROOT/qemu/run_usernet.sh" stop 2>&1 | tee -a "$OUT/repeat.log"
fi
