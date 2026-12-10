#!/usr/bin/env bash
# build_image.sh - build a QNX 8.0 QEMU target image with mkqnximage.
#
#   ./build_image.sh            build (or reuse) the image in $IMAGE_DIR
#   ./build_image.sh --clean    force a clean rebuild
#   MKQNXIMAGE_EXTRA="--secpol=open" ./build_image.sh     extra mkqnximage options
#                               (secpol images, see target/secpol)
#
# Only options documented for SDP 8.0 mkqnximage are used:
#   --type=qemu --arch=... --hostname=... --ssh-ident=... [--clean] [--build]
#
# SPDX-License-Identifier: MIT
set -euo pipefail
. "$(dirname "$0")/common.sh"

EXTRA=()
for a in "$@"; do
    case "$a" in
    --clean) EXTRA+=(--clean) ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) die "unknown argument: $a" ;;
    esac
done

qnx_env

if [ ! -f "$SSH_KEY.pub" ]; then
    echo "No $SSH_KEY.pub - generating a key pair for the VM"
    ssh-keygen -t ed25519 -N "" -f "$SSH_KEY"
fi

if [ ! -e /dev/kvm ]; then
    echo "WARNING: /dev/kvm missing - QEMU will run without KVM (TCG), much slower."
    echo "         Timing numbers will be noisier."
elif [ ! -w /dev/kvm ]; then
    echo "WARNING: /dev/kvm not writable - try: sudo usermod -aG kvm \$USER (then re-login)"
fi

mkdir -p "$IMAGE_DIR"
cd "$IMAGE_DIR"

# --ssh-ident takes the public key file to install for root (SDP 8.0 mkqnximage).
SSH_IDENT=${SSH_IDENT:-$SSH_KEY.pub}

set -x
# --data-size: the default 60 MB data partition (which holds /tmp) is too small for a
# flight recorder that writes 1-5 MB snapshots; ddocd also prunes to its newest 20.
mkqnximage --type=qemu --arch="$IMAGE_ARCH" --hostname="$IMAGE_HOSTNAME" \
           --ssh-ident="$SSH_IDENT" --data-size="${IMAGE_DATA_MB:-512}" --build "${EXTRA[@]}"            ${MKQNXIMAGE_EXTRA:-}
set +x

echo
echo "Image ready in $IMAGE_DIR"
echo "Next:  ./run_image.sh        (console)   or   ./run_image.sh -b   (headless)"
