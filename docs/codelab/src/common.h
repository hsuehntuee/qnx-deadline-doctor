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
