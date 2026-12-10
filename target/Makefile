# Deadline Doctor - on-target components for QNX SDP 8.0
#
#   source ~/qnx800/qnxsdp-env.sh
#   make                         # x86_64 (QEMU)      -> build/x86_64/
#   make ARCH=aarch64le          # e.g. Raspberry Pi  -> build/aarch64le/
#   make install DESTDIR=/path   # stage bin/ + scripts under $(DESTDIR)$(PREFIX)
#
# Everything a target needs ends up flat in build/<arch>/ (binaries +
# run_demo.sh), which is what qemu/deploy.sh copies to the VM.
#
# SPDX-License-Identifier: MIT

ARCH ?= x86_64

ifeq ($(ARCH),x86_64)
  QCC_VARIANT  := gcc_ntox86_64
  TOOL_PREFIX  := ntox86_64-
else ifeq ($(ARCH),aarch64le)
  QCC_VARIANT  := gcc_ntoaarch64le
  TOOL_PREFIX  := ntoaarch64-
else
  $(error ARCH must be x86_64 or aarch64le, got '$(ARCH)')
endif

ifeq ($(origin QNX_HOST),undefined)
  $(warning QNX_HOST is not set - did you 'source qnxsdp-env.sh'?)
endif

CC      := qcc -V$(QCC_VARIANT)
# binutils prefix in SDP 8.0: $QNX_HOST/usr/bin/ntox86_64-ar (checked on 8.0.0).
# Override with `make AR=...` if your SDP names it differently.
ifeq ($(origin AR),default)
  AR    := $(TOOL_PREFIX)ar
endif

# C11 + POSIX; _QNX_SOURCE exposes the QNX extensions (ClockCycles,
# MsgSend, resmgr, sched_curpriority, ...) under a strict -std.
# Builds warning-free with -std=c11 on SDP 8.0.0; if a QNX header hides something, build with
# `make CSTD=-std=gnu11`.
CSTD     ?= -std=c11
OPTFLAGS ?= -O2 -g
CPPFLAGS += -D_QNX_SOURCE -Iinclude -Idemo -Iddocd
CFLAGS   += $(CSTD) $(OPTFLAGS) -Wall -Wextra
LDFLAGS  +=
# Everything used (pthreads, resmgr/dispatch, message passing, tracing,
# posix_spawn) lives in libc on QNX: no extra libraries needed.
LDLIBS   +=

BUILD   := build/$(ARCH)
OBJDIR  := $(BUILD)/obj

PREFIX  ?= /opt/ddoc
DESTDIR ?=

HEADERS := $(wildcard include/ddoc/*.h) $(wildcard ddocd/*.h) $(wildcard demo/*.h)

LIB_SRCS   := lib/ddoc.c
DDOCD_SRCS := ddocd/ddocd.c ddocd/resmgr.c ddocd/recorder.c ddocd/state.c
COMMON_SRCS:= demo/demo_common.c
DEMOS      := sensor_srv ctrl_loop hog bulk_client hello av_sensor av_fusion av_control av_actuator cv_offload
TOOLS      := ddoc_stream
SCRIPTS    := scripts/run_demo.sh

obj = $(patsubst %.c,$(OBJDIR)/%.o,$(1))

LIBDDOC    := $(BUILD)/libddoc.a
BINS       := $(BUILD)/ddocd $(addprefix $(BUILD)/,$(DEMOS) $(TOOLS))
SCRIPT_OUT := $(addprefix $(BUILD)/,$(notdir $(SCRIPTS)))

.PHONY: all lib ddocd demo scripts install clean distclean help

all: $(LIBDDOC) $(BINS) $(SCRIPT_OUT)

lib:   $(LIBDDOC)
ddocd: $(BUILD)/ddocd
demo:  $(addprefix $(BUILD)/,$(DEMOS))
scripts: $(SCRIPT_OUT)

# Small project: every object depends on every header (simple and correct).
$(OBJDIR)/%.o: %.c $(HEADERS) Makefile
	@mkdir -p $(dir $@)
	$(CC) $(CPPFLAGS) $(CFLAGS) -c -o $@ $<

$(LIBDDOC): $(call obj,$(LIB_SRCS))
	@mkdir -p $(dir $@)
	rm -f $@
	$(AR) rcs $@ $^

$(BUILD)/ddocd: $(call obj,$(DDOCD_SRCS))
	$(CC) $(LDFLAGS) -o $@ $^ $(LDLIBS)

$(BUILD)/ctrl_loop: $(call obj,demo/ctrl_loop.c $(COMMON_SRCS)) $(LIBDDOC)
	$(CC) $(LDFLAGS) -o $@ $(filter %.o,$^) $(LIBDDOC) $(LDLIBS)

$(BUILD)/cv_offload: $(call obj,demo/cv_offload.c $(COMMON_SRCS)) $(LIBDDOC)
	$(CC) $(LDFLAGS) -o $@ $(filter %.o,$^) $(LIBDDOC) $(LDLIBS)

$(BUILD)/sensor_srv: $(call obj,demo/sensor_srv.c $(COMMON_SRCS))
	$(CC) $(LDFLAGS) -o $@ $^ $(LDLIBS)

$(BUILD)/hog: $(call obj,demo/hog.c $(COMMON_SRCS))
	$(CC) $(LDFLAGS) -o $@ $^ $(LDLIBS)

$(BUILD)/bulk_client: $(call obj,demo/bulk_client.c $(COMMON_SRCS))
	$(CC) $(LDFLAGS) -o $@ $^ $(LDLIBS)

$(BUILD)/hello: $(call obj,demo/hello.c)
	$(CC) $(LDFLAGS) -o $@ $^ $(LDLIBS)

# live mode: streams /dev/ddoc + new snapshots to `ddoc live` over one ssh channel
$(BUILD)/ddoc_stream: $(call obj,stream/ddoc_stream.c)
	$(CC) $(LDFLAGS) -o $@ $^ $(LDLIBS)

# The AV pipeline: one source, four programs (distinct names in the kernel trace).
AV_ROLES := sensor:ROLE_SENSOR fusion:ROLE_FUSION control:ROLE_CONTROL actuator:ROLE_ACTUATOR
$(OBJDIR)/demo/av_%.o: demo/av_node.c $(HEADERS) Makefile
	@mkdir -p $(dir $@)
	$(CC) $(CPPFLAGS) $(CFLAGS) -DAV_ROLE=$(patsubst $*:%,%,$(filter $*:%,$(AV_ROLES))) -c -o $@ $<

$(BUILD)/av_%: $(OBJDIR)/demo/av_%.o $(call obj,$(COMMON_SRCS)) $(LIBDDOC)
	$(CC) $(LDFLAGS) -o $@ $(filter %.o,$^) $(LIBDDOC) $(LDLIBS)

$(BUILD)/%.sh: scripts/%.sh
	@mkdir -p $(dir $@)
	cp $< $@
	chmod 755 $@

install: all
	@test -n "$(DESTDIR)" || { echo "usage: make install DESTDIR=/staging/dir [PREFIX=$(PREFIX)]"; exit 1; }
	mkdir -p $(DESTDIR)$(PREFIX)/bin $(DESTDIR)$(PREFIX)/lib $(DESTDIR)$(PREFIX)/include/ddoc
	cp $(BINS) $(SCRIPT_OUT) $(DESTDIR)$(PREFIX)/bin/
	cp $(LIBDDOC) $(DESTDIR)$(PREFIX)/lib/
	cp include/ddoc/ddoc.h include/ddoc/ddoc_proto.h $(DESTDIR)$(PREFIX)/include/ddoc/
	chmod 755 $(addprefix $(DESTDIR)$(PREFIX)/bin/,$(notdir $(BINS) $(SCRIPT_OUT)))

clean:
	rm -rf $(BUILD)

distclean:
	rm -rf build

help:
	@echo "targets: all lib ddocd demo scripts install clean distclean"
	@echo "vars:    ARCH=x86_64|aarch64le  DESTDIR=  PREFIX=$(PREFIX)  OPTFLAGS=  CSTD="
