#include <assert.h>
#include "../frontend/sync_context_core.h"
int main(void) {
    LPSyncScope a = {0}, b = {0};
    lp_sync_enter(&a, 0x100, 0x200, 0x1000, 7, 2);
    assert(lp_sync_active(&a, 0x150, 0x0ff0));
    assert(!lp_sync_active(&b, 0x150, 0x0ff0));
    assert(lp_sync_active(&a, 0x200, 0x0ff0));
    assert(!lp_sync_active(&a, 0x200, 0x1000));
    assert(!a.active);
    return 0;
}
