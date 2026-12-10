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
