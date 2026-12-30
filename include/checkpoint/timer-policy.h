#ifndef LOOPPOINT_TIMER_POLICY_H
#define LOOPPOINT_TIMER_POLICY_H

#include <stdbool.h>
#include <stdint.h>

/* Preserve the legacy masking unless the machine explicitly keeps timers. */
static inline uint64_t lp_guest_timer_policy(uint64_t mie, bool keep_timers)
{
    return keep_timers ? mie : mie & ~((UINT64_C(1) << 7) |
                                      (UINT64_C(1) << 5));
}

#endif
