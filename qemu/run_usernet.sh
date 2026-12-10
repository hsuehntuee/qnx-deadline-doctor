#!/usr/bin/env bash
# run_usernet.sh - boot the mkqnximage QEMU image WITHOUT root: user-mode networking
# with the target's sshd forwarded to 127.0.0.1:$TARGET_PORT (default 2222).
#
#   ./run_usernet.sh start      boot headless (console log: $IMAGE_DIR/output/qemu.out);
#                               QEMU_CPUS=4 overrides the image's CPU count
#   ./run_usernet.sh stop       stop the VM
#   ./run_usernet.sh status     running? which pid / port
#   ./run_usernet.sh ssh        ssh into the target
#
# Why: `mkqnximage --run` uses a QEMU bridge (virbr0 + /etc/qemu/bridge.conf + the setuid
# qemu-bridge-helper), which needs sudo to set up and is often missing on WSL2. This runs
# the same command line as mkqnximage's qemu/runimage for x86_64, except for the network.
# The guest gets 10.0.2.15 by DHCP from QEMU; the host reaches it only via the forward.
#
# SPDX-License-Identifier: MIT
set -euo pipefail
. "$(dirname "$0")/common.sh"

TARGET_PORT=${TARGET_PORT:-2222}
cmd=${1:-start}
[ -d "$IMAGE_DIR/output" ] || die "no image in $IMAGE_DIR (run build_image.sh)"
cd "$IMAGE_DIR"
PIDFILE=output/qemu.pid

running() { [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

case "$cmd" in
start)
    if running; then echo "already running (pid $(cat "$PIDFILE"), ssh port $TARGET_PORT)"; exit 0; fi
    # mkqnximage writes the resolved options as shell assignments (OPT_CPU='2' ...)
    OPT_CPU=2; OPT_RAM=1G; OPT_MACADDR=52:54:00:12:34:56
    # shellcheck disable=SC1091
    [ -f output/options ] && . output/options
    OPT_CPU=${QEMU_CPUS:-$OPT_CPU}          # e.g. QEMU_CPUS=4 for an SMP run
    rm -f output/qemu.out
    net=(-netdev "user,id=net0,hostfwd=tcp:127.0.0.1:$TARGET_PORT-:22")
    common=(-m "$OPT_RAM" -kernel output/ifs.bin -display none -monitor none
            -serial file:output/qemu.out -pidfile "$PIDFILE" -daemonize)
    if [ "${OPT_ARCH:-x86_64}" = aarch64le ]; then
        # Same machine as mkqnximage's qemu/runimage for --arch=aarch64le (ARMv8: virt-4.2,
        # Cortex-A57, virtio-mmio devices). No KVM on an x86 host: TCG emulation, so timing
        # is not representative. NOT YET BOOTED: needs qemu-system-aarch64 (apt package
        # qemu-system-arm), which is not installed on the development machine.
        command -v qemu-system-aarch64 >/dev/null ||
            die "qemu-system-aarch64 missing: sudo apt install qemu-system-arm"
        qemu-system-aarch64 -machine virt-4.2 -cpu cortex-a57 -smp "$OPT_CPU" \
            -drive file=output/disk-qemu.vmdk,if=none,id=drv0 -device virtio-blk-device,drive=drv0 \
            "${net[@]}" -device "virtio-net-device,netdev=net0,mac=$OPT_MACADDR" \
            -object rng-random,filename=/dev/urandom,id=rng0 -device virtio-rng-device,rng=rng0 \
            "${common[@]}"
    else
        if [ -w /dev/kvm ]; then cpu=(--enable-kvm --cpu host); else
            echo "WARNING: /dev/kvm not writable - TCG emulation, timing will be poor"; cpu=(--cpu max); fi
        qemu-system-x86_64 -smp "$OPT_CPU" "${cpu[@]}" \
            -drive file=output/disk-qemu.vmdk,if=ide,id=drv0 \
            "${net[@]}" -device "virtio-net-pci,netdev=net0,mac=$OPT_MACADDR" \
            -object rng-random,filename=/dev/urandom,id=rng0 -device virtio-rng-pci,rng=rng0 \
            "${common[@]}"
    fi
    echo "QEMU pid $(cat "$PIDFILE"); console log $IMAGE_DIR/output/qemu.out"
    echo "ssh: ssh -p $TARGET_PORT root@127.0.0.1   (TARGET_IP=127.0.0.1 TARGET_PORT=$TARGET_PORT for the other scripts)"
    ;;
stop)
    if running; then kill "$(cat "$PIDFILE")"; echo "stopped"; else echo "not running"; fi
    rm -f "$PIDFILE"
    ;;
status)
    if running; then echo "running pid $(cat "$PIDFILE") ssh 127.0.0.1:$TARGET_PORT"; else echo "not running"; exit 1; fi
    ;;
ssh)
    # shellcheck disable=SC2086
    exec ssh $SSH_OPTS -o Port="$TARGET_PORT" "$TARGET_USER@127.0.0.1"
    ;;
*)
    sed -n '2,8p' "$0"; exit 2
    ;;
esac
