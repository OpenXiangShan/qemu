/* SPDX-License-Identifier: GPL-2.0-or-later */
#include <glib.h>
#include "checkpoint/looppoint-core.h"
static unsigned regions, markers;
static uint64_t work0, work1;
static unsigned start_hart;
static uint64_t end_pc, end_count, end_branch_pc, end_branch_count;
static uint64_t end_target_pc;
static bool saw_local_bbv, saw_global_bbv, saw_bb_inst, end_marker_taken;
static bool second_region_global_bbv_is_local;
static uint64_t observed_loop_iterations, observed_loop_work;
static bool observed_loop_compute;
static unsigned observed_loop_events;
static unsigned observed_tiles;
static uint64_t observed_tile_index, observed_tile_work;
static uint64_t observed_tile_bbv_sum;
static unsigned completed_barriers;
static uint64_t completed_generation;
static uint64_t completed_barrier_pc;
static void region_cb(LPState *s, const LPMarker *a, const LPMarker *b,
                      void *opaque)
{
    (void)opaque;
    regions++;
    if (regions == 2) {
        uint64_t *count = g_hash_table_lookup(s->global_bbv, "0x108");
        second_region_global_bbv_is_local = count && *count == 1;
    }
    start_hart = a->hart;
    end_pc = b->pc;
    end_count = b->count;
    end_branch_pc = b->branch_pc;
    end_branch_count = b->branch_count;
    end_target_pc = b->target_pc;
    end_marker_taken = b->taken_branch;
    work0 = s->region_work[0];
    work1 = s->region_work[1];
    uint64_t bb_end_pc = b->taken_branch ? b->branch_pc : b->pc;
    char local_key[64];
    g_snprintf(local_key, sizeof(local_key), "hart0:0x%" PRIx64, bb_end_pc);
    saw_local_bbv = g_hash_table_contains(s->bbv, local_key);
    char global_key[32];
    g_snprintf(global_key, sizeof(global_key), "0x%" PRIx64, bb_end_pc);
    saw_global_bbv = g_hash_table_contains(s->global_bbv, global_key);
    saw_bb_inst = g_hash_table_contains(s->bb_inst, &bb_end_pc);
    g_assert_cmpuint(b->count, >, 0);
}
static void marker_cb(LPState *s, const LPMarker *m, void *opaque)
{
    (void)opaque;
    markers++;
    g_assert_cmpuint(m->count, ==, lp_count(s, m->pc) + 1);
}
static void loop_marker_cb(LPState *s, const LPMarker *m, void *opaque)
{
    (void)s;
    (void)opaque;
    observed_loop_events++;
    if (m->iteration_index) {
        observed_loop_iterations++;
        observed_loop_work = m->iteration_work;
        observed_loop_compute = m->iteration_has_compute;
    }
}

static void tile_cb(LPState *s, uint64_t index, const uint64_t work[LP_MAX_HARTS],
                    GHashTable *bbv, void *opaque)
{
    (void)s;
    (void)opaque;
    observed_tiles++;
    observed_tile_index = index;
    observed_tile_work = work[0] + work[1];
    observed_tile_bbv_sum = 0;
    GHashTableIter it;
    gpointer value;
    g_hash_table_iter_init(&it, bbv);
    while (g_hash_table_iter_next(&it, NULL, &value)) {
        observed_tile_bbv_sum += *(uint64_t *)value;
    }
}

static void test_fixed_work_tiles_cover_all_candidates_and_reconcile_bbv(void)
{
    observed_tiles = 0;
    observed_tile_index = observed_tile_work = observed_tile_bbv_sum = 0;
    LPState *s = lp_new(2, 100, 0x100, 0x200, 0x100, 0x200,
                        NULL, NULL, NULL);
    s->instruction_weighted_bbv = true;
    lp_set_tile_interval(s, 3);
    lp_set_tile_callback(s, tile_cb);
    lp_exclude_work_pc(s, 0x104);
    s->static_bb[0] = 0x100;
    s->static_bb[1] = 0x108;
    lp_observe(s, 0, 0x100, 0x13, true);
    lp_observe(s, 0, 0x104, 0x13, true); /* excluded from effective work */
    lp_observe(s, 1, 0x108, 0x13, true);
    lp_observe(s, 1, 0x10c, 0x13, false); /* supervisor instruction */
    g_assert_cmpuint(observed_tiles, ==, 0);
    lp_observe(s, 1, 0x110, 0x13, true);
    g_assert_cmpuint(observed_tiles, ==, 1);
    g_assert_cmpuint(observed_tile_index, ==, 0);
    g_assert_cmpuint(observed_tile_work, ==, 3);
    g_assert_cmpuint(observed_tile_bbv_sum, ==, observed_tile_work);
    g_assert_cmpuint(s->tile_index, ==, 1);
    g_assert_cmpuint(s->tile_work[0] + s->tile_work[1], ==, 0);
    lp_free(s);
}


static void barrier_cb(LPState *s, uint64_t pc, uint64_t generation,
                       unsigned hart, void *opaque)
{
    (void)s;
    (void)hart;
    (void)opaque;
    completed_barriers++;
    completed_generation = generation;
    completed_barrier_pc = pc;
}

static void test_barrier_only_completes_after_each_hart_arrives(void)
{
    completed_barriers = 0;
    completed_generation = completed_barrier_pc = 0;
    LPState *s = lp_new(2, 100, 0x100, 0x200, 0x100, 0x200,
                        NULL, NULL, NULL);
    lp_set_barrier_callback(s, barrier_cb);
    lp_add_barrier_marker(s, 0x150);
    lp_observe_barrier(s, 0, 0x150, true);
    g_assert_cmpuint(completed_barriers, ==, 0);
    lp_observe_barrier(s, 1, 0x150, true);
    g_assert_cmpuint(completed_barriers, ==, 1);
    g_assert_cmpuint(completed_generation, ==, 1);
    g_assert_cmphex(completed_barrier_pc, ==, 0x150);
    lp_observe_barrier(s, 1, 0x150, true);
    g_assert_cmpuint(completed_barriers, ==, 1);
    lp_observe_barrier(s, 0, 0x150, true);
    g_assert_cmpuint(completed_barriers, ==, 2);
    g_assert_cmpuint(completed_generation, ==, 2);
    lp_free(s);
}

static void test_all_harts(void)
{
    regions = markers = 0; work0 = work1 = 0; start_hart = 99;
    end_pc = 0; saw_local_bbv = saw_global_bbv = saw_bb_inst = false;
    end_marker_taken = false;
    LPState *s = lp_new(2, 4, 0x100, 0x200, 0x100, 0x200,
                        marker_cb, region_cb, NULL);
    lp_observe(s, 0, 0x100, 0x13, true);
    lp_observe(s, 1, 0x100, 0x13, true);
    lp_observe(s, 0, 0x104, 0x13, true);
    lp_observe(s, 1, 0x104, 0x13, true);
    lp_observe(s, 0, 0x108, 0xfe000ce3, true); /* add loop target 0x100 */
    g_assert_cmpuint(regions, ==, 0);
    lp_observe(s, 0, 0x100, 0x13, true); /* observed taken branch target */
    g_assert_cmpuint(regions, ==, 1);
    g_assert_cmpuint(start_hart, ==, 0);
    g_assert_cmphex(end_pc, ==, 0x100);
    g_assert_cmpuint(work0, ==, 3);
    g_assert_cmpuint(work1, ==, 2);
    g_assert_cmpuint(s->total_work[1], ==, 2);
    g_assert_cmpuint(s->region_work[0], ==, 1);
    g_assert_cmpuint(end_count, ==, 3);
    g_assert_cmphex(end_branch_pc, ==, 0x108);
    g_assert_cmpuint(end_branch_count, ==, 1);
    g_assert_true(end_marker_taken);
    g_assert_cmpuint(lp_count(s, 0x100), ==, 3);
    g_assert_true(saw_local_bbv);
    g_assert_true(saw_global_bbv);
    g_assert_true(saw_bb_inst);
    lp_free(s);
}
static void test_same_marker_pc_has_global_counts(void)
{
    LPState *s = lp_new(2, 100, 0x100, 0x200, 0x100, 0x200,
                        NULL, NULL, NULL);
    lp_observe(s, 0, 0x100, 0x13, true);
    lp_observe(s, 1, 0x100, 0x13, true);
    lp_observe(s, 0, 0x100, 0x13, true);
    g_assert_cmpuint(lp_count(s, 0x100), ==, 3);
    lp_free(s);
}
static void test_global_bbv_resets_at_region_boundary(void)
{
    regions = 0;
    second_region_global_bbv_is_local = false;
    LPState *s = lp_new(2, 2, 0x100, 0x200, 0x100, 0x200,
                        NULL, region_cb, NULL);
    lp_observe(s, 0, 0x100, 0x13, true);
    lp_observe(s, 0, 0x108, 0xfe000ce3, true);
    lp_observe(s, 0, 0x100, 0x13, true);
    lp_observe(s, 0, 0x100, 0x13, true);
    lp_observe(s, 0, 0x108, 0xfe000ce3, true);
    lp_observe(s, 0, 0x100, 0x13, true);
    g_assert_cmpuint(regions, ==, 2);
    g_assert_true(second_region_global_bbv_is_local);
    lp_free(s);
}
static void test_not_taken_backward_branch_does_not_close_region(void)
{
    regions = 0;
    LPState *s = lp_new(2, 3, 0x100, 0x200, 0x100, 0x200,
                        NULL, region_cb, NULL);
    lp_observe(s, 0, 0x100, 0x13, true);
    lp_observe(s, 0, 0x104, 0x13, true);
    lp_observe(s, 0, 0x108, 0xfe000ce3, true);
    lp_observe(s, 0, 0x10c, 0x13, true); /* fallthrough: not taken */
    g_assert_cmpuint(regions, ==, 0);
    lp_free(s);
}
static void test_gem5_backedge_mode_exports_branch_pc_count(void)
{
    regions = 0;
    end_pc = end_count = end_branch_pc = end_branch_count = end_target_pc = 0;
    end_marker_taken = false;
    LPState *s = lp_new(2, 2, 0x100, 0x200, 0x100, 0x200,
                        NULL, region_cb, NULL);
    lp_set_gem5_backedge_mode(s, true);
    lp_observe(s, 0, 0x100, 0x00150513, true);
    lp_observe(s, 0, 0x104, 0x00053503, true);
    lp_observe(s, 0, 0x108, 0xfe000ce3, true); /* back edge to 0x100 */
    g_assert_cmpuint(regions, ==, 0);
    lp_observe(s, 0, 0x100, 0x00150513, true); /* resolves taken edge */
    g_assert_cmpuint(regions, ==, 1);
    g_assert_cmphex(end_pc, ==, 0x108);
    g_assert_cmpuint(end_count, ==, 1);
    g_assert_cmphex(end_branch_pc, ==, 0x108);
    g_assert_cmpuint(end_branch_count, ==, 1);
    g_assert_cmphex(end_target_pc, ==, 0x100);
    g_assert_true(end_marker_taken);
    lp_free(s);
}
static void test_gem5_backedge_mode_ignores_forward_and_not_taken_branches(void)
{
    regions = 0;
    LPState *s = lp_new(2, 1, 0x100, 0x200, 0x100, 0x200,
                        NULL, region_cb, NULL);
    lp_set_gem5_backedge_mode(s, true);
    lp_observe(s, 0, 0x100, 0x00150513, true);
    lp_observe(s, 0, 0x104, 0x00050463, true); /* forward branch */
    lp_observe(s, 0, 0x110, 0x13, true);
    lp_observe(s, 0, 0x114, 0xfe000ce3, true); /* backward, not taken */
    lp_observe(s, 0, 0x118, 0x13, true);       /* fallthrough */
    g_assert_cmpuint(regions, ==, 0);
    lp_observe(s, 0, 0x11c, 0x13, true);
    lp_observe(s, 0, 0x120, 0xfe000ce3, true); /* back edge to 0x118 */
    lp_observe(s, 0, 0x118, 0x13, true);       /* resolves taken edge */
    g_assert_cmpuint(regions, ==, 1);
    g_assert_cmphex(end_pc, ==, 0x120);
    lp_free(s);
}
static void test_unselected_loop_does_not_close_region(void)
{
    regions = markers = 0;
    LPState *s = lp_new(2, 2, 0x100, 0x200, 0x100, 0x200,
                        marker_cb, region_cb, NULL);
    lp_add_loop_marker(s, 0x10c);
    lp_observe(s, 0, 0x100, 0x13, true);
    lp_observe(s, 0, 0x108, 0xfe000ce3, true);
    lp_observe(s, 0, 0x100, 0x13, true);
    g_assert_cmpuint(regions, ==, 0);
    g_assert_cmpuint(markers, ==, 0);
    lp_free(s);
}
static void test_loop_trace_captures_iteration_work_and_compute(void)
{
    observed_loop_iterations = observed_loop_work = 0;
    observed_loop_events = 0;
    observed_loop_compute = false;
    LPState *s = lp_new(2, 10000, 0x100, 0x200, 0x100, 0x200,
                        loop_marker_cb, NULL, NULL);
    lp_observe(s, 0, 0x100, 0x00150513, true); /* compute */
    lp_observe(s, 0, 0x104, 0x00053503, true); /* load */
    lp_observe(s, 0, 0x108, 0xfe000ce3, true); /* loop back */
    g_assert_true(s->branches[0].valid);
    lp_observe(s, 0, 0x100, 0x00150513, true);
    g_assert_true(s->loops[0].active);
    g_assert_cmpuint(observed_loop_events, >=, 1);
    lp_observe(s, 0, 0x104, 0x00053503, true);
    g_assert_true(s->loops[0].active);
    lp_observe(s, 0, 0x108, 0xfe000ce3, true);
    lp_observe(s, 0, 0x100, 0x00150513, true);
    g_assert_cmpuint(observed_loop_iterations, ==, 1);
    g_assert_cmpuint(observed_loop_work, ==, 3);
    g_assert_true(observed_loop_compute);
    lp_free(s);
}
static void test_dynamic_exclusion_preserves_raw_work_and_bbv(void)
{
    LPState *s = lp_new(2, 100, 0x100, 0x200, 0x100, 0x200,
                        NULL, NULL, NULL);
    lp_exclude_work_pc(s, 0x104);
    lp_observe(s, 0, 0x100, 0x00150513, true);
    lp_observe(s, 0, 0x104, 0x00053503, true);
    lp_observe(s, 0, 0x108, 0xfe000ce3, true);
    g_assert_cmpuint(s->total_work[0], ==, 2);
    g_assert_cmpuint(s->raw_total_work[0], ==, 3);
    g_assert_true(g_hash_table_contains(s->raw_bbv, "hart0:0x108"));
    g_assert_false(g_hash_table_contains(s->bbv, "hart0:0x108"));
    lp_free(s);
}
static void test_target_parser_preserves_hart_identity(void)
{
    LPTarget target;
    g_assert_true(lp_parse_target_line("7\t0x108\t12", &target));
    g_assert_cmpuint(target.region_id, ==, 7);
    g_assert_cmphex(target.pc, ==, 0x108);
    g_assert_cmpuint(target.count, ==, 12);
    g_assert_false(target.require_taken_branch);
    g_assert_true(lp_parse_target_line("7\t0x108\t12\ttaken", &target));
    g_assert_true(target.require_taken_branch);
    g_assert_true(lp_parse_target_line("7\t0x108\t12\tpc", &target));
    g_assert_false(target.require_taken_branch);
    g_assert_false(lp_parse_target_line("7\t0x108\t0", &target));
    g_assert_false(lp_parse_target_line("7\t0xGG\t12", &target));
    g_assert_false(lp_parse_target_line("7\t0x108\t12\textra", &target));
}
static void test_target_count_must_match_exactly(void)
{
    LPTarget target = {.region_id = 3, .pc = 0x11666, .count = 12};
    g_assert_cmpint(lp_target_match(&target, 0x11596, 12), ==,
                    LP_TARGET_WAIT);
    g_assert_cmpint(lp_target_match(&target, target.pc, 11), ==,
                    LP_TARGET_WAIT);
    g_assert_cmpint(lp_target_match(&target, target.pc, 12), ==,
                    LP_TARGET_HIT);
    g_assert_cmpint(lp_target_match(&target, target.pc, 13), ==,
                    LP_TARGET_MISSED);
}
static void test_filter(void)
{
    LPState *s = lp_new(2, 2, 0x100, 0x200, 0x100, 0x200,
                        NULL, NULL, NULL);
    lp_exclude(s, 0x120, 0x130);
    lp_observe(s, 1, 0x120, 0xfe000ce3, true);
    lp_observe(s, 0, 0x100, 0x13, false);
    g_assert_cmpuint(s->total_work[0] + s->total_work[1], ==, 0);
    lp_observe(s, 1, 0x100, 0x13, true);
    g_assert_cmpuint(s->total_work[1], ==, 1);
    lp_free(s);
}
static void test_final_partial_region(void)
{
    regions = markers = 0; work0 = work1 = 0;
    LPState *s = lp_new(2, 100, 0x100, 0x200, 0x100, 0x200,
                        marker_cb, region_cb, NULL);
    lp_observe(s, 0, 0x100, 0x13, true);
    lp_observe(s, 1, 0x104, 0x13, true);
    lp_finish(s);
    g_assert_cmpuint(regions, ==, 1);
    g_assert_cmpuint(work0, ==, 1);
    g_assert_cmpuint(work1, ==, 1);
    lp_free(s);
}
static void test_backward_call_is_not_loop_candidate(void)
{
    uint64_t target=0;
    /* jal ra,-8 (a backward call), versus jal zero,-8 (a loop/tail jump). */
    g_assert_false(lp_loop_target(0x108,0xff9ff0ef,&target));
    g_assert_true(lp_loop_target(0x108,0xff9ff06f,&target));
    g_assert_cmphex(target,==,0x100);
}

static void test_decoder(void)
{
    uint64_t target = 0;
    g_assert_true(lp_backward(0xfe000ce3)); /* beq x0,x0,-8 */
    g_assert_true(lp_loop_target(0x108, 0xfe000ce3, &target));
    g_assert_cmphex(target, ==, 0x100);
    g_assert_false(lp_backward(0x00000463));
    g_assert_true(lp_backward(0xbffd)); /* c.j backwards */
    g_assert_false(lp_backward(0x00008067)); /* ret */
    g_assert_true(lp_control(0x00008067));
    g_assert_false(lp_control(0x13));
}
static void test_fingerprint(void)
{
    LPState *a = lp_new(2, 9, 0x100, 0x200, 0x100, 0x200, NULL, NULL, NULL);
    LPState *b = lp_new(2, 9, 0x100, 0x200, 0x100, 0x200, NULL, NULL, NULL);
    lp_observe(a, 0, 0x100, 0x13, true);
    lp_observe(b, 1, 0x100, 0x13, true);
    g_assert_cmpuint(a->fingerprint, !=, b->fingerprint);
    lp_free(a); lp_free(b);
}
int main(int argc, char **argv)
{
    g_test_init(&argc, &argv, NULL);
    g_test_add_func("/looppoint/all-harts", test_all_harts);
    g_test_add_func("/looppoint/fixed-work-tiles", test_fixed_work_tiles_cover_all_candidates_and_reconcile_bbv);
    g_test_add_func("/looppoint/barrier-generation", test_barrier_only_completes_after_each_hart_arrives);
    g_test_add_func("/looppoint/global-marker-counts",
                    test_same_marker_pc_has_global_counts);
    g_test_add_func("/looppoint/global-bbv-region-reset",
                    test_global_bbv_resets_at_region_boundary);
    g_test_add_func("/looppoint/not-taken-branch",
                    test_not_taken_backward_branch_does_not_close_region);
    g_test_add_func("/looppoint/gem5-backedge-boundary",
                    test_gem5_backedge_mode_exports_branch_pc_count);
    g_test_add_func("/looppoint/gem5-backedge-filter",
                    test_gem5_backedge_mode_ignores_forward_and_not_taken_branches);
    g_test_add_func("/looppoint/unselected-loop",
                    test_unselected_loop_does_not_close_region);
    g_test_add_func("/looppoint/loop-iteration-trace",
                    test_loop_trace_captures_iteration_work_and_compute);
    g_test_add_func("/looppoint/dynamic-work-exclusion",
                    test_dynamic_exclusion_preserves_raw_work_and_bbv);
    g_test_add_func("/looppoint/target-parser",
                    test_target_parser_preserves_hart_identity);
    g_test_add_func("/looppoint/exact-target-count",
                    test_target_count_must_match_exactly);
    g_test_add_func("/looppoint/filter", test_filter);
    g_test_add_func("/looppoint/decoder", test_decoder);
    g_test_add_func("/looppoint/backward-call-filter", test_backward_call_is_not_loop_candidate);
    g_test_add_func("/looppoint/final-partial-region", test_final_partial_region);
    g_test_add_func("/looppoint/fingerprint", test_fingerprint);
    return g_test_run();
}
