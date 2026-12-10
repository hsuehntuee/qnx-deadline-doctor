# common.sh - shared settings for the qemu/ helper scripts (sourced, not run).
# Every value can be overridden from the environment.
#
# SPDX-License-Identifier: MIT

QNX_SDP=${QNX_SDP:-$HOME/qnx800}                      # SDP 8.0 install dir
IMAGE_DIR=${IMAGE_DIR:-$HOME/qnx800-images/ddoc-x86_64} # mkqnximage works in the cwd
IMAGE_ARCH=${IMAGE_ARCH:-x86_64}
IMAGE_HOSTNAME=${IMAGE_HOSTNAME:-ddoc-qemu}
SSH_KEY=${SSH_KEY:-$HOME/.ssh/id_ed25519}             # private key; .pub goes into the image
TARGET_USER=${TARGET_USER:-root}
REMOTE_DIR=${REMOTE_DIR:-ddoc}                        # relative to root's home on the target
TARGET_PORT=${TARGET_PORT:-}                          # ssh port; 2222 with run_usernet.sh
QEMU_NET=${QEMU_NET:-auto}                            # auto | bridge (mkqnximage --run) | user (run_usernet.sh)

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd)

# Throw-away VM: its host key changes on every image rebuild.
SSH_OPTS="-i $SSH_KEY -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR${TARGET_PORT:+ -o Port=$TARGET_PORT}"

# Is the QEMU bridge that `mkqnximage --run` needs set up on this host? (it needs sudo once)
bridge_ready() {
    [ -f /etc/qemu/bridge.conf ] && { ip link show virbr0 >/dev/null 2>&1 || ip link show br0 >/dev/null 2>&1; }
}
use_usernet() {
    case "$QEMU_NET" in
    user) return 0 ;;
    bridge) return 1 ;;
    *) ! bridge_ready ;;
    esac
}

die() { echo "$(basename "$0"): $*" >&2; exit 1; }

qnx_env() {
    [ -f "$QNX_SDP/qnxsdp-env.sh" ] || die "QNX SDP 8.0 not found at $QNX_SDP (set QNX_SDP=...)"
    # the SDP env script is not written for `set -u`
    set +u
    # shellcheck disable=SC1091
    . "$QNX_SDP/qnxsdp-env.sh" >/dev/null
    set -u
    command -v mkqnximage >/dev/null || die "mkqnximage not in PATH after sourcing qnxsdp-env.sh"
}

target_ip() {
    if [ -n "${TARGET_IP:-}" ]; then
        echo "$TARGET_IP"
        return
    fi
    qnx_env
    [ -d "$IMAGE_DIR" ] || die "no image in $IMAGE_DIR (run build_image.sh) or set TARGET_IP"
    # --getip waits until the image is running
    (cd "$IMAGE_DIR" && mkqnximage --getip) | tail -n 1
}
