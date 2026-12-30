#include <assert.h>
#include <stdint.h>
#include "checkpoint/timer-policy.h"
int main(void)
{
    uint64_t mie = UINT64_C(0x2aa);
    assert(lp_guest_timer_policy(mie, false) == UINT64_C(0x20a));
    assert(lp_guest_timer_policy(mie, true) == mie);
    assert(lp_guest_timer_policy(UINT64_C(0x20a), false) == UINT64_C(0x20a));
    assert(lp_guest_timer_policy(UINT64_C(0x20a), true) == UINT64_C(0x20a));
    return 0;
}
