/* SPDX-License-Identifier: GPL-2.0-or-later
 * Serialized, pre-instruction RV64 region accounting. No QEMU dependencies.
 * Intervals are [start marker, end marker). Counts name the next occurrence.
 */
#ifndef LOOPPOINT_CORE_H
#define LOOPPOINT_CORE_H
#include <glib.h>
#include <errno.h>
#include <stdint.h>
#include <stdbool.h>
#include <inttypes.h>
#include <string.h>
#define LP_MAX_HARTS 8

typedef struct {
    unsigned hart;
    uint64_t pc, count;
    uint64_t branch_pc, branch_count;
    uint64_t target_pc, target_count;
    uint64_t iteration_work, iteration_index;
    bool iteration_has_load, iteration_has_compute, iteration_has_side_effect;
    bool iteration_has_atomic, branch_pc_boundary;
    bool taken_branch;
} LPMarker;
typedef struct {
    LPMarker marker;
    uint64_t target;
    bool valid, marker_eligible;
} LPBranchTracker;
typedef struct {
    bool active;
    uint64_t header_pc, iterations, iteration_work;
    bool has_load, has_compute, has_side_effect, has_atomic;
    uint64_t branch_pc;
} LPLoopState;
typedef struct {
    uint64_t arrivals[LP_MAX_HARTS];
    uint64_t generation;
} LPBarrierState;
typedef struct {
    unsigned region_id;
    uint64_t pc, count;
    bool require_taken_branch;
} LPTarget;
typedef enum { LP_TARGET_WAIT, LP_TARGET_HIT, LP_TARGET_MISSED } LPTargetMatch;
typedef struct LPState LPState;
typedef void (*LPMarkerFn)(LPState *, const LPMarker *, void *);
typedef void (*LPRegionFn)(LPState *, const LPMarker *, const LPMarker *, void *);
typedef void (*LPTileFn)(LPState *, uint64_t, const uint64_t *, GHashTable *, void *);
typedef void (*LPBarrierFn)(LPState *, uint64_t, uint64_t, unsigned, void *);
struct LPState {
    unsigned harts;
    uint64_t interval, begin, end, marker_begin, marker_end;
    uint64_t tile_interval, tile_index, tile_work[LP_MAX_HARTS];
    uint64_t total_work[LP_MAX_HARTS], region_work[LP_MAX_HARTS];
    uint64_t raw_total_work[LP_MAX_HARTS], raw_region_work[LP_MAX_HARTS];
    uint64_t bb_start[LP_MAX_HARTS], bb_size[LP_MAX_HARTS];
    bool bb_excluded[LP_MAX_HARTS];
    bool instruction_weighted_bbv, skip_loop_bodies;
    uint64_t static_bb[LP_MAX_HARTS];
    uint64_t pending_bb[LP_MAX_HARTS], pending_raw[LP_MAX_HARTS], pending_work[LP_MAX_HARTS];
    bool external_excluded[LP_MAX_HARTS];
    uint64_t fingerprint, start_fingerprint, region_fingerprint;
    LPMarker last_marker;
    LPBranchTracker branches[LP_MAX_HARTS];
    LPLoopState loops[LP_MAX_HARTS];
    uint64_t start_work[LP_MAX_HARTS];
    GHashTable *counts, *bbv, *global_bbv, *raw_bbv, *raw_global_bbv;
    GHashTable *tile_bbv, *barrier_markers;
    GHashTable *bb_inst, *bbids, *loop_markers;
    GHashTable *loop_body_pcs, *excluded_work_pcs;
    uint64_t next_bbid, region_index;
    uint64_t pre_region_work[LP_MAX_HARTS];
    uint64_t post_region_work;
    GHashTable *loop_headers;
    GArray *excluded;
    LPMarker start;
    bool have_start, gem5_backedge_mode, suppress_region_close;
    LPMarkerFn on_marker;
    LPRegionFn on_region;
    LPTileFn on_tile;
    LPBarrierFn on_barrier;
    void *opaque;
};
typedef struct { uint64_t begin, end; } LPRange;

static inline LPTargetMatch lp_target_match(const LPTarget *target,
                                            uint64_t pc, uint64_t count)
{
    if (!target || pc != target->pc || count < target->count) {
        return LP_TARGET_WAIT;
    }
    return count == target->count ? LP_TARGET_HIT : LP_TARGET_MISSED;
}

static inline bool lp_parse_target_line(const char *line, LPTarget *target)
{
    g_auto(GStrv) raw = NULL;
    const char *fields[4];
    unsigned n = 0;
    char *end = NULL;
    unsigned long long value;

    if (!line || !target) {
        return false;
    }
    raw = g_strsplit_set(line, "\t ,", -1);
    for (unsigned i = 0; raw[i]; i++) {
        if (!raw[i][0]) {
            continue;
        }
        if (n == G_N_ELEMENTS(fields)) {
            return false;
        }
        fields[n++] = raw[i];
    }
    if (n != 3 && n != 4) {
        return false;
    }

    for (unsigned i = 0; i < 3; i++) {
        if (!fields[i][0] || fields[i][0] == '-') {
            return false;
        }
        errno = 0;
        value = g_ascii_strtoull(fields[i], &end, i == 1 ? 0 : 10);
        if (errno == ERANGE || !end || *end) {
            return false;
        }
        switch (i) {
        case 0:
            if (value > G_MAXUINT) return false;
            target->region_id = value;
            break;
        case 1:
            target->pc = value;
            break;
        case 2:
            if (!value) return false;
            target->count = value;
            break;
        }
    }
    target->require_taken_branch = false;
    if (n == 4) {
        if (!strcmp(fields[3], "taken")) {
            target->require_taken_branch = true;
        } else if (strcmp(fields[3], "pc")) {
            return false;
        }
    }
    return true;
}

static inline bool lp_control(uint32_t op)
{
    if ((op & 3) == 3) {
        unsigned opcode = op & 0x7f;
        return opcode == 0x63 || opcode == 0x6f || opcode == 0x67 || opcode == 0x73;
    }
    unsigned f = op >> 13, q = op & 3;
    return (q == 1 && (f == 5 || f == 6 || f == 7)) ||
           (q == 2 && f == 4 && ((op >> 7) & 31) && !(op & 0x7c));
}
static inline bool lp_load(uint32_t op)
{
    if ((op & 3) == 3) {
        unsigned opcode = op & 0x7f;
        return opcode == 0x03 || opcode == 0x07;
    }
    return false;
}
static inline bool lp_side_effect(uint32_t op)
{
    if ((op & 3) == 3) {
        unsigned opcode = op & 0x7f;
        return opcode == 0x23 ||
               opcode == 0x0f || opcode == 0x73;
    }
    return false;
}
static inline bool lp_atomic(uint32_t op)
{
    return (op & 3) == 3 && (op & 0x7f) == 0x2f;
}
static inline bool lp_nop(uint32_t op)
{
    if ((op & 3) == 3) {
        return (op & 0x7f) == 0x13 && (op >> 7 & 31) == 0 &&
               (op >> 15 & 31) == 0 && (op >> 20) == 0;
    }
    return op == 0x0001;
}
static inline bool lp_trivial_move(uint32_t op)
{
    if ((op & 3) == 2 && ((op >> 13) & 7) == 4 &&
        !(op & 0x1000) && ((op >> 2) & 31) != 0) {
        return true;
    }
    return (op & 3) == 3 && (op & 0x7f) == 0x13 &&
           ((op >> 20) & 0xfff) == 0 && ((op >> 7) & 31) != 0 &&
           ((op >> 15) & 31) != 0;
}
static inline bool lp_backward(uint32_t op)
{
    if ((op & 3) == 3) {
        return ((op & 0x7f) == 0x63 || (op & 0x7f) == 0x6f) && (op >> 31);
    }
    unsigned f = (op >> 13) & 7;
    return (op & 3) == 1 && (f == 5 || f == 6 || f == 7) && (op & 0x1000);
}
static inline uint64_t lp_count(LPState *s, uint64_t pc)
{
    uint64_t *v = g_hash_table_lookup(s->counts, &pc);
    return v ? *v : 0;
}
static inline void lp_set_gem5_backedge_mode(LPState *s, bool enabled)
{
    g_assert(s);
    s->gem5_backedge_mode = enabled;
}
static inline void lp_set_tile_interval(LPState *s, uint64_t interval)
{
    g_assert(s && interval > 0);
    s->tile_interval = interval;
}
static inline void lp_set_tile_callback(LPState *s, LPTileFn callback)
{
    g_assert(s);
    s->on_tile = callback;
}
static inline void lp_set_barrier_callback(LPState *s, LPBarrierFn callback)
{
    g_assert(s);
    s->on_barrier = callback;
}
static inline void lp_add_barrier_marker(LPState *s, uint64_t pc)
{
    g_assert(s && pc);
    if (g_hash_table_contains(s->barrier_markers, &pc)) return;
    uint64_t *key = g_new(uint64_t, 1);
    LPBarrierState *state = g_new0(LPBarrierState, 1);
    *key = pc;
    g_hash_table_insert(s->barrier_markers, key, state);
}
static inline void lp_observe_barrier(LPState *s, unsigned hart,
                                      uint64_t pc, bool user)
{
    if (!s || hart >= s->harts || !user) return;
    LPBarrierState *state = g_hash_table_lookup(s->barrier_markers, &pc);
    if (!state) return;
    state->arrivals[hart]++;
    uint64_t next_generation = state->generation + 1;
    bool all_arrived = true;
    for (unsigned h = 0; h < s->harts; h++) {
        all_arrived &= state->arrivals[h] >= next_generation;
    }
    if (all_arrived) {
        state->generation = next_generation;
        if (s->on_barrier) s->on_barrier(s, pc, next_generation, hart, s->opaque);
    }
}
static inline void lp_add(GHashTable *t, const char *key, uint64_t n)
{
    uint64_t *v = g_hash_table_lookup(t, key);
    if (v) { *v += n; } else {
        v = g_new(uint64_t, 1); *v = n;
        g_hash_table_insert(t, g_strdup(key), v);
    }
}
static inline void lp_flush(LPState *s, unsigned hart, uint64_t end_pc)
{
    if (s->bb_size[hart]) {
        char local_key[64], global_key[32];
        uint64_t *length = g_new(uint64_t, 1);
        g_snprintf(local_key, sizeof(local_key), "hart%u:0x%" PRIx64,
                   hart, end_pc);
        g_snprintf(global_key, sizeof(global_key), "0x%" PRIx64, end_pc);
        if (!s->instruction_weighted_bbv) {
            lp_add(s->raw_bbv, local_key, 1);
            lp_add(s->raw_global_bbv, global_key, 1);
        }
        if (!s->instruction_weighted_bbv && !s->bb_excluded[hart]) {
            lp_add(s->bbv, local_key, 1);
            lp_add(s->global_bbv, global_key, 1);
        }
        *length = s->bb_size[hart];
        if (!g_hash_table_contains(s->bb_inst, &end_pc)) {
            uint64_t *key = g_new(uint64_t, 1);
            *key = end_pc;
            g_hash_table_insert(s->bb_inst, key, length);
        } else {
            g_free(length);
        }
        s->bb_size[hart] = 0;
        s->bb_excluded[hart] = false;
    }
}
static inline void lp_exclude(LPState *s, uint64_t begin, uint64_t end)
{
    LPRange r = {begin, end};
    g_array_append_val(s->excluded, r);
}
static inline void lp_add_loop_marker(LPState *s, uint64_t branch_pc)
{
    uint64_t *key = g_new(uint64_t, 1);
    *key = branch_pc;
    g_hash_table_add(s->loop_markers, key);
}
static inline void lp_add_loop_header(LPState *s, uint64_t pc)
{
    uint64_t *key = g_new(uint64_t, 1);
    *key = pc;
    g_hash_table_add(s->loop_headers, key);
}
static inline GHashTable *lp_new_pc_set(void)
{
    return g_hash_table_new_full(g_int64_hash, g_int64_equal, g_free, NULL);
}
static inline void lp_add_pc_to_set(GHashTable *set, uint64_t pc)
{
    if (!g_hash_table_contains(set, &pc)) {
        uint64_t *key = g_new(uint64_t, 1);
        *key = pc;
        g_hash_table_add(set, key);
    }
}
static inline void lp_exclude_work_pc(LPState *s, uint64_t pc)
{
    lp_add_pc_to_set(s->excluded_work_pcs, pc);
}
static inline LPState *lp_new(unsigned harts, uint64_t interval,
                              uint64_t begin, uint64_t end,
                              uint64_t marker_begin, uint64_t marker_end,
                              LPMarkerFn mf, LPRegionFn rf, void *opaque)
{
    g_assert(harts > 0 && harts <= LP_MAX_HARTS && interval > 0);
    LPState *s = g_new0(LPState, 1);
    s->harts = harts; s->interval = interval;
    s->begin = begin; s->end = end;
    s->marker_begin = marker_begin; s->marker_end = marker_end;
    s->on_marker = mf; s->on_region = rf; s->opaque = opaque;
    s->loop_headers = g_hash_table_new_full(g_int64_hash, g_int64_equal, g_free, NULL);
    s->counts = g_hash_table_new_full(g_int64_hash, g_int64_equal, g_free, g_free);
    s->bbv = g_hash_table_new_full(g_str_hash, g_str_equal, g_free, g_free);
    s->global_bbv = g_hash_table_new_full(g_str_hash, g_str_equal, g_free, g_free);
    s->raw_bbv = g_hash_table_new_full(g_str_hash, g_str_equal, g_free, g_free);
    s->raw_global_bbv = g_hash_table_new_full(g_str_hash, g_str_equal,
                                               g_free, g_free);
    s->tile_bbv = g_hash_table_new_full(g_str_hash, g_str_equal, g_free, g_free);
    s->barrier_markers = g_hash_table_new_full(g_int64_hash, g_int64_equal, g_free, g_free);
    s->bb_inst = g_hash_table_new_full(g_int64_hash, g_int64_equal, g_free, g_free);
    s->loop_markers = g_hash_table_new_full(g_int64_hash, g_int64_equal,
                                             g_free, NULL);
    s->loop_body_pcs = g_hash_table_new_full(g_int64_hash, g_int64_equal,
                                              g_free, (GDestroyNotify)g_hash_table_destroy);
    s->excluded_work_pcs = lp_new_pc_set();
    s->excluded = g_array_new(false, false, sizeof(LPRange));
    s->fingerprint = UINT64_C(14695981039346656037);
    return s;
}
static inline void lp_weighted_flush(LPState *s, unsigned hart)
{
    if (!s->pending_raw[hart]) return;
    char local[64], global[32];
    g_snprintf(local, sizeof(local), "hart%u:0x%" PRIx64, hart, s->pending_bb[hart]);
    g_snprintf(global, sizeof(global), "0x%" PRIx64, s->pending_bb[hart]);
    lp_add(s->raw_bbv, local, s->pending_raw[hart]);
    lp_add(s->raw_global_bbv, global, s->pending_raw[hart]);
    if (s->pending_work[hart]) {
        lp_add(s->bbv, local, s->pending_work[hart]);
        lp_add(s->global_bbv, global, s->pending_work[hart]);
        if (s->tile_interval) lp_add(s->tile_bbv, local, s->pending_work[hart]);
    }
    s->pending_raw[hart] = s->pending_work[hart] = 0;
}
static inline void lp_close_tile(LPState *s)
{
    uint64_t n = 0;
    for (unsigned h = 0; h < s->harts; h++) {
        if (s->instruction_weighted_bbv) lp_weighted_flush(s, h);
        n += s->tile_work[h];
    }
    if (n && s->on_tile) {
        s->on_tile(s, s->tile_index, s->tile_work, s->tile_bbv, s->opaque);
    }
    memset(s->tile_work, 0, sizeof(s->tile_work));
    g_hash_table_remove_all(s->tile_bbv);
    s->tile_index++;
}
static inline void lp_close(LPState *s, LPMarker end)
{
    uint64_t n = 0;
    for (unsigned h = 0; h < s->harts; h++) {
        if (s->instruction_weighted_bbv) lp_weighted_flush(s, h);
        n += s->region_work[h];
    }
    if (n && s->on_region) { s->on_region(s, &s->start, &end, s->opaque); }
    memset(s->region_work, 0, sizeof(s->region_work));
    memset(s->raw_region_work, 0, sizeof(s->raw_region_work));
    g_hash_table_remove_all(s->bbv);
    g_hash_table_remove_all(s->global_bbv);
    g_hash_table_remove_all(s->raw_bbv);
    g_hash_table_remove_all(s->raw_global_bbv);
    s->start = end;
    s->start_fingerprint = s->fingerprint;
    s->region_fingerprint = UINT64_C(14695981039346656037);
    memcpy(s->start_work, s->total_work, sizeof(s->start_work));
}
static inline int64_t lp_sign_extend(uint64_t value, unsigned bits)
{
    uint64_t sign = UINT64_C(1) << (bits - 1);
    return (int64_t)((value ^ sign) - sign);
}
static inline bool lp_loop_target(uint64_t pc, uint32_t op, uint64_t *target)
{
    int64_t imm;
    if ((op & 3) == 3 && (op & 0x7f) == 0x63) {
        uint64_t v = (((uint64_t)op >> 31) << 12) |
                     (((uint64_t)op >> 7 & 1) << 11) |
                     (((uint64_t)op >> 25 & 0x3f) << 5) |
                     (((uint64_t)op >> 8 & 0xf) << 1);
        imm = lp_sign_extend(v, 13);
    } else if ((op & 3) == 3 && (op & 0x7f) == 0x6f) {
        unsigned rd = (op >> 7) & 31;
        if (rd == 1 || rd == 5) return false; /* calls do not establish loops */
        uint64_t v = (((uint64_t)op >> 31) << 20) |
                     (((uint64_t)op >> 12 & 0xff) << 12) |
                     (((uint64_t)op >> 20 & 1) << 11) |
                     (((uint64_t)op >> 21 & 0x3ff) << 1);
        imm = lp_sign_extend(v, 21);
    } else if ((op & 3) == 1 && ((op >> 13) & 7) == 5) {
        uint64_t v = (((uint64_t)op >> 12 & 1) << 11) |
                     (((uint64_t)op >> 11 & 1) << 4) |
                     (((uint64_t)op >> 9 & 3) << 8) |
                     (((uint64_t)op >> 8 & 1) << 10) |
                     (((uint64_t)op >> 7 & 1) << 6) |
                     (((uint64_t)op >> 6 & 1) << 7) |
                     (((uint64_t)op >> 3 & 7) << 1) |
                     (((uint64_t)op >> 2 & 1) << 5);
        imm = lp_sign_extend(v, 12);
    } else if ((op & 3) == 1 &&
               (((op >> 13) & 7) == 6 || ((op >> 13) & 7) == 7)) {
        uint64_t v = (((uint64_t)op >> 12 & 1) << 8) |
                     (((uint64_t)op >> 10 & 3) << 3) |
                     (((uint64_t)op >> 5 & 3) << 6) |
                     (((uint64_t)op >> 3 & 3) << 1) |
                     (((uint64_t)op >> 2 & 1) << 5);
        imm = lp_sign_extend(v, 9);
    } else {
        return false;
    }
    if (imm >= 0 || (uint64_t)(-imm) > pc) return false;
    *target = (uint64_t)((int64_t)pc + imm);
    return true;
}
static inline bool lp_branch_resolve(LPState *s, LPBranchTracker *tracker,
                                     uint64_t next_pc, LPMarker *marker)
{
    bool taken;
    if (!tracker->valid) {
        return false;
    }
    taken = next_pc == tracker->target;
    if (taken && marker) {
        *marker = tracker->marker;
        marker->branch_pc = tracker->marker.pc;
        marker->branch_count = tracker->marker.count;
        marker->target_pc = tracker->target;
        marker->target_count = lp_count(s, tracker->target) + 1;
        marker->branch_pc_boundary = s->gem5_backedge_mode;
        marker->pc = s->gem5_backedge_mode ? tracker->marker.pc : tracker->target;
        marker->count = s->gem5_backedge_mode ? tracker->marker.count :
                                                marker->target_count;
        marker->iteration_work = 0;
        marker->taken_branch = true;
    }
    tracker->valid = false;
    return taken;
}
static inline bool lp_branch_arm(LPBranchTracker *tracker, unsigned hart,
                                 uint64_t pc, uint64_t count, uint32_t op,
                                 bool marker_eligible)
{
    uint64_t target;
    tracker->valid = lp_loop_target(pc, op, &target);
    tracker->marker_eligible = marker_eligible;
    if (!tracker->valid) {
        return false;
    }
    tracker->marker = (LPMarker){
        .hart = hart, .pc = pc, .count = count,
        .branch_pc = 0, .branch_count = 0, .taken_branch = false,
    };
    tracker->target = target;
    return true;
}
static inline void lp_resolve_branch(LPState *s, unsigned hart,
                                     uint64_t next_pc)
{
    LPMarker marker;
    uint64_t global_work = 0;
    LPBranchTracker *tracker = &s->branches[hart];
    if (!tracker->valid) {
        return;
    }
    bool selected = tracker->marker_eligible &&
        (!g_hash_table_size(s->loop_markers) || g_hash_table_contains(s->loop_markers, &tracker->marker.pc));
    if (!lp_branch_resolve(s, tracker, next_pc, &marker)) {
        if (selected && s->loops[hart].branch_pc == tracker->marker.pc) s->loops[hart].active = false;
        return;
    }
    if (!tracker->marker_eligible ||
        (g_hash_table_size(s->loop_markers) &&
         !g_hash_table_contains(s->loop_markers, &tracker->marker.pc))) {
        return;
    }
    if (!s->have_start && g_hash_table_size(s->loop_markers)) {
        s->start = marker;
        s->start_fingerprint = s->fingerprint;
        s->region_fingerprint = UINT64_C(14695981039346656037);
        memcpy(s->start_work, s->total_work, sizeof(s->start_work));
        memset(s->region_work, 0, sizeof(s->region_work));
        memset(s->raw_region_work, 0, sizeof(s->raw_region_work));
        memset(s->bb_size, 0, sizeof(s->bb_size));
        g_hash_table_remove_all(s->bbv);
        g_hash_table_remove_all(s->global_bbv);
        g_hash_table_remove_all(s->raw_bbv);
        g_hash_table_remove_all(s->raw_global_bbv);
        g_hash_table_remove_all(s->raw_bbv);
        g_hash_table_remove_all(s->raw_global_bbv);
        s->have_start = true;
    }
    LPLoopState *loop = &s->loops[hart];
    if (loop->active) {
        marker.iteration_work = loop->iteration_work;
        marker.iteration_index = loop->iterations;
        marker.iteration_has_load = loop->has_load;
        marker.iteration_has_compute = loop->has_compute;
        marker.iteration_has_side_effect = loop->has_side_effect;
        marker.iteration_has_atomic = loop->has_atomic;
    }
    loop->active = true;
    loop->header_pc = marker.target_pc;
    loop->iterations++;
    loop->iteration_work = 0;
    loop->has_load = false;
    loop->has_compute = false;
    loop->has_side_effect = false;
    loop->has_atomic = false;
    loop->branch_pc = marker.branch_pc;
    if (loop->branch_pc && !s->skip_loop_bodies) {
        GHashTable *body = g_hash_table_lookup(s->loop_body_pcs,
                                               &loop->branch_pc);
        if (!body) {
            uint64_t *key = g_new(uint64_t, 1);
            *key = loop->branch_pc;
            body = lp_new_pc_set();
            g_hash_table_insert(s->loop_body_pcs, key, body);
        }
        lp_add_pc_to_set(body, marker.target_pc);
        lp_add_pc_to_set(body, loop->branch_pc);
    }
    for (unsigned i = 0; i < s->harts; i++) {
        global_work += s->region_work[i];
    }
    if (!s->suppress_region_close && s->have_start && global_work >= s->interval) {
        lp_close(s, marker);
    }
    if (s->on_marker) {
        s->on_marker(s, &marker, s->opaque);
    }
}
static inline void lp_observe(LPState *s, unsigned hart, uint64_t pc,
                              uint32_t op, bool user)
{
    g_assert(hart < s->harts);
    if (!g_hash_table_size(s->loop_headers)) lp_resolve_branch(s, hart, pc);
    bool in_app = pc >= s->begin && pc < s->end;
    bool included = user && in_app && !s->external_excluded[hart];
    for (unsigned i = 0; included && i < s->excluded->len; i++) {
        LPRange *r = &g_array_index(s->excluded, LPRange, i);
        included = !(pc >= r->begin && pc < r->end);
    }
    if (!in_app) {
        s->bb_size[hart] = 0;
        s->bb_excluded[hart] = false;
        return;
    }
    if (included && !g_hash_table_contains(s->excluded_work_pcs, &pc) &&
        g_hash_table_contains(s->loop_headers, &pc)) {
        uint64_t work = 0;
        for (unsigned h = 0; h < s->harts; h++) work += s->region_work[h];
        LPMarker header = {.hart=hart, .pc=pc, .count=lp_count(s,pc)+1,
                           .target_pc=pc, .target_count=lp_count(s,pc)+1};
        if (!s->suppress_region_close && s->have_start && work >= s->interval) {
            lp_close(s, header);
            if (s->on_marker) s->on_marker(s, &header, s->opaque);
        }
    }
    s->raw_region_work[hart]++;
    s->raw_total_work[hart]++;
    if (!s->have_start && g_hash_table_size(s->loop_markers)) {
        s->pre_region_work[hart]++;
    }
    if (s->instruction_weighted_bbv) {
        if (s->pending_raw[hart] && s->pending_bb[hart] != s->static_bb[hart]) lp_weighted_flush(s, hart);
        s->pending_bb[hart] = s->static_bb[hart];
        s->pending_raw[hart]++;
        if (included && !g_hash_table_contains(s->excluded_work_pcs, &pc)) s->pending_work[hart]++;
    }
    if (!user) {
        s->bb_size[hart] = 0;
        s->bb_excluded[hart] = false;
        return;
    }
    bool excluded_pc = g_hash_table_contains(s->excluded_work_pcs, &pc);
    included &= !excluded_pc;
    s->bb_excluded[hart] |= !included;
    LPMarker m = {
        .hart = hart, .pc = pc, .count = lp_count(s, pc) + 1,
        .branch_pc = 0, .branch_count = 0,
        .taken_branch = false,
    };
    s->last_marker = m;
    bool marker_range = pc >= s->marker_begin && pc < s->marker_end;
    if (!s->have_start && g_hash_table_size(s->loop_markers) == 0 && included) {
        s->start = m; s->start_fingerprint = s->fingerprint;
        s->region_fingerprint = UINT64_C(14695981039346656037);
        memcpy(s->start_work, s->total_work, sizeof(s->start_work));
        s->have_start = true;
    }
    if (!s->bb_size[hart]) { s->bb_start[hart] = pc; }
    s->bb_size[hart]++;
    if (included && s->loops[hart].active) {
        s->loops[hart].iteration_work++;
        s->loops[hart].has_load |= lp_load(op);
        s->loops[hart].has_side_effect |= lp_side_effect(op);
        s->loops[hart].has_atomic |= lp_atomic(op);
        s->loops[hart].has_compute |=
            !lp_control(op) && !lp_load(op) && !lp_side_effect(op) &&
            !lp_atomic(op) && !lp_nop(op) && !lp_trivial_move(op);
        if (s->loops[hart].branch_pc && !s->skip_loop_bodies) {
            GHashTable *body = g_hash_table_lookup(
                s->loop_body_pcs, &s->loops[hart].branch_pc);
            if (body) {
                lp_add_pc_to_set(body, pc);
            }
        }
    }
    if (included) {
        s->region_work[hart]++; s->total_work[hart]++;
        if (s->tile_interval) s->tile_work[hart]++;
        s->fingerprint ^= pc; s->fingerprint *= UINT64_C(1099511628211);
        s->fingerprint ^= op; s->fingerprint *= UINT64_C(1099511628211);
        s->fingerprint ^= hart; s->fingerprint *= UINT64_C(1099511628211);
        s->region_fingerprint ^= pc; s->region_fingerprint *= UINT64_C(1099511628211);
        s->region_fingerprint ^= op; s->region_fingerprint *= UINT64_C(1099511628211);
        s->region_fingerprint ^= hart; s->region_fingerprint *= UINT64_C(1099511628211);
    }
    if (lp_control(op)) {
        lp_flush(s, hart, pc);
    }
    uint64_t *val = g_hash_table_lookup(s->counts, &pc);
    if (val) { *val = m.count; }
    else {
        uint64_t *key = g_new(uint64_t, 1);
        val = g_new(uint64_t, 1); *key = pc; *val = m.count;
        g_hash_table_insert(s->counts, key, val);
    }

    uint64_t global_work = 0;
    for (unsigned h = 0; h < s->harts; h++) {
        global_work += s->region_work[h];
    }
    if (s->tile_interval) {
        uint64_t tile_total = 0;
        for (unsigned h = 0; h < s->harts; h++) tile_total += s->tile_work[h];
        if (tile_total >= s->tile_interval) lp_close_tile(s);
    }
    lp_branch_arm(&s->branches[hart], hart, pc, m.count, op,
                  marker_range && included);
}
static inline void lp_finish(LPState *s)
{
    uint64_t n = 0;
    if (s->tile_interval) lp_close_tile(s);
    for (unsigned h = 0; h < s->harts; h++) {
        n += s->region_work[h];
    }
    if (n && s->have_start) lp_close(s, s->last_marker);
    else if (s->have_start) {
        for (unsigned h = 0; h < s->harts; h++) {
            s->post_region_work += s->raw_region_work[h];
        }
    }
}
static inline void lp_free(LPState *s)
{
    g_hash_table_destroy(s->loop_headers);
    g_hash_table_destroy(s->counts);
    g_hash_table_destroy(s->bbv);
    g_hash_table_destroy(s->global_bbv);
    g_hash_table_destroy(s->raw_bbv);
    g_hash_table_destroy(s->raw_global_bbv);
    g_hash_table_destroy(s->tile_bbv);
    g_hash_table_destroy(s->barrier_markers);
    g_hash_table_destroy(s->bb_inst);
    g_hash_table_destroy(s->loop_markers);
    g_hash_table_destroy(s->loop_body_pcs);
    g_hash_table_destroy(s->excluded_work_pcs);
    g_array_free(s->excluded, true); g_free(s);
}
#endif
