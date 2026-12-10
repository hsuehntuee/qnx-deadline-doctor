#!/usr/bin/env bash
# build_secure_image.sh - build a QNX 8.0 QEMU image that ENFORCES a security policy
# (mkqnximage --secpol=secure) made of:
#
#   target/secpol/mkqnximage-base.policy   the stock image's services (recorded by secpolgenerate)
#   target/secpol/ddoc.policy              ddocd_t and ddoc_task_t
#   target/secpol/ddoc-demo.policy         the demo workload started from the root shell
#
#   qemu/build_secure_image.sh             build into ~/qnx800-images/ddoc-x86_64-secure
#   qemu/build_secure_image.sh --open      policy-GENERATION image instead (secpolgenerate,
#                                          everything allowed and recorded in /dev/secpolgenerate)
#
# Then boot it on its own port and run the demo with the types:
#   IMAGE_DIR=~/qnx800-images/ddoc-x86_64-secure TARGET_PORT=2225 qemu/run_usernet.sh start
#   TARGET_IP=127.0.0.1 TARGET_PORT=2225 qemu/deploy.sh -t 127.0.0.1
#   ssh -p 2225 root@127.0.0.1 'cd ddoc && DDOCD_LAUNCH="on -T ddocd_t" \
#       TASK_LAUNCH="on -T ddoc_task_t" ./run_demo.sh pipeline'
#
# SPDX-License-Identifier: MIT
set -euo pipefail
. "$(dirname "$0")/common.sh"

MODE=secure
[ "${1:-}" = --open ] && MODE=open
export IMAGE_DIR=${SECURE_IMAGE_DIR:-$HOME/qnx800-images/ddoc-x86_64-$MODE}
qnx_env
P="$IMAGE_DIR.policy"
mkdir -p "$(dirname "$P")"
cat "$REPO_ROOT/target/secpol/mkqnximage-base.policy" \
    "$REPO_ROOT/target/secpol/ddoc.policy" \
    "$REPO_ROOT/target/secpol/ddoc-demo.policy" >"$P"
secpolcompile -o "${P%.policy}.bin" "$P"           # fail early on a syntax error
echo "policy: $P (compiles)"
if [ "$MODE" = secure ]; then
    MKQNXIMAGE_EXTRA="--secpol=secure --policy=$P" "$REPO_ROOT/qemu/build_image.sh"
else
    MKQNXIMAGE_EXTRA="--secpol=open --policy=$P" "$REPO_ROOT/qemu/build_image.sh"
fi
