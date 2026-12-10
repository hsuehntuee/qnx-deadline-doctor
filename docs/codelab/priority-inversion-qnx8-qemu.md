# Codelab: catch and fix a priority inversion on QNX 8.0 in QEMU with kernel event tracing

This codelab is for developers who are new to QNX. You build three small C programs, run them on
QNX 8.0 in QEMU, cause a priority inversion on purpose and find its cause in a kernel event trace.

> Tested on 2026-11-24 with QNX SDP 8.0, which is QNX 8.0.0 for x86_64, in QEMU 8.2 with KVM, on Ubuntu
> 24.04 under WSL2 on Windows 11. Every command and every output below comes from that run.

| | |
|---|---|
| Duration | About 60 minutes |
| You will need | A PC with Ubuntu 24.04 or WSL2 on Windows 11, a free QNX Everywhere license, ~10 GB disk, basic C |
| Target | QNX 8.0 x86_64 running in QEMU, no hardware required |
| You will learn | Building for QNX with `qcc`; QNX native message passing; how QNX priority inheritance protects you and how to break it; capturing and reading a kernel event trace with `tracelogger` and `traceprinter` |

## 1. Why this matters

In a real-time system, a high-priority task such as a brake controller running at 1 kHz often asks
a lower-priority service for data. If a middle-priority task preempts that service while the
high-priority task waits, the high-priority task is in effect running at the service's low
priority. This is a priority inversion, the bug that famously reset the Mars Pathfinder.

The QNX microkernel defends against this by default: when a client sends a message, the server
thread that receives it inherits the client's priority. In this codelab you watch that protection
work, turn it off with one flag, see deadlines get missed and prove the cause from a kernel trace.

## 2. Set up QNX SDP 8.0 and the QEMU target

1. Register at <https://qnx.software/en/developers/get-started/qnx-everywhere> and request the free
   non-commercial license.
2. Install the QNX Software Center on Ubuntu, sign in, and use it to install QNX Software
   Development Platform 8.0 into `~/qnx800`. It takes about 3.6 GB.
3. Install QEMU and give yourself KVM access:
   ```bash
   sudo apt install -y qemu-system-x86 qemu-utils
   sudo usermod -aG kvm $USER   # log out/in (WSL: `wsl --shutdown`)
   ```
4. Build and start a QEMU target image with `mkqnximage`, which ships with the SDP. It works in
   whatever directory you run it from:
   ```bash
   source ~/qnx800/qnxsdp-env.sh
   mkdir -p ~/qnx-vm && cd ~/qnx-vm
   mkqnximage --type=qemu --arch=x86_64 --ssh-ident=$HOME/.ssh/id_ed25519.pub --build
   ```
   If you have no SSH key yet, run `ssh-keygen -t ed25519` first. The image boots the
   instrumented kernel `procnto-smp-instr` with 2 CPUs and 1 GB of RAM.
5. Start it. `mkqnximage --run` connects the VM to the host network bridge `virbr0`, which needs a
   one-time `sudo` setup of `/etc/qemu/bridge.conf` and libvirt. If you don't have that, start the
   same image with QEMU's user-mode networking and forward SSH to port 2222. No root is needed:
   ```bash
   cd ~/qnx-vm
   qemu-system-x86_64 -smp 2 --enable-kvm --cpu host -m 1G \
     -drive file=output/disk-qemu.vmdk,if=ide,id=drv0 -kernel output/ifs.bin \
     -netdev user,id=net0,hostfwd=tcp:127.0.0.1:2222-:22 -device virtio-net-pci,netdev=net0 \
     -display none -serial file:output/qemu.out -pidfile output/qemu.pid -daemonize
   alias qssh='ssh -p 2222 root@127.0.0.1'; alias qscp='scp -P 2222'
   ```
   If you have the bridge, use `mkqnximage --run` and `ssh root@$(mkqnximage --getip | tail -n 1)`
   instead.
6. Check that you can reach it. It boots in a few seconds with KVM:
   ```
   $ qssh uname -a
   QNX ddoc-qemu 8.0.0 2026/10/30-09:10:05EDT x86pc x86_64
   ```

> Checkpoint: you have a QNX 8.0 shell. From here on you write plain C and POSIX with a handful of
> QNX-specific calls.

## 3. The three programs

You build a small system of three processes, all pinned to CPU 0 so they compete for one core:

| Process | Priority | Role |
|---|---|---|
| `client` | 60, high | 1 kHz control loop: each cycle asks `server` for a sensor value. Budget: 500 µs. |
| `server` | 10, low | Answers requests; each takes ~150 µs of CPU. |
| `hog` | 30, medium | Unrelated background work: burns CPU for 5 ms every 50 ms. |

Without priority inheritance, `hog` at priority 30 can preempt `server` at 10 while the server is
working for `client` at 60. That is a textbook inversion.

### 3.1 `common.h`

```c
#pragma once
#include <stdint.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>

/* Busy-wait for `us` microseconds using the free-running cycle counter. */
static inline void spin_us(unsigned us) {
    uint64_t cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    uint64_t end = ClockCycles() + cps * us / 1000000u;
    while (ClockCycles() < end) { }
}

static inline uint64_t cycles_to_us(uint64_t c) {
    return c * 1000000u / SYSPAGE_ENTRY(qtime)->cycles_per_sec;
}
```

### 3.2 `server.c`: a native message-passing server

```c
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <errno.h>
#include <sys/neutrino.h>
#include "common.h"

int main(int argc, char **argv) {
    /* -f : create the channel with _NTO_CHF_FIXED_PRIORITY (disables priority inheritance) */
    int fixed = (argc > 1 && strcmp(argv[1], "-f") == 0);
    unsigned flags = fixed ? _NTO_CHF_FIXED_PRIORITY : 0;

    int chid = ChannelCreate(flags);
    if (chid == -1) { perror("ChannelCreate"); return 1; }
    printf("server: pid=%d chid=%d priority-inheritance=%s\n",
           getpid(), chid, fixed ? "OFF" : "ON");
    fflush(stdout);

    for (;;) {
        int request;
        int rcvid = MsgReceive(chid, &request, sizeof request, NULL);
        if (rcvid == -1) { perror("MsgReceive"); continue; }
        if (rcvid == 0) continue;               /* pulse: ignore */
        spin_us(150);                            /* "read the sensor" */
        int reply = request * 2;
        MsgReply(rcvid, EOK, &reply, sizeof reply);
    }
}
```

`ChannelCreate()`, `MsgReceive()` and `MsgReply()` are the QNX microkernel's native IPC. A server
thread that is RECEIVE-blocked costs nothing. When a client sends, the kernel copies the message
directly into the server's buffer and runs the server at the client's priority, unless the channel
was created with `_NTO_CHF_FIXED_PRIORITY`.

### 3.3 `client.c`: the 1 kHz control loop

```c
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <sys/neutrino.h>
#include <sys/trace.h>
#include "common.h"

int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "usage: client <server_pid> <chid>\n"); return 1; }
    int coid = ConnectAttach(0, atoi(argv[1]), atoi(argv[2]), _NTO_SIDE_CHANNEL, 0);
    if (coid == -1) { perror("ConnectAttach"); return 1; }

    const unsigned budget_us = 500;
    unsigned cycles = 0, misses = 0, worst = 0;
    struct timespec next;
    clock_gettime(CLOCK_MONOTONIC, &next);

    while (cycles < 5000) {                       /* 5 seconds */
        next.tv_nsec += 1000000;                  /* +1 ms */
        if (next.tv_nsec >= 1000000000) { next.tv_nsec -= 1000000000; next.tv_sec++; }
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);

        uint64_t t0 = ClockCycles();
        int req = cycles, value;
        MsgSend(coid, &req, sizeof req, &value, sizeof value);
        spin_us(100);                             /* "compute brake pressure" */
        unsigned us = (unsigned)cycles_to_us(ClockCycles() - t0);

        cycles++;
        if (us > worst) worst = us;
        if (us > budget_us) {
            misses++;
            if (misses == 1) TraceEvent(_NTO_TRACE_INSERTUSRSTREVENT, 100, "DEADLINE MISS");
        }
    }
    printf("client: cycles=%u misses=%u worst=%uus (budget %uus)\n", cycles, misses, worst, budget_us);
    return 0;
}
```

The `TraceEvent(_NTO_TRACE_INSERTUSRSTREVENT, ...)` call drops a user marker into the kernel trace
at the moment of the first miss, so you can find that point in the trace later.

### 3.4 `hog.c`

```c
#include <unistd.h>
#include "common.h"
int main(void) { for (;;) { spin_us(5000); usleep(45000); } }
```

### 3.5 Build and deploy

If you would rather not copy the four files by hand, they are in the repository under
`docs/codelab/src/` together with a Makefile.

```bash
source ~/qnx800/qnxsdp-env.sh
for p in server client hog; do qcc -Vgcc_ntox86_64 -O2 -Wall -o $p $p.c; done
qscp server client hog root@127.0.0.1:/tmp/
```

## 4. Run it with inheritance on

Priority inheritance is the QNX default, so the server needs no flag. Run these on the target over
`qssh`. `on -C 0 -p <prio>` starts a command on CPU 0 at the given priority:

```sh
cd /tmp
on -C 0 -p 10 ./server &                 # prints its pid and chid
on -C 0 -p 30 ./hog &
on -C 0 -p 60 ./client <server_pid> <chid>
```

Output from our run:

```
server: pid=33869845 chid=1 priority-inheritance=ON
client: cycles=5000 misses=3 worst=921us (budget 500us)
```

There are almost no misses. `hog` runs at 30 and `server` was started at 10, but every time the
client sends, the server is boosted to 60 and `hog` can't preempt it. The 3 stray misses come from
QEMU's own timing jitter, and a few are normal on a virtual machine.

## 5. Break it with inheritance off

Restart the server with `-f`, which creates its channel with `_NTO_CHF_FIXED_PRIORITY`, and run the
client again with the server's new pid and chid:

```sh
slay server
on -C 0 -p 10 ./server -f &
on -C 0 -p 60 ./client <server_pid> <chid>
```

Output from our run:

```
server: pid=33951766 chid=1 priority-inheritance=OFF
client: cycles=5000 misses=119 worst=8373us (budget 500us)
```

Roughly one miss per `hog` burst: 100 bursts in 5 seconds, 119 misses. The worst case is a few
milliseconds, about one burst plus virtual-machine noise. The priority-60 loop waited behind a
priority-30 process.

Most bursts cause one miss. When a burst starts, the next client cycle sends its request, and
the server, stuck at priority 10, cannot run until the burst ends. The cycles after that find their
wake-up times already in the past, run straight away, and finish in time because `hog` is asleep
again.

## 6. Prove it with a kernel trace

The QNX 8.0 instrumented kernel can log every scheduling decision and IPC. With `hog` and the
broken `-f` server still running, capture 2 seconds of trace while the client runs:

```sh
tracelogger -w -s 2 -f /tmp/inv.kev &     # -w: wide events (include priorities)
on -C 0 -p 60 ./client <server_pid> <chid>
wait                                      # tracelogger exits after 2 s
```

The `-w` flag selects wide mode, and you need it. Only wide events carry each thread's priority,
and without priorities you cannot tell an inversion from ordinary preemption.

Copy the trace to the host and decode it with `traceprinter`, which ships in the SDP and also runs
on Linux and Windows:

```bash
qscp root@127.0.0.1:/tmp/inv.kev .
traceprinter -f inv.kev > inv.txt
grep -n "DEADLINE MISS" inv.txt
```

Open `inv.txt` at that line and read backwards. Below are the real lines from our run, with
comments added. The pids are 34185237 for the server, 34218006 for `hog` and 34218009 for the
client.

```
t:0x6f82323a81f CPU:01 THREAD :THREADY      pid:34185237 tid:1 priority:10 policy:2  <- server ready, prio 10
t:0x6f82323ba09 CPU:01 THREAD :THREPLY      pid:34218009 tid:1 priority:60 policy:2  <- client sent; waits for reply
t:0x6f82357ccec CPU:00 THREAD :THREADY      pid:34218006 tid:1 priority:30 policy:2  <- hog (30) holds the CPU...
t:0x6f823595ab4 CPU:00 THREAD :THRUNNING    pid:34218006 tid:1 priority:30 policy:2
t:0x6f8235af55e CPU:00 THREAD :THNANOSLEEP  pid:34218006 tid:1 priority:30 policy:2  <- ...until its burst ends
t:0x6f8235af916 CPU:00 THREAD :THRUNNING    pid:34185237 tid:1 priority:10 policy:2  <- only now the server runs, at 10
t:0x6f8235b0b74 CPU:00 COMM   :REC_MESSAGE  rcvid:0x00000001 pid:34185237           <- and receives the request
t:0x6f82361fd24 CPU:00 COMM   :REPLY_MESSAGE tid:1 pid:34218009                     <- reply to the client
t:0x6f82361ff06 CPU:00 THREAD :THREADY      pid:34218009 tid:1 priority:60 policy:2
t:0x6f82366b250 CPU:00 USREVENT:EVENT:100   STR:"DEADLINE MISS", d0:0x44414544 ...   <- our marker
```

The `t:` values are CPU cycle counts, and the header line `TRACE_CYCLES_PER_SEC:: 2987933125`
converts them to time. From the client's send at `...23ba09` to the marker at `...66b250` is
4,388,935 cycles, or 1.47 ms: almost three times the 500 µs budget. Almost all of it passed before the
server, still at priority 10, could even run.

In wide mode the `THREAD` lines carry `priority:`. Check two things. The server runs at priority 10
while it handles a priority-60 client's request, which shows inheritance is off. `hog` runs at 30,
below the client's priority.

Read the lines as a chain. The client is REPLY-blocked on the server. The server is READY and wants
the CPU. `hog` is RUNNING at a priority lower than the client's. That chain is the definition of a
priority inversion, and the kernel recorded every link of it.

## 7. Fix it

Drop `-f` so the server no longer passes `_NTO_CHF_FIXED_PRIORITY`, and rerun step 4. The
misses fall back to the few that step 4 showed.
In real systems the usual fixes are:
* don't disable inheritance on channels that serve real-time clients;
* if a server must run at a fixed priority, run it above every client it serves;
* give real-time clients a dedicated server thread or thread pool to avoid head-of-line blocking.

## 8. Troubleshooting

| Symptom | What to check |
|---|---|
| `ConnectAttach: Operation not permitted` | Run the programs as `root`; creating a channel other processes can connect to needs the public-channel ability. |
| Many misses even with inheritance on | QEMU is running without KVM, in software emulation. Check `ls -l /dev/kvm` and that you are in the `kvm` group, or raise `budget_us` to 2000. A handful in 5000 cycles is normal virtual-machine jitter. |
| `mkqnximage --run` fails with a bridge or `qemu-bridge-helper` error | The host bridge isn't set up; use the user-mode networking command in the QEMU setup section. |
| No misses with `-f` | `hog` is not on the same CPU: check `pidin -p hog` and the runmask, or run QEMU with one CPU. |
| `tracelogger` fails with "not supported" | The image must boot the instrumented kernel, `procnto-smp-instr`. `mkqnximage` images do. |
| `grep "DEADLINE MISS"` finds nothing | The marker is only written on the first miss; check `misses` > 0 and that `-s` covered the run. |

## 9. Going further: automate the trace analysis

Reading thousands of trace lines by hand doesn't scale. Deadline Doctor,
<https://github.com/hsuehntuee/qnx-deadline-doctor>, automates the steps you just did. A
`/dev/ddoc` resource manager keeps the kernel trace in a ring buffer and freezes it after a budget
overrun. The host tool then walks the client, server and preemptor chain and prints:

```
VERDICT: ctrl_loop missed its deadline: 2150 us elapsed vs 800 us budget. Top cause:
PRIORITY_INVERSION (1829 us, 85% of the job).

   1. PRIORITY_INVERSION       1829 us   85.0% of job   confidence: high
      ctrl_loop (prio 60) was blocked while sensor_srv was serving it, and the server was
      preempted for 1829 us by hog (prio 30) - a thread of LOWER priority than ctrl_loop.
      * sensor_srv served ctrl_loop's request at priority 10 (< 60) for 157 us: priority
        inheritance looks disabled (channel created with _NTO_CHF_FIXED_PRIORITY?)
```

That output is trimmed from `docs/results/2vcpu-fresh-clone/scenario-inversion.log`, a snapshot taken on QNX 8.0 in QEMU. The demo gives its control loop an
800 µs budget because QEMU delivers some timer releases late.

Without a QNX target you can still see the analysis. The host tool simulates this scenario on any
machine with Python 3.10+:

```bash
pip install ./host            # from the Deadline Doctor repository
ddoc synth inversion -o inv-sim.txt
ddoc analyze inv-sim.txt --html report.html
```

Every report built from the simulated trace is labelled SYNTHETIC. Use it to learn the output
format. It does not count as evidence.

## Recap

* QNX message passing carries priority along with data, which keeps client/server real-time
  systems deterministic.
* `_NTO_CHF_FIXED_PRIORITY` turns that off, and the kernel trace shows the consequences.
* `tracelogger`, `traceprinter` and one `TraceEvent()` marker are enough to find a timing bug's
  root cause without guessing.
