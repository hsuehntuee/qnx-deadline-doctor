# Builds the codelab programs exactly as printed in priority-inversion-qnx8-qemu.md.
#   source ~/qnx800/qnxsdp-env.sh && make -C docs/codelab/src
# SPDX-License-Identifier: MIT
CC     := qcc -Vgcc_ntox86_64
CFLAGS := -O2 -Wall
PROGS  := server client hog

all: $(PROGS)
%: %.c common.h
	$(CC) $(CFLAGS) -o $@ $<
clean:
	rm -f $(PROGS)
.PHONY: all clean
