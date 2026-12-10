#!/usr/bin/env bash
# deploy.sh - copy the on-target build (binaries + run_demo.sh) to the VM.
#
#   ./deploy.sh                 build/x86_64 -> root@<mkqnximage --getip>:ddoc/
#                               (ddocd, demo binaries, hello, run_demo.sh)
#   ./deploy.sh -a aarch64le    other architecture
#   ./deploy.sh -t 192.168.122.45 -r /data/ddoc
#   ./deploy.sh -m              run `make` first
#   ./deploy.sh -x healthy      ...then run that demo scenario on the target
#
# SPDX-License-Identifier: MIT
set -euo pipefail
. "$(dirname "$0")/common.sh"

ARCH=x86_64
DO_MAKE=0
SCENARIO=""

usage() { sed -n '2,9p' "$0"; }

while getopts "a:t:r:mx:h" opt; do
    case $opt in
    a) ARCH=$OPTARG ;;
    t) TARGET_IP=$OPTARG ;;
    r) REMOTE_DIR=$OPTARG ;;
    m) DO_MAKE=1 ;;
    x) SCENARIO=$OPTARG ;;
    h) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
    esac
done

BUILD_DIR="$REPO_ROOT/target/build/$ARCH"

if [ "$DO_MAKE" = 1 ]; then
    qnx_env
    make -C "$REPO_ROOT/target" ARCH="$ARCH"
fi

FILES=()
for f in ddocd sensor_srv ctrl_loop hog bulk_client hello av_sensor av_fusion av_control av_actuator cv_offload ddoc_stream run_demo.sh; do
    [ -f "$BUILD_DIR/$f" ] || die "$BUILD_DIR/$f missing - run 'make -C target ARCH=$ARCH' (or ./deploy.sh -m)"
    FILES+=("$BUILD_DIR/$f")
done

IP=$(target_ip)
[ -n "$IP" ] || die "could not determine target IP (set TARGET_IP=...)"
DEST="$TARGET_USER@$IP"

echo "Deploying ${#FILES[@]} files to $DEST:$REMOTE_DIR/"
# shellcheck disable=SC2086
ssh $SSH_OPTS "$DEST" "mkdir -p '$REMOTE_DIR'"
# shellcheck disable=SC2086
scp $SSH_OPTS "${FILES[@]}" "$DEST:$REMOTE_DIR/"
# shellcheck disable=SC2086
ssh $SSH_OPTS "$DEST" "chmod 755 '$REMOTE_DIR'/*"
echo "Done.  On the target:  cd $REMOTE_DIR && ./run_demo.sh inversion"

if [ -n "$SCENARIO" ]; then
    # shellcheck disable=SC2086
    ssh $SSH_OPTS "$DEST" "cd '$REMOTE_DIR' && ./run_demo.sh '$SCENARIO'"
fi
