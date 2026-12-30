#include <glib.h>
#include "checkpoint/looppoint-core.h"

static unsigned nregions;
static uint64_t end_pc, end_count, work0, work1, vector_sum;
static bool plain;
static void region(LPState *s, const LPMarker *begin, const LPMarker *end, void *arg)
{
    (void)begin; (void)arg;
    nregions++;
    end_pc=end->pc; end_count=end->count;
    work0=s->region_work[0]; work1=s->region_work[1];
    plain=!end->taken_branch && end->branch_pc==0;
    GHashTableIter it; gpointer key, value;
    vector_sum=0;
    g_hash_table_iter_init(&it,s->bbv);
    while(g_hash_table_iter_next(&it,&key,&value)) vector_sum+=*(uint64_t *)value;
}
static LPState *setup(void)
{
    nregions=0;
    LPState *s=lp_new(2,3,0x100,0x200,0x100,0x200,NULL,region,NULL);
    s->instruction_weighted_bbv=true;
    lp_add_loop_header(s,0x100);
    return s;
}
static void observe(LPState *s,unsigned hart,uint64_t pc,uint32_t op,bool user)
{
    s->static_bb[hart]=0x100;
    lp_observe(s,hart,pc,op,user);
}
static void test_closes_before_header_not_backedge(void)
{
    LPState *s=setup();
    observe(s,0,0x100,0x13,true);
    observe(s,1,0x100,0x13,true);
    observe(s,0,0x104,0x13,true);
    observe(s,0,0x108,0xfe000ce3,true);
    g_assert_cmpuint(nregions,==,0);
    observe(s,0,0x100,0x13,true);
    g_assert_cmpuint(nregions,==,1);
    g_assert_cmphex(end_pc,==,0x100);
    g_assert_cmpuint(end_count,==,3);
    g_assert_true(plain);
    g_assert_cmpuint(work0,==,3); g_assert_cmpuint(work1,==,1);
    g_assert_cmpuint(vector_sum,==,work0+work1);
    g_assert_cmpuint(s->region_work[0],==,1);
    lp_free(s);
}
static void test_first_forward_entry_counts_as_header_visit(void)
{
    LPState *s=setup();
    observe(s,0,0x110,0x13,true);
    observe(s,0,0x114,0x13,true);
    observe(s,1,0x118,0x13,true);
    observe(s,0,0x100,0x13,true);
    g_assert_cmpuint(nregions,==,1);
    g_assert_cmpuint(end_count,==,1);
    g_assert_true(plain);
    lp_free(s);
}
static void test_kernel_and_excluded_header_do_not_close(void)
{
    LPState *s=setup();
    observe(s,0,0x110,0x13,true);
    observe(s,0,0x114,0x13,true);
    observe(s,1,0x118,0x13,true);
    observe(s,0,0x100,0x13,false);
    g_assert_cmpuint(nregions,==,0);
    lp_exclude(s,0x100,0x104);
    observe(s,0,0x100,0x13,true);
    g_assert_cmpuint(nregions,==,0);
    lp_free(s);
}
int main(int argc,char **argv)
{
    g_test_init(&argc,&argv,NULL);
    g_test_add_func("/header/before-header",test_closes_before_header_not_backedge);
    g_test_add_func("/header/forward-entry",test_first_forward_entry_counts_as_header_visit);
    g_test_add_func("/header/exclusion",test_kernel_and_excluded_header_do_not_close);
    return g_test_run();
}
