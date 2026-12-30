#include <assert.h>
#include <glib.h>
#include <inttypes.h>
#include <stdio.h>
#include "checkpoint/looppoint-core.h"
static uint64_t interval=1000, tile_work_interval=100, region_tolerance_pct=3;
static uint64_t region_privilege_instructions[2][4];
static uint64_t region_guest_instruction_callbacks,region_user_outside_app;
static uint64_t region_user_filtered,region_user_kept;
#include "../frontend/stable_selection.h"
int main(void) {
    selection_start_work=20;
    selection_bounds();
    assert(selection_low==990 && selection_high==1050);
    WindowInstruction kernel={.hart=0,.privilege=2,.in_app=false,.repeats=10000000};
    selection_adjust_distribution(&kernel,1);
    assert(region_guest_instruction_callbacks==10000000);
    assert(region_privilege_instructions[1][2]==10000000);
    selection_adjust_distribution(&kernel,-1);
    assert(region_guest_instruction_callbacks==0);
    assert(region_privilege_instructions[1][2]==0);
    WindowInstruction sync={.hart=1,.privilege=1,.in_app=true,.user=true,.excluded=true};
    selection_adjust_distribution(&sync,1);
    assert(region_user_filtered==1 && region_guest_instruction_callbacks==1);
    selection_adjust_distribution(&sync,-1);
    assert(region_user_filtered==0 && region_guest_instruction_callbacks==0);
    return 0;
}
