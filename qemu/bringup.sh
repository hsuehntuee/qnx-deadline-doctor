#!/usr/bin/env bash
# bringup.sh - from "QNX SDP 8.0 is installed" to "eight diagnosed demo scenarios" in one go.
#
#   qemu/bringup.sh                      run every stage
#   qemu/bringup.sh --from scenarios     resume at a stage (earlier stages are skipped)
#   qemu/bringup.sh --only calibrate     run one stage
#   qemu/bringup.sh --dry-run            print what would run (works without the SDP)
#
# Options:
#   --scenarios "healthy inversion hol"   which demos to run (default: all eight)
#   --duration SEC        how long each demo runs on the target (default 10)
#   --budget US           task budget (default: run_demo.sh's 800; try 2000 if QEMU has no KVM)
#   --clean-image         rebuild the QEMU image from scratch
#   --stop                stop the VM at the end (default: leave it running)
#
# Networking: QEMU_NET=auto (default) boots with `mkqnximage --run` when its bridge is set up,
# otherwise with qemu/run_usernet.sh (no root; ssh forwarded to 127.0.0.1:${TARGET_PORT:-2222}).
#
# Stages: env build image boot hello deploy scenarios calibrate summary
# Everything is logged to bringup-logs/<timestamp>/ (bringup-logs/latest points at it);
# SUMMARY.md there says what passed, what failed and where to look next.
#
# SPDX-License-Identifier: MIT
set -uo pipefail
. "$(dirname "$0")/common.sh"

STAGES=(env build image boot hello deploy scenarios calibrate summary)
FROM=env
ONLY=""
DRY=0
SCENARIOS="healthy inversion hol preempt pipeline-ok pipeline condvar-ok condvar"
DURATION=10
BUDGET=""
CLEAN_IMAGE=0
STOP_VM=0

usage() { sed -n '2,22p' "$0"; }
while [ $# -gt 0 ]; do
    case "$1" in
    --from) FROM=$2; shift ;;
    --only) ONLY=$2; shift ;;
    --scenarios) SCENARIOS=$2; shift ;;
    --duration) DURATION=$2; shift ;;
    --budget) BUDGET=$2; shift ;;
    --clean-image) CLEAN_IMAGE=1 ;;
    --stop) STOP_VM=1 ;;
    --dry-run|-n) DRY=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
    esac
    shift
done
for s in $FROM $ONLY; do
    [[ " ${STAGES[*]} " == *" $s "* ]] || die "unknown stage '$s' (${STAGES[*]})"
done

expected() {
    case "$1" in
    healthy) echo none ;;
    inversion) echo PRIORITY_INVERSION ;;
    hol) echo HEAD_OF_LINE_BLOCKING ;;
    preempt) echo PREEMPTION ;;
    pipeline) echo PRIORITY_INVERSION ;;
    pipeline-ok) echo none ;;
    condvar) echo PRIORITY_INVERSION ;;
    condvar-ok) echo none ;;
    *) die "unknown scenario '$1'" ;;
    esac
}
for s in $SCENARIOS; do expected "$s" >/dev/null; done

LOGROOT="$REPO_ROOT/bringup-logs/$(date +%Y%m%d-%H%M%S)"
SNAPS="$LOGROOT/snaps"
mkdir -p "$SNAPS"
ln -sfn "$(basename "$LOGROOT")" "$REPO_ROOT/bringup-logs/latest"
declare -A RESULT NOTE

# qnxsdp-env.sh resets PYTHONPATH, so pass it explicitly on every ddoc call
DDOC=(env "PYTHONPATH=$REPO_ROOT/host/src" python3 -m ddoc)
SSH_BATCH="$SSH_OPTS -o BatchMode=yes -o ConnectTimeout=10"
DDOC_SSH=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o "IdentityFile=$SSH_KEY")

say() { echo "[bringup] $*" | tee -a "$LOGROOT/bringup.log"; }

# x LOG CMD...: run a command, appending its output to LOG (and the screen). Honors --dry-run.
x() {
    local log=$1; shift
    echo "+ $*" >>"$log"
    if [ "$DRY" = 1 ]; then echo "  (dry-run) $*"; return 0; fi
    "$@" 2>&1 | tee -a "$log"
    return "${PIPESTATUS[0]}"
}

want() {   # should stage $1 run?
    local s=$1
    if [ -n "$ONLY" ]; then [ "$s" = "$ONLY" ]; return; fi
    local seen=0
    for st in "${STAGES[@]}"; do
        [ "$st" = "$FROM" ] && seen=1
        [ "$st" = "$s" ] && { [ $seen = 1 ]; return; }
    done
    return 1
}

mark() { RESULT[$1]=$2; NOTE[$1]=${3:-}; say "stage $1: $2${3:+ - $3}"; }

load_env() {
    if [ -f "$QNX_SDP/qnxsdp-env.sh" ]; then
        set +u; . "$QNX_SDP/qnxsdp-env.sh" >/dev/null; set -u
        return 0
    fi
    [ "$DRY" = 1 ] && { say "SDP not found at $QNX_SDP (dry-run continues)"; return 0; }
    return 1
}

# The target address is saved as "IP [PORT]" in bringup-logs/target_ip by the boot stage.
# Sets IP (and TARGET_PORT / SSH_BATCH) in the current shell; do not call it in $( ).
load_target() {
    if [ -n "${TARGET_IP:-}" ]; then
        IP=$TARGET_IP
        [ -n "${TARGET_PORT:-}" ] && set_port "$TARGET_PORT"
        return 0
    fi
    if [ -f "$REPO_ROOT/bringup-logs/target_ip" ]; then
        local ip port
        read -r ip port <"$REPO_ROOT/bringup-logs/target_ip"
        IP=$ip
        [ -n "$port" ] && set_port "$port"
    fi
    return 0
}

set_port() {
    export TARGET_PORT=$1
    SSH_BATCH="$SSH_OPTS -o Port=$TARGET_PORT -o BatchMode=yes -o ConnectTimeout=10"
}

ddoc_target() { echo "$TARGET_USER@$IP${TARGET_PORT:+:$TARGET_PORT}"; }

tssh() { ssh $SSH_BATCH "$TARGET_USER@$IP" "$@"; }

# ------------------------------------------------------------------ stages
stage_env() {
    local log="$LOGROOT/env.log" bad=""
    load_env || { mark env FAIL "no SDP at $QNX_SDP - install it first (README, Quick start)"; return 1; }
    for t in python3 ssh scp make qcc mkqnximage traceprinter; do
        if command -v "$t" >/dev/null; then echo "$t: $(command -v "$t")" >>"$log"
        else bad="$bad $t"; fi
    done
    command -v ntox86_64-ar >/dev/null || NOTE[ar]="ntox86_64-ar missing: pass AR=... to make"
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || bad="$bad python>=3.10"
    { qcc -V 2>&1 | head -20; echo "QNX_HOST=${QNX_HOST:-} QNX_TARGET=${QNX_TARGET:-}"; } >>"$log"
    if [ ! -w /dev/kvm ]; then NOTE[kvm]="/dev/kvm not writable: QEMU will be slow, use --budget 2000"; fi
    if [ -n "$bad" ] && [ "$DRY" != 1 ]; then mark env FAIL "missing:$bad"; return 1; fi
    mark env PASS "${NOTE[kvm]:-KVM ok}${NOTE[ar]:+; ${NOTE[ar]}}"
}

stage_build() {
    local log="$LOGROOT/build.log"
    load_env || { mark build FAIL "no SDP"; return 1; }
    if x "$log" make -C "$REPO_ROOT/target" ARCH=x86_64; then
        local w; w=$(grep -c 'warning:' "$log" || true)
        mark build PASS "$w warning(s), see build.log"
    else
        say "build failed with -std=c11; retrying with gnu11"
        if x "$log" make -C "$REPO_ROOT/target" ARCH=x86_64 CSTD=-std=gnu11; then
            mark build WARN "needed CSTD=-std=gnu11: find the hidden symbol in build.log"
        else
            mark build FAIL "see build.log (first error: $(grep -m1 'error' "$log" | cut -c1-120))"
            return 1
        fi
    fi
    # the codelab's programs, exactly as printed in the tutorial (not fatal for the demo)
    if ! x "$LOGROOT/build-codelab.log" make -C "$REPO_ROOT/docs/codelab/src"; then
        NOTE[build]="${NOTE[build]}; CODELAB code does not compile (build-codelab.log)"
        RESULT[build]=WARN
        say "codelab sources failed to compile: fix them in the codelab text too"
    fi
}

stage_image() {
    local log="$LOGROOT/image.log" args=()
    [ "$CLEAN_IMAGE" = 1 ] && args+=(--clean)
    if x "$log" "$REPO_ROOT/qemu/build_image.sh" "${args[@]}"; then mark image PASS "$IMAGE_DIR"
    else mark image FAIL "see image.log"; return 1; fi
}

stage_boot() {
    local log="$LOGROOT/boot.log"
    load_env || { mark boot FAIL "no SDP"; return 1; }
    if [ "$DRY" = 1 ]; then x "$log" "$REPO_ROOT/qemu/run_image.sh" -b; IP=192.0.2.1; mark boot PASS dry-run; return 0; fi
    load_target
    if [ -z "$IP" ] || ! tssh true 2>/dev/null; then
        if use_usernet; then
            say "QEMU bridge not set up (needs sudo): booting with user-mode networking (run_usernet.sh)"
            set_port "${TARGET_PORT:-2222}"
            "$REPO_ROOT/qemu/run_usernet.sh" start 2>&1 | tee -a "$log"
            IP=127.0.0.1
        else
            TARGET_PORT=""
            timeout 300 "$REPO_ROOT/qemu/run_image.sh" -b 2>&1 | tee -a "$log"
            IP=$(grep -m1 'Target IP:' "$log" | awk '{print $3}')
        fi
    fi
    [ -n "$IP" ] || { mark boot FAIL "no IP from mkqnximage --getip; set TARGET_IP=<ip from ifconfig on the console>"; return 1; }
    local n=0
    until tssh true 2>>"$log"; do
        n=$((n + 1)); [ $n -gt 24 ] && { mark boot FAIL "no ssh to $IP after 2 min (see boot.log)"; return 1; }
        sleep 5
    done
    echo "$IP ${TARGET_PORT:-}" >"$REPO_ROOT/bringup-logs/target_ip"
    mark boot PASS "target $IP${TARGET_PORT:+ port $TARGET_PORT} reachable over ssh"
}

need_ip() {
    [ "$DRY" = 1 ] && { IP=${IP:-192.0.2.1}; return 0; }
    [ -n "$IP" ] || load_target
    [ -n "$IP" ] && tssh true 2>/dev/null
}

stage_hello() {
    local log="$LOGROOT/hello.log" bin="$REPO_ROOT/target/build/x86_64/hello"
    need_ip || { mark hello FAIL "target not reachable (run the boot stage)"; return 1; }
    [ -f "$bin" ] || [ "$DRY" = 1 ] || { mark hello FAIL "$bin missing (build stage)"; return 1; }
    x "$log" scp $SSH_BATCH "$bin" "$TARGET_USER@$IP:/tmp/hello" || { mark hello FAIL "scp failed"; return 1; }
    x "$log" ssh $SSH_BATCH "$TARGET_USER@$IP" \
        'uname -a; /tmp/hello; echo "--- tools"; for t in tracelogger tee slay pidin on; do printf "%s: " $t; command -v $t || echo MISSING; done; echo "--- df"; df -h /tmp 2>/dev/null || df /tmp; echo "--- pidin info"; pidin info 2>/dev/null | head -12' \
        || { mark hello FAIL "running hello failed"; return 1; }
    if grep -qE '^[a-z_]+: MISSING$' "$log"; then
        mark hello WARN "target tools missing: $(grep -E '^[a-z_]+: MISSING$' "$log" | cut -d: -f1 | tr '\n' ' ')"
    elif grep -q 'TraceEvent.*FAILED' "$log"; then
        mark hello WARN "TraceEvent failed: kernel not instrumented? (hello.log)"
    else
        mark hello PASS "$(grep -m1 '^hello from' "$log" 2>/dev/null || echo ran)"
    fi
}

stage_deploy() {
    local log="$LOGROOT/deploy.log"
    need_ip || { mark deploy FAIL "target not reachable"; return 1; }
    if TARGET_IP=$IP TARGET_PORT=${TARGET_PORT:-} x "$log" "$REPO_ROOT/qemu/deploy.sh" -t "$IP"; then mark deploy PASS "to $IP:$REMOTE_DIR"
    else mark deploy FAIL "see deploy.log"; return 1; fi
}

first_kev() { ls "$1"/snap-*.kev 2>/dev/null | sort -V | head -n 1; }

stage_scenarios() {
    need_ip || { mark scenarios FAIL "target not reachable"; return 1; }
    local fails=0 s exp log res kev opts
    opts="-s -t $DURATION -d /tmp/ddoc/\$S"
    [ -n "$BUDGET" ] && opts="$opts -b $BUDGET"
    for s in $SCENARIOS; do
        exp=$(expected "$s"); log="$LOGROOT/scenario-$s.log"
        say "scenario $s (expect $exp)"
        x "$log" ssh $SSH_BATCH "$TARGET_USER@$IP" \
            "S=$s; rm -rf /tmp/ddoc/\$S; cd $REMOTE_DIR && ./run_demo.sh $opts \$S"
        res=$(grep -m1 '^RESULT' "$log" || echo "RESULT none")
        x "$log" "${DDOC[@]}" pull --target "$(ddoc_target)" "${DDOC_SSH[@]}" \
            --remote-dir "/tmp/ddoc/$s" --dest "$SNAPS/$s"
        kev=$(first_kev "$SNAPS/$s")
        if [ "$DRY" = 1 ]; then
            RESULT[s_$s]=dry-run; NOTE[s_$s]="expect $exp"
            x "$log" "${DDOC[@]}" analyze "$SNAPS/$s/snap-1.kev" --expect "$exp"
            continue
        fi
        if [ "$exp" = none ]; then
            # healthy: under 2% misses, and no miss caused by another thread (a VM's timer
            # latency or lost CPU time can still cause a few RELEASE_LATENCY/SELF_EXECUTION ones)
            local cycles misses ok=1
            cycles=$(sed -n 's/.*done: cycles=\([0-9]*\).*/\1/p' "$log" | tail -n 1)
            misses=$(sed -n 's/.*done: cycles=[0-9]* misses=\([0-9]*\).*/\1/p' "$log" | tail -n 1)
            if [ -z "$cycles" ] || [ "$cycles" = 0 ] || [ $((misses * 50)) -gt "$cycles" ]; then ok=0; fi
            if [ -n "$kev" ]; then
                x "$log" "${DDOC[@]}" analyze "$kev" --html "${kev%.kev}.html" >/dev/null
                x "$log" "${DDOC[@]}" check "$SNAPS/$s" --expect-absent interference || ok=0
            fi
            if [ $ok = 1 ]; then RESULT[s_$s]=PASS; else RESULT[s_$s]=FAIL; fails=$((fails + 1)); fi
            NOTE[s_$s]="$res; $(grep '^expect absent' "$log" 2>/dev/null | tail -n 1)"
        elif [ -z "$kev" ]; then
            RESULT[s_$s]=FAIL; NOTE[s_$s]="no snapshot ($res): tune run_demo.sh knobs"; fails=$((fails + 1))
        else
            x "$log" "${DDOC[@]}" analyze "$kev" --html "${kev%.kev}.html" \
                --perfetto "${kev%.kev}.perfetto.json" >/dev/null
            # Judge the run by the dominant cause over ALL its snapshots: the first snapshot
            # holds only the first few misses, which can be startup or VM effects.
            if x "$log" "${DDOC[@]}" check "$SNAPS/$s" --expect "$exp"; then
                RESULT[s_$s]=PASS
            else
                RESULT[s_$s]=FAIL; fails=$((fails + 1))
            fi
            NOTE[s_$s]="$res; $(grep '^expect' "$log" 2>/dev/null | tail -n 1)"
        fi
        say "  -> ${RESULT[s_$s]} ${NOTE[s_$s]}"
    done
    if [ "$DRY" = 1 ]; then mark scenarios dry-run "$SCENARIOS"
    elif [ $fails = 0 ]; then mark scenarios PASS "$SCENARIOS"; else mark scenarios FAIL "$fails scenario(s) off"; fi
}

stage_calibrate() {
    local log="$LOGROOT/calibrate.log" kev="" fmt d
    for d in inversion preempt hol; do kev=${kev:-$(first_kev "$SNAPS/$d")}; done
    if [ -z "$kev" ]; then
        kev=$(ls "$REPO_ROOT"/bringup-logs/*/snaps/*/snap-*.kev 2>/dev/null | tail -n 1)
    fi
    [ -n "$kev" ] || [ "$DRY" = 1 ] || { mark calibrate FAIL "no snapshot to calibrate on (scenarios stage)"; return 1; }
    load_env || true
    kev=${kev:-$SNAPS/inversion/snap-1.kev}
    fmt=$(PYTHONPATH="$REPO_ROOT/host/src" python3 -c 'from ddoc.traceprinter import TRACEPRINTER_FORMAT as f; print(f)')
    x "$log" sh -c "traceprinter -f '$kev' -p '$fmt' > '${kev%.kev}.txt'"
    x "$log" sh -c "traceprinter -f '$kev' > '${kev%.kev}.default.txt'"
    x "$log" "${DDOC[@]}" calibrate "${kev%.kev}.txt"
    local rc=$?
    x "$LOGROOT/calibrate-default.log" "${DDOC[@]}" calibrate "${kev%.kev}.default.txt"
    [ "$DRY" = 1 ] || head -n 80 "${kev%.kev}.default.txt" >"$LOGROOT/trace-head.txt"
    if [ $rc = 0 ]; then mark calibrate PASS "no FAIL items; check WARNs in calibrate.log"
    else mark calibrate FAIL "FAIL items in calibrate.log: fix semantics.py/traceprinter.py"; fi
}

stage_summary() {
    local f="$LOGROOT/SUMMARY.md" st
    {
        echo "# Bring-up $(basename "$LOGROOT")"
        echo
        echo "| stage | result | note |"
        echo "|---|---|---|"
        for st in "${STAGES[@]}"; do
            [ "$st" = summary ] && continue
            echo "| $st | ${RESULT[$st]:-skipped} | ${NOTE[$st]:-} |"
        done
        echo
        echo "| scenario | result | note |"
        echo "|---|---|---|"
        for st in $SCENARIOS; do echo "| $st | ${RESULT[s_$st]:-skipped} | ${NOTE[s_$st]:-} |"; done
        echo
        echo "Logs: one file per stage in this directory. Snapshots, HTML and Perfetto files: snaps/<scenario>/."
        echo "Each stage log is listed above."
    } >"$f"
    cat "$f"
    if [ "$STOP_VM" = 1 ]; then
        "$REPO_ROOT/qemu/run_usernet.sh" stop 2>/dev/null | tee -a "$LOGROOT/boot.log"
        if ! use_usernet; then x "$LOGROOT/boot.log" "$REPO_ROOT/qemu/run_image.sh" stop; fi
    fi
}

# ------------------------------------------------------------------ main
say "logs in $LOGROOT$([ "$DRY" = 1 ] && echo ' (dry-run)')"
load_env || true   # traceprinter / QNX_HOST for every stage, also with --from / --only
IP=""
for st in "${STAGES[@]}"; do
    want "$st" || [ "$st" = summary ] || continue
    if ! "stage_$st"; then
        case "$st" in
        env|build|image|boot) say "stopping: stage $st failed"; stage_summary; exit 1 ;;
        esac
    fi
done
