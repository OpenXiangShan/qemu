#include <glib.h>
#include <stdio.h>
#include <inttypes.h>
#include "checkpoint/looppoint-core.h"
static uint64_t interval=1000,tile_work_interval=100;
#include "../frontend/stable_selection.h"
static uint64_t closed_work, closed_bbv;
static unsigned closures;
static void region_cb(LPState *s,const LPMarker *start,const LPMarker *end,void *opaque)
{
    (void)start;(void)end;(void)opaque;
    closures++;
    closed_work=s->region_work[0]+s->region_work[1];
    closed_bbv=0;
    GHashTableIter it;gpointer v;
    g_hash_table_iter_init(&it,s->bbv);
    while(g_hash_table_iter_next(&it,NULL,&v))closed_bbv+=*(uint64_t*)v;
}
static void test_lookahead_splits_region_at_priority_choice(void)
{
    LPState *s=lp_new(2,1000,0x100,0x200,0x100,0x200,NULL,region_cb,NULL);
    s->instruction_weighted_bbv=true;s->suppress_region_close=true;
    canonical_mode=true;selection_failed=false;have_choice=false;
    selection_start_work=0;selection_order=0;closures=0;
    selection_window=g_array_new(false,false,sizeof(WindowInstruction));
    selections_file=tmpfile();g_assert_nonnull(selections_file);
    selection_bounds();
    for(unsigned i=0;i<1010;i++) {
        if(i==1002 || i==1008) {
            LPMarker m={.pc=0x100,.count=i+1};
            selection_consider(s,m,i,i==1008?0:1,1);
        }
        unsigned hart=i%2;s->static_bb[hart]=0x100;
        lp_observe(s,hart,0x100,0x13,true);
        if(i>=selection_low) {
            WindowInstruction ins={.bb=0x100,.hart=hart,.effective=true};
            g_array_append_val(selection_window,ins);
        }
    }
    selection_finalize(s,1010);
    g_assert_cmpuint(closures,==,1);
    g_assert_cmpuint(closed_work,==,1008);
    g_assert_cmpuint(closed_bbv,==,closed_work);
    g_assert_cmpuint(s->region_work[0]+s->region_work[1],==,2);
    g_assert_cmpuint(selection_start_work,==,1008);
    g_assert_false(selection_failed);
    g_array_free(selection_window,true);selection_window=NULL;
    fclose(selections_file);selections_file=NULL;lp_free(s);
}
static void test_cannot_fallback_outside_window(void)
{
    LPState *s=lp_new(2,1000,0x100,0x200,0x100,0x200,NULL,NULL,NULL);
    canonical_mode=true;selection_failed=false;have_choice=false;selection_start_work=0;
    selection_window=g_array_new(false,false,sizeof(WindowInstruction));
    selections_file=tmpfile();selection_bounds();
    LPMarker m={.pc=0x100,.count=1};
    selection_consider(s,m,1011,0,1);
    g_assert_false(have_choice);
    selection_finalize(s,1011);
    g_assert_true(selection_failed);
    g_array_free(selection_window,true);selection_window=NULL;
    fclose(selections_file);selections_file=NULL;lp_free(s);
}
int main(int argc,char**argv)
{
    g_test_init(&argc,&argv,NULL);
    (void)edge_priority;(void)stable_map_path;
    g_test_add_func("/selection/priority-and-exact-bbv",test_lookahead_splits_region_at_priority_choice);
    g_test_add_func("/selection/no-outside-fallback",test_cannot_fallback_outside_window);
    return g_test_run();
}
