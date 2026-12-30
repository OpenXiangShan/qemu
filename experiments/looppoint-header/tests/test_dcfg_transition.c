#include <assert.h>
#include "../frontend/dcfg_transition.h"
int main(void) {
    assert(lp_dcfg_edge_kind(1,0x100,2,0x102,true,false)==6);
    assert(lp_dcfg_edge_kind(1,0x100,4,0x200,false,true)==1);
    assert(lp_dcfg_edge_kind(2,0x200,2,0x104,false,true)==2);
    /* Kernel scheduling does not break the same guest thread's user flow. */
    assert(lp_dcfg_edge_kind(0,0x100,4,0x104,true,false)==0);
    assert(lp_dcfg_edge_kind(0,0x100,4,0x200,true,true)==4);
    assert(lp_dcfg_edge_kind(0,0x100,4,0x200,false,true)==3);
    /* Returning to a caller is not a second entry into its loop body. */
    assert(!lp_dcfg_observed_entry(true,2,0x200,0x100,true));
    assert(lp_dcfg_observed_entry(true,1,0x100,0x200,true));
    assert(lp_dcfg_observed_entry(false,0,0,0x100,false));
    assert(lp_dcfg_observed_entry(true,2,0x200,0x100,false));
    return 0;
}
