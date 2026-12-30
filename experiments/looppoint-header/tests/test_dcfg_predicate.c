#include <assert.h>
#include "../frontend/dcfg_predicate.h"
int main(void) {
    assert(lp_dcfg_register_number("fp")==8);
    assert(lp_dcfg_register_number("s0")==8);
    assert(lp_dcfg_register_number("x8")==8);
    assert(lp_dcfg_register_number("a7")==17);
    assert(lp_dcfg_register_number("x32")==-1);
    unsigned left,right;bool eq;int64_t delta;
    assert(lp_poll_branch(0xfe171ee3,4,&left,&right,&eq,&delta));
    assert(left==14 && right==1 && !eq && delta==-4);
    assert(lp_poll_branch(0xfe028ee3,4,&left,&right,&eq,&delta));
    assert(left==5 && right==0 && eq && delta==-4);
    assert(lp_poll_branch(0xfff5,2,&left,&right,&eq,&delta));
    assert(left==15 && right==0 && !eq && delta==-4);
    assert(!lp_poll_branch(0x00000013,4,&left,&right,&eq,&delta));
    unsigned relation;
    assert(lp_probe_operands(0x0053c863,4,&left,&right,&relation,&delta));
    assert(left==7 && right==5 && relation==4 && delta==16);
    assert(lp_probe_taken(4,UINT64_MAX,0));
    assert(!lp_probe_taken(6,UINT64_MAX,0));
    assert(lp_probe_taken(5,7,7));
    assert(!lp_probe_taken(7,0,1));
    return 0;
}
