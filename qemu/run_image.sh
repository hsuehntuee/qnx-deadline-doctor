#!/usr/bin/env bash
# run_image.sh - start / stop the QNX 8.0 QEMU image built by build_image.sh.
#
#   ./run_image.sh          run with the QNX console in this terminal
#                           (quit QEMU: Ctrl-A then x)
#   ./run_image.sh -b       run headless in the background, print the IP
#   ./run_image.sh ip       print the IP of the running image
#   ./run_image.sh ssh      ssh into the running image as root
#   ./run_image.sh stop     stop the running image
#
# SPDX-License-Identifier: MIT
set -euo pipefail
. "$(dirname "$0")/common.sh"

cmd=${1:-console}
qnx_env
[ -d "$IMAGE_DIR" ] || die "no image in $IMAGE_DIR - run ./build_image.sh first"
cd "$IMAGE_DIR"

case "$cmd" in
console)
    exec mkqnximage --run
    ;;
-b|--background)
    mkqnximage --run=-h
    echo "Waiting for the target to come up..."
    ip=$(mkqnximage --getip | tail -n 1)
    echo "Target IP: $ip"
    echo "  ssh $SSH_OPTS $TARGET_USER@$ip"
    ;;
ip)
    mkqnximage --getip | tail -n 1
    ;;
ssh)
    ip=$(mkqnximage --getip | tail -n 1)
    # shellcheck disable=SC2086
    exec ssh $SSH_OPTS "$TARGET_USER@$ip"
    ;;
stop)
    mkqnximage --stop
    ;;
-h|--help)
    sed -n '2,11p' "$0"
    ;;
*)
    die "unknown command '$cmd' (console | -b | ip | ssh | stop)"
    ;;
esac
