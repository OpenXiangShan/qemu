/* SPDX-License-Identifier: GPL-2.0-or-later */
/* LoopPoint-compatible QEMU plugin collector for serialized TCG execution. */
#include <glib.h>
#include <qemu-plugin.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <zlib.h>
#include "checkpoint/looppoint-core.h"
#include "tcg_tb.h"

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;
typedef struct { uint64_t pc, bb; uint32_t op; unsigned size; bool excluded; bool in_app; } LPInsn;
typedef struct { uint64_t begin, end; } StaticBlock;
typedef enum { LP_PRIV_UNKNOWN, LP_PRIV_USER, LP_PRIV_SUPERVISOR, LP_PRIV_MACHINE } LPPrivilege;
typedef struct {
    uint64_t pc, observed, roi_observed;
    uint64_t privilege[4], roi_privilege[4];
    uint64_t roi_pc_filtered, roi_pc_kept, roi_sync_context;
} LPPcAudit;
typedef struct { char *type; char *trigger; unsigned selection_priority; } LPAuditMark;
static qemu_plugin_id_t plugin_id;
static LPState *state;
static GMutex lock;
static GPtrArray *instructions;
static FILE *regions_file;
static FILE *loops_file;
static FILE *loop_bodies_file;
static FILE *tiles_file;
static FILE *barriers_file;
static FILE *pc_audit_file;
static FILE *audit_marks_file;
static char *target_dir, *workload, *loop_marker_path, *excluded_work_pcs_path;
static char *barrier_markers_path;
static char *audit_markers_path;
static char *eligible_loop_headers_path;
static GHashTable *eligible_loop_headers;
static bool canonical_loop_mark_allowed(uint64_t pc);
#include "mark_admission.h"
static uint64_t interval, app_begin, app_end, marker_begin, marker_end;
static uint64_t region_tolerance_pct = 3;
static uint64_t roi_begin, roi_end, tile_work_interval;
static bool roi_active, roi_done;
static gint roi_active_flag;
static uint64_t outside_roi_app, sync_filtered, user_callbacks, kernel_tb_entries, kernel_tb_entries_roi, unmapped_instructions;
static GArray *static_blocks, *sync_ranges;
static char *static_blocks_path, *sync_ranges_path;
static bool tcg_tb_bbv;
static GHashTable *tb_features;
static unsigned expected_harts;
static uint64_t profiled_work[LP_MAX_HARTS], profiled_raw_work[LP_MAX_HARTS];
static uint64_t region_privilege_instructions[2][4];
static uint64_t region_user_filtered, region_user_kept;
static uint64_t region_user_outside_app, region_guest_instruction_callbacks;
static bool gem5_backedge_mode, loop_header_mode;
static char *loop_header_path;
static struct qemu_plugin_register *priv_registers[LP_MAX_HARTS];
static GByteArray *priv_values[LP_MAX_HARTS];
static gint compare_string_ptr(gconstpointer a, gconstpointer b);
static void audit_mark_free(gpointer value)
{
    LPAuditMark *site = value;
    if (!site) return;
    g_free(site->type);
    g_free(site->trigger);
    g_free(site);
}
#define EDGE_CENSUS_BINS 64

typedef struct { uint64_t branch_pc, target_pc, tile_index; } EdgeCensusKey;
typedef struct {
    uint64_t count[EDGE_CENSUS_BINS];
    uint64_t first_offset[EDGE_CENSUS_BINS], first_pc_count[EDGE_CENSUS_BINS];
    uint64_t last_offset[EDGE_CENSUS_BINS], last_pc_count[EDGE_CENSUS_BINS];
    uint64_t center_offset[EDGE_CENSUS_BINS], center_pc_count[EDGE_CENSUS_BINS];
    uint64_t first_target_count[EDGE_CENSUS_BINS];
    uint64_t last_target_count[EDGE_CENSUS_BINS];
    uint64_t center_target_count[EDGE_CENSUS_BINS];
} EdgeCensus;
static GHashTable *edge_census;
static GHashTable *pc_audit;
static GHashTable *audit_mark_sites;
static bool have_barrier_anchor;
static uint64_t last_barrier_anchor_pc, last_barrier_anchor_generation;
static void flush_edge_census(uint64_t last_tile);
#include "stable_selection.h"

static bool parse_u64(const char *s, uint64_t *out)
{
    char *end = NULL;
    unsigned long long v;
    if (!s || !*s || *s == '-') return false;
    v = strtoull(s, &end, 0);
    if (!end || *end) return false;
    *out = (uint64_t)v;
    return true;
}
static uint64_t cumulative_effective_work(const LPState *s)
{
    uint64_t total = 0;
    for (unsigned h = 0; h < s->harts; h++) total += s->total_work[h];
    return total;
}

static void record_edge_census(LPState *s, const LPMarker *m)
{
    if (!edge_census || !tile_work_interval || !m->taken_branch) return;
    uint64_t work = cumulative_effective_work(s);
    uint64_t tile = work ? (work - 1) / tile_work_interval : 0;
    uint64_t offset = work ? work - tile * tile_work_interval : 0;
    uint64_t bin = offset ? ((offset - 1) * EDGE_CENSUS_BINS) / tile_work_interval : 0;
    if (bin >= EDGE_CENSUS_BINS) bin = EDGE_CENSUS_BINS - 1;
    EdgeCensusKey lookup = {.branch_pc=m->branch_pc,.target_pc=m->target_pc,
                            .tile_index=tile};
    EdgeCensus *census = g_hash_table_lookup(edge_census, &lookup);
    if (!census) {
        EdgeCensusKey *key = g_new(EdgeCensusKey, 1);
        *key = lookup;
        census = g_new0(EdgeCensus, 1);
        g_hash_table_insert(edge_census, key, census);
    }
    if (!census->count[bin]) {
        census->first_offset[bin] = offset;
        census->first_pc_count[bin] = m->branch_count;
        census->first_target_count[bin] = m->target_count;
        census->center_offset[bin] = offset;
        census->center_pc_count[bin] = m->branch_count;
        census->center_target_count[bin] = m->target_count;
    } else {
        uint64_t bin_start = (bin * tile_work_interval) / EDGE_CENSUS_BINS;
        uint64_t bin_end = ((bin + 1) * tile_work_interval) / EDGE_CENSUS_BINS;
        uint64_t center = (bin_start + bin_end) / 2;
        if (llabs((long long)offset - (long long)center) <
            llabs((long long)census->center_offset[bin] - (long long)center)) {
            census->center_offset[bin] = offset;
            census->center_pc_count[bin] = m->branch_count;
            census->center_target_count[bin] = m->target_count;
        }
    }
    census->count[bin]++;
    census->last_offset[bin] = offset;
    census->last_pc_count[bin] = m->branch_count;
    census->last_target_count[bin] = m->target_count;
}

static void on_marker(LPState *s, const LPMarker *m, void *opaque)
{
    (void)opaque;
    if (gem5_backedge_mode) {
        record_edge_census(s, m);
        if (canonical_mode) {
            if (!canonical_loop_mark_allowed(m->target_pc)) return;
            LPMarker marker = *m;
            marker.pc = m->target_pc;
            marker.count = lp_count(s, m->target_pc) + 1;
            marker.branch_pc_boundary = false;
            marker.taken_branch = false;
            uint64_t work = cumulative_effective_work(s);
            selection_consider(s, marker, work, edge_priority(m->branch_pc,m->target_pc,work), 0);
        }
        return;
    }
    if (!loops_file || (!m->taken_branch && !loop_header_mode)) return;
    fprintf(loops_file,
            "{\"hart\":%u,\"boundary_pc\":\"0x%" PRIx64
            "\",\"boundary_count\":%" PRIu64
            ",\"boundary_mode\":\"%s\",\"header_pc\":\"0x%" PRIx64
            "\",\"header_count\":%" PRIu64
            ",\"branch_pc\":\"0x%" PRIx64
            "\",\"branch_count\":%" PRIu64
            ",\"target_pc\":\"0x%" PRIx64 "\","
            "\"iteration\":%" PRIu64
            ",\"iteration_work\":%" PRIu64
            ",\"global_work\":%" PRIu64
            ",\"tile_index\":%" PRIu64
            ",\"has_load\":%s,\"has_compute\":%s"
            ",\"has_side_effect\":%s,\"has_atomic\":%s}\n",
            m->hart, m->pc, m->count,
            loop_header_mode ? "loop-header" : "selected",
            m->target_pc ? m->target_pc : m->pc,
            m->target_count ? m->target_count : m->count,
            m->branch_pc, m->branch_count, m->target_pc,
            m->iteration_index, m->iteration_work,
            cumulative_effective_work(s), s->tile_index,
            m->iteration_has_load ? "true" : "false",
            m->iteration_has_compute ? "true" : "false",
            m->iteration_has_side_effect ? "true" : "false",
            m->iteration_has_atomic ? "true" : "false");
    fflush(loops_file);
}
static void on_tile(LPState *s, uint64_t tile_index,
                    const uint64_t *work, GHashTable *bbv, void *opaque)
{
    (void)s;
    (void)opaque;
    if (!tiles_file) return;
    if (tile_index > 0) flush_edge_census(tile_index - 1);
    GPtrArray *features = g_ptr_array_new();
    GHashTableIter iter;
    gpointer key, value;
    uint64_t total = 0;
    for (unsigned h = 0; h < expected_harts; h++) total += work[h];
    g_hash_table_iter_init(&iter, bbv);
    while (g_hash_table_iter_next(&iter, &key, &value)) g_ptr_array_add(features, key);
    g_ptr_array_sort(features, compare_string_ptr);
    fprintf(tiles_file,
            "{\"index\":%" PRIu64 ",\"work\":[%" PRIu64 ",%" PRIu64
            "],\"total_work\":%" PRIu64 ",\"bbv\":{",
            tile_index, work[0], work[1], total);
    for (guint i = 0; i < features->len; i++) {
        const char *feature = g_ptr_array_index(features, i);
        uint64_t *count = g_hash_table_lookup(bbv, feature);
        fprintf(tiles_file, "%s\"%s\":%" PRIu64,
                i ? "," : "", feature, *count);
    }
    fprintf(tiles_file, "}}\n");
    fflush(tiles_file);
    g_ptr_array_free(features, TRUE);
}
static void on_barrier(LPState *s, uint64_t pc, uint64_t generation,
                       unsigned hart, void *opaque)
{
    (void)opaque;
    if (!barriers_file) return;
    have_barrier_anchor = true;
    last_barrier_anchor_pc = pc;
    last_barrier_anchor_generation = generation;
    if (canonical_mode) {
        LPMarker marker = {.hart=hart,.pc=pc,.count=lp_count(s,pc)+1};
        selection_consider(s,marker,cumulative_effective_work(s),0,generation);
    }
    fprintf(barriers_file,
            "{\"barrier_pc\":\"0x%" PRIx64
            "\",\"generation\":%" PRIu64
            ",\"completing_hart\":%u,\"global_work\":%" PRIu64 "}\n",
            pc, generation, hart, cumulative_effective_work(s));
    fflush(barriers_file);
}

#include "sync_context.h"

static void audit_static_mark(unsigned vcpu, uint64_t pc)
{
    if (!audit_marks_file || !audit_mark_sites) return;
    GPtrArray *sites = g_hash_table_lookup(audit_mark_sites, &pc);
    if (!sites) return;
    for (guint i = 0; i < sites->len; i++) {
        LPAuditMark *site = g_ptr_array_index(sites, i);
        fprintf(audit_marks_file,
                "{\"type\":\"mark\",\"site_type\":\"%s\",\"pc\":\"0x%" PRIx64
                "\",\"count\":\"%" PRIu64 "\",\"trigger\":\"%s\",\"hart\":%u"
                ",\"work\":%" PRIu64 ",\"context\":",
                site->type, pc, lp_count(state, pc) + 1, site->trigger, vcpu,
                cumulative_effective_work(state));
        if (have_barrier_anchor) {
            fprintf(audit_marks_file, "\"barrier:0x%" PRIx64 ":generation:%" PRIu64 "\"",
                    last_barrier_anchor_pc, last_barrier_anchor_generation);
        } else {
            fprintf(audit_marks_file, "null");
        }
        fprintf(audit_marks_file, "}\n");
        if (canonical_mode && site->selection_priority < 5) {
            LPMarker marker = {.hart=vcpu,.pc=pc,.count=lp_count(state,pc)+1};
            selection_consider(state, marker, cumulative_effective_work(state),
                               site->selection_priority, 0);
        }
    }
    fflush(audit_marks_file);
}
static gint compare_string_ptr(gconstpointer a, gconstpointer b)
{
    return g_strcmp0(*(char * const *)a, *(char * const *)b);
}
static guint edge_census_hash(gconstpointer data)
{
    const EdgeCensusKey *key = data;
    guint hash = g_int64_hash(&key->branch_pc);
    hash = hash * 33U + g_int64_hash(&key->target_pc);
    return hash * 33U + g_int64_hash(&key->tile_index);
}
static gboolean edge_census_equal(gconstpointer a, gconstpointer b)
{
    const EdgeCensusKey *left = a, *right = b;
    return left->branch_pc == right->branch_pc &&
           left->target_pc == right->target_pc &&
           left->tile_index == right->tile_index;
}
static gint compare_edge_census_ptr(gconstpointer a, gconstpointer b)
{
    const EdgeCensusKey *left = *(EdgeCensusKey * const *)a;
    const EdgeCensusKey *right = *(EdgeCensusKey * const *)b;
    if (left->branch_pc != right->branch_pc) return left->branch_pc < right->branch_pc ? -1 : 1;
    if (left->target_pc != right->target_pc) return left->target_pc < right->target_pc ? -1 : 1;
    if (left->tile_index != right->tile_index) return left->tile_index < right->tile_index ? -1 : 1;
    return 0;
}
static void flush_edge_census(uint64_t last_tile)
{
    if (!edge_census || !loops_file) return;
    GPtrArray *keys = g_ptr_array_new();
    GHashTableIter iter;
    gpointer key, value;
    g_hash_table_iter_init(&iter, edge_census);
    while (g_hash_table_iter_next(&iter, &key, &value)) {
        EdgeCensusKey *edge = key;
        if (edge->tile_index <= last_tile) g_ptr_array_add(keys, edge);
    }
    g_ptr_array_sort(keys, compare_edge_census_ptr);
    for (guint i = 0; i < keys->len; i++) {
        EdgeCensusKey *edge = g_ptr_array_index(keys, i);
        EdgeCensus *census = g_hash_table_lookup(edge_census, edge);
        uint64_t total = 0;
        for (unsigned b = 0; b < EDGE_CENSUS_BINS; b++) total += census->count[b];
        fprintf(loops_file,
                "{\"record_type\":\"edge_tile\",\"branch_pc\":\"0x%" PRIx64
                "\",\"target_pc\":\"0x%" PRIx64
                "\",\"tile_index\":%" PRIu64 ",\"event_count\":%" PRIu64 ",\"bins\":[",
                edge->branch_pc, edge->target_pc, edge->tile_index, total);
        bool first = true;
        for (unsigned b = 0; b < EDGE_CENSUS_BINS; b++) {
            if (!census->count[b]) continue;
            fprintf(loops_file, "%s[%u,%" PRIu64 ",%" PRIu64 ",%" PRIu64
                    ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 "]",
                    first ? "" : ",", b, census->count[b],
                    census->first_offset[b], census->first_pc_count[b],
                    census->last_offset[b], census->last_pc_count[b],
                    census->center_offset[b], census->center_pc_count[b]);
            first = false;
        }
        fprintf(loops_file, "],\"header_counts\":[");
        first = true;
        for (unsigned b = 0; b < EDGE_CENSUS_BINS; b++) {
            if (!census->count[b]) continue;
            fprintf(loops_file, "%s[%u,%" PRIu64 ",%" PRIu64 ",%" PRIu64 "]",
                    first ? "" : ",", b, census->first_target_count[b],
                    census->center_target_count[b], census->last_target_count[b]);
            first = false;
        }
        fprintf(loops_file, "]}\n");
        g_hash_table_remove(edge_census, edge);
    }
    fflush(loops_file);
    g_ptr_array_free(keys, TRUE);
}

static void on_region(LPState *s, const LPMarker *begin,
                      const LPMarker *end, void *opaque)
{
    (void)opaque;
    GHashTableIter iter;
    gpointer key, value;
    uint64_t work[LP_MAX_HARTS];
    uint64_t raw_work[LP_MAX_HARTS];
    memcpy(work, s->region_work, sizeof(work));
    memcpy(raw_work, s->raw_region_work, sizeof(raw_work));
    for (unsigned h = 0; h < s->harts; h++) {
        profiled_work[h] += work[h];
        profiled_raw_work[h] += raw_work[h];
    }
    GPtrArray *features = g_ptr_array_new();
    g_hash_table_iter_init(&iter, s->bbv);
    while (g_hash_table_iter_next(&iter, &key, &value)) {
        g_ptr_array_add(features, key);
    }
    g_ptr_array_sort(features, compare_string_ptr);
    fprintf(regions_file,
            "{\"type\":\"region\",\"index\":%" PRIu64 ",\"boundary_mode\":\"%s\","
            "\"start\":{\"hart\":%u,\"pc\":\"0x%" PRIx64 "\",\"count\":\"%" PRIu64 "\",\"kind\":\"%s\",\"branch_pc\":\"0x%" PRIx64 "\",\"branch_count\":\"%" PRIu64 "\",\"header_pc\":\"0x%" PRIx64 "\",\"header_count\":\"%" PRIu64 "\"},"
            "\"end\":{\"hart\":%u,\"pc\":\"0x%" PRIx64 "\",\"count\":\"%" PRIu64 "\",\"kind\":\"%s\",\"branch_pc\":\"0x%" PRIx64 "\",\"branch_count\":\"%" PRIu64 "\",\"header_pc\":\"0x%" PRIx64 "\",\"header_count\":\"%" PRIu64 "\"},"
            "\"work\":[%" PRIu64 ",%" PRIu64 "],\"raw_work\":[%" PRIu64 ",%" PRIu64 "],"
            "\"excluded_work\":[%" PRIu64 ",%" PRIu64 "],\"fingerprint\":\"%" PRIx64 "\",\"bbv\":{",
            s->region_index, loop_header_mode ? "loop-header" : (s->gem5_backedge_mode ? "gem5-backedge" : "selected"),
            begin->hart, begin->pc, begin->count,
            s->gem5_backedge_mode && begin->branch_pc_boundary ? "pc" :
                (begin->taken_branch ? "taken" : "pc"),
            begin->branch_pc, begin->branch_count,
            begin->target_pc ? begin->target_pc : begin->pc,
            begin->target_count ? begin->target_count : begin->count,
            end->hart, end->pc, end->count,
            s->gem5_backedge_mode && end->branch_pc_boundary ? "pc" :
                (end->taken_branch ? "taken" : "pc"),
            end->branch_pc, end->branch_count,
            end->target_pc ? end->target_pc : end->pc,
            end->target_count ? end->target_count : end->count,
            work[0], work[1], raw_work[0], raw_work[1],
            raw_work[0] - work[0], raw_work[1] - work[1],
            s->region_fingerprint);
    for (guint i = 0; i < features->len; i++) {
        const char *feature = g_ptr_array_index(features, i);
        uint64_t *count = g_hash_table_lookup(s->bbv, feature);
        fprintf(regions_file, "%s\"%s\":%" PRIu64,
                i ? "," : "", feature, *count);
    }
    fprintf(regions_file, "},\"raw_bbv\":{");
    g_hash_table_iter_init(&iter, s->raw_bbv);
    bool raw_first = true;
    while (g_hash_table_iter_next(&iter, &key, &value)) {
        const char *feature = key;
        uint64_t *count = value;
        fprintf(regions_file, "%s\"%s\":%" PRIu64,
                raw_first ? "" : ",", feature, *count);
        raw_first = false;
    }
    uint64_t ms_app = region_privilege_instructions[0][LP_PRIV_SUPERVISOR] +
                      region_privilege_instructions[0][LP_PRIV_MACHINE];
    uint64_t ms_outside = region_privilege_instructions[1][LP_PRIV_SUPERVISOR] +
                          region_privilege_instructions[1][LP_PRIV_MACHINE];
    uint64_t unknown_app = region_privilege_instructions[0][LP_PRIV_UNKNOWN];
    uint64_t unknown_outside = region_privilege_instructions[1][LP_PRIV_UNKNOWN];
    fprintf(regions_file,
            "},\"instruction_distribution\":{\"M/S\":%" PRIu64
            ",\"M/S_APP\":%" PRIu64 ",\"M/S_OUTSIDE_APP\":%" PRIu64
            ",\"U_SYNC\":%" PRIu64 ",\"U_KEEP_UNCLASSIFIED\":%" PRIu64
            ",\"U_OUTSIDE_APP\":%" PRIu64 ",\"PRIVILEGE_UNKNOWN\":%" PRIu64
            ",\"PRIVILEGE_UNKNOWN_APP\":%" PRIu64
            ",\"PRIVILEGE_UNKNOWN_OUTSIDE_APP\":%" PRIu64
            ",\"TOTAL_GUEST_CALLBACKS\":%" PRIu64
            ",\"APP_RAW\":%" PRIu64 ",\"APP_EFFECTIVE\":%" PRIu64 "}",
            ms_app + ms_outside, ms_app, ms_outside,
            region_user_filtered, region_user_kept, region_user_outside_app,
            unknown_app + unknown_outside, unknown_app, unknown_outside,
            region_guest_instruction_callbacks,
            raw_work[0] + raw_work[1], work[0] + work[1]);
    memset(region_privilege_instructions, 0, sizeof(region_privilege_instructions));
    region_user_filtered = region_user_kept = 0;
    region_user_outside_app = region_guest_instruction_callbacks = 0;
    fprintf(regions_file, ",\"global_bbv\":{");
    g_hash_table_iter_init(&iter, s->global_bbv);
    bool global_first = true;
    while (g_hash_table_iter_next(&iter, &key, &value)) {
        const char *feature = key;
        uint64_t *count = value;
        fprintf(regions_file, "%s\"%s\":%" PRIu64,
                global_first ? "" : ",", feature, *count);
        global_first = false;
    }
    fprintf(regions_file, "},\"raw_global_bbv\":{");
    g_hash_table_iter_init(&iter, s->raw_global_bbv);
    bool raw_global_first = true;
    while (g_hash_table_iter_next(&iter, &key, &value)) {
        const char *feature = key;
        uint64_t *count = value;
        fprintf(regions_file, "%s\"%s\":%" PRIu64,
                raw_global_first ? "" : ",", feature, *count);
        raw_global_first = false;
    }
    fprintf(regions_file, "},\"bb_inst\":{");
    g_hash_table_iter_init(&iter, s->bb_inst);
    bool first_length = true;
    while (g_hash_table_iter_next(&iter, &key, &value)) {
        uint64_t pc = *(uint64_t *)key;
        uint64_t *length = value;
        fprintf(regions_file, "%s\"0x%" PRIx64 "\":%" PRIu64,
                first_length ? "" : ",", pc, *length);
        first_length = false;
    }
    fprintf(regions_file, "}}\n");
    s->region_index++;
    fflush(regions_file); g_ptr_array_free(features, true);
}
static void vcpu_init(unsigned int vcpu, void *userdata)
{
    (void)userdata;
    if (vcpu >= expected_harts || vcpu >= LP_MAX_HARTS) {
        return;
    }

    GArray *registers = qemu_plugin_get_registers();
    for (guint i = 0; i < registers->len; i++) {
        qemu_plugin_reg_descriptor *reg =
            &g_array_index(registers, qemu_plugin_reg_descriptor, i);
        if (!g_strcmp0(reg->name, "priv")) {
            priv_registers[vcpu] = reg->handle;
            break;
        }
    }
    scope_register_init(vcpu, registers);
    g_array_free(registers, TRUE);

    if (priv_registers[vcpu]) {
        priv_values[vcpu] = g_byte_array_new();
    } else {
        fprintf(stderr,
                "looppoint: vCPU %u has no RISC-V privilege register; "
                "its instructions will not be counted\n", vcpu);
    }
}

static LPPrivilege vcpu_privilege(unsigned int vcpu)
{
    GByteArray *value;
    uint64_t privilege = 0;

    if (vcpu >= LP_MAX_HARTS || !priv_registers[vcpu] ||
        !priv_values[vcpu]) {
        return LP_PRIV_UNKNOWN;
    }

    value = priv_values[vcpu];
    g_byte_array_set_size(value, 0);
    if (!qemu_plugin_read_register(priv_registers[vcpu], value) ||
        value->len == 0 || value->len > sizeof(privilege)) {
        return LP_PRIV_UNKNOWN;
    }
    for (guint i = 0; i < value->len; i++) {
        privilege |= (uint64_t)value->data[i] << (i * 8);
    }

    /* RISC-V GDB's priv register stores privilege in bits [1:0]. */
    switch (privilege & 0x3) {
    case 0: return LP_PRIV_USER;
    case 1: return LP_PRIV_SUPERVISOR;
    case 3: return LP_PRIV_MACHINE;
    default: return LP_PRIV_UNKNOWN;
    }
}

static bool vcpu_is_user_mode(unsigned int vcpu)
{
    return vcpu_privilege(vcpu) == LP_PRIV_USER;
}

static void audit_pc_instruction(uint64_t pc, LPPrivilege privilege, bool in_roi,
                                 bool filtered)
{
    LPPcAudit *row = g_hash_table_lookup(pc_audit, &pc);
    if (!row) {
        uint64_t *key = g_new(uint64_t, 1);
        *key = pc;
        row = g_new0(LPPcAudit, 1);
        row->pc = pc;
        g_hash_table_insert(pc_audit, key, row);
    }
    row->observed++;
    row->privilege[privilege]++;
    if (in_roi) {
        row->roi_observed++;
        row->roi_privilege[privilege]++;
        if (privilege == LP_PRIV_USER) {
            if (current_sync_context) row->roi_sync_context++;
            if (filtered) row->roi_pc_filtered++;
            else row->roi_pc_kept++;
        }
    }
}

static gint compare_pc_audit(gconstpointer a, gconstpointer b)
{
    const LPPcAudit *left = *(LPPcAudit * const *)a;
    const LPPcAudit *right = *(LPPcAudit * const *)b;
    return left->pc < right->pc ? -1 : left->pc > right->pc;
}

static uint64_t lookup_bb(uint64_t pc)
{
    size_t lo = 0, hi = static_blocks->len;
    while (lo < hi) {
        size_t mid = (lo + hi) / 2;
        StaticBlock *b = &g_array_index(static_blocks, StaticBlock, mid);
        if (pc < b->begin) hi = mid;
        else if (pc >= b->end) lo = mid + 1;
        else return b->begin;
    }
    return 0;
}
static bool lookup_excluded(uint64_t pc)
{
    size_t lo = 0, hi = sync_ranges->len;
    while (lo < hi) {
        size_t mid = (lo + hi) / 2;
        StaticBlock *b = &g_array_index(sync_ranges, StaticBlock, mid);
        if (pc < b->begin) hi = mid;
        else if (pc >= b->end) lo = mid + 1;
        else return true;
    }
    return false;
}
static bool canonical_loop_mark_allowed(uint64_t pc)
{
    return lp_loop_mark_admitted(eligible_loop_headers, pc, lookup_excluded(pc),
                                sync_context_apply && current_sync_context);
}

static void count_only(uint64_t pc)
{
    uint64_t *count = g_hash_table_lookup(state->counts, &pc);
    if (count) ++*count;
    else { uint64_t *key=g_new(uint64_t,1), *value=g_new(uint64_t,1);
        *key=pc;*value=1;g_hash_table_insert(state->counts,key,value); }
}
static void outside_app_tb(unsigned int vcpu, void *opaque)
{
    (void)opaque;
    if (vcpu >= expected_harts) return;
    if (!vcpu_is_user_mode(vcpu)) {
        g_mutex_lock(&lock);
        kernel_tb_entries++;
        if (roi_active) kernel_tb_entries_roi++;
        g_mutex_unlock(&lock);
    }
}
static void instruction_exec(unsigned int vcpu, void *udata)
{
    LPInsn *insn = udata;
    if (vcpu >= expected_harts) return;
    if (!insn->in_app && !g_atomic_int_get(&roi_active_flag)) return;
    LPPrivilege privilege = vcpu_privilege(vcpu);
    bool user = privilege == LP_PRIV_USER;
    g_mutex_lock(&lock);
    bool roi_end_before_instruction = user && roi_active && insn->pc == roi_end;
    current_sync_context = user && insn->in_app ? scope_observe(vcpu, insn->pc) : false;
    bool excluded = insn->excluded || (sync_context_apply && current_sync_context);
    if (insn->in_app) audit_pc_instruction(insn->pc, privilege,
                         (roi_active || (user && !roi_done && insn->pc == roi_begin)) &&
                             !roi_end_before_instruction,
                         excluded);
    if (user) user_callbacks++;
    if (user && !roi_done && !roi_active && insn->pc == roi_begin) {
        roi_active = true;
        g_atomic_int_set(&roi_active_flag, 1);
        state->have_start = true;
        state->start = (LPMarker){ .hart=vcpu, .pc=insn->pc, .count=lp_count(state,insn->pc)+1 };
        state->start_fingerprint = state->fingerprint;
        state->region_fingerprint = UINT64_C(14695981039346656037);
        fprintf(stderr, "looppoint: ROI_BEGIN pc=0x%" PRIx64 "\n", insn->pc);
    }
    if (user && roi_active) audit_static_mark(vcpu, insn->pc);
    if (canonical_mode && roi_active) {
        lp_resolve_branch(state,vcpu,insn->pc);
        lp_observe_barrier(state,vcpu,insn->pc,user);
        selection_finalize(state,cumulative_effective_work(state));
    }
    if (user && roi_active && insn->pc == roi_end) {
        LPMarker end = { .hart=vcpu, .pc=insn->pc, .count=lp_count(state,insn->pc)+1 };
        if (state->tile_interval) lp_close_tile(state);
        lp_close(state,end);
        state->have_start=false;roi_active=false;roi_done=true;
        g_atomic_int_set(&roi_active_flag, 0);
        fprintf(stderr, "looppoint: ROI_END pc=0x%" PRIx64 " regions=%" PRIu64 "\n",insn->pc,state->region_index);
    }
    if (roi_active) {
        if (gem5_backedge_mode && !canonical_mode) lp_observe_barrier(state, vcpu, insn->pc, user);
        if (insn->in_app && !insn->bb) unmapped_instructions++;
        if (user && excluded) sync_filtered++;
        state->static_bb[vcpu] = insn->in_app && insn->bb ? insn->bb : insn->pc;
        state->external_excluded[vcpu] = insn->in_app && excluded;
        uint64_t before_work=cumulative_effective_work(state);
        lp_observe(state, vcpu, insn->pc, insn->in_app ? insn->op : 0, user);
        region_privilege_instructions[insn->in_app ? 0 : 1][privilege]++;
        region_guest_instruction_callbacks++;
        if (user) {
            if (!insn->in_app) region_user_outside_app++;
            else if (excluded) region_user_filtered++;
            else region_user_kept++;
        }
        if(canonical_mode && !selection_failed && before_work>=selection_low) {
            WindowInstruction record={.hart=vcpu,.bb=state->static_bb[vcpu],
                .privilege=(unsigned)privilege,.in_app=insn->in_app,.user=user,
                .excluded=excluded,
                .effective=insn->in_app && cumulative_effective_work(state)>before_work};
            bool merged=false;
            if (!record.in_app && selection_window->len &&
                (!have_choice || best_choice.prefix_length!=selection_window->len)) {
                WindowInstruction *last=&g_array_index(selection_window,WindowInstruction,selection_window->len-1);
                if (!last->in_app && last->hart==record.hart && last->privilege==record.privilege &&
                    last->user==record.user) {
                    last->repeats=(last->repeats ? last->repeats : 1)+1;merged=true;
                }
            }
            if (!merged) g_array_append_val(selection_window,record);
            if(selection_window->len>150000000U) selection_fail("EXCESSIVE_RAW_WINDOW_SPIN",before_work);
        }
    } else {
        if (insn->in_app) {
            outside_roi_app++;
            if (user) count_only(insn->pc);
        }
    }
    g_mutex_unlock(&lock);
}
static void tb_translate(struct qemu_plugin_tb *tb, void *userdata)
{
    (void)userdata;
    bool has_app = false;
    uint64_t tb_feature=0;
    if(tcg_tb_bbv){
        for(size_t i=0;i<qemu_plugin_tb_n_insns(tb);i++){
            uint64_t pc=qemu_plugin_insn_vaddr(qemu_plugin_tb_get_insn(tb,i));
            if(pc>=app_begin && pc<app_end){
                g_mutex_lock(&lock);tb_feature=lp_tb_from_translation(tb_features,tb);g_mutex_unlock(&lock);break;
            }
        }
    }
    for (size_t i = 0; i < qemu_plugin_tb_n_insns(tb); i++) {
        struct qemu_plugin_insn *qi = qemu_plugin_tb_get_insn(tb,i);
        uint64_t pc=qemu_plugin_insn_vaddr(qi);
        bool in_app = pc >= app_begin && pc < app_end;
        has_app |= in_app;
        LPInsn *x = g_new0(LPInsn,1);x->pc=pc;x->size=qemu_plugin_insn_size(qi);
        x->in_app = in_app;
        if (in_app) {
            uint8_t bytes[4]={0};
            if(x->size>sizeof(bytes) || qemu_plugin_insn_data(qi,bytes,x->size)!=x->size){g_free(x);continue;}
            for(unsigned j=0;j<x->size;j++)x->op|=(uint32_t)bytes[j]<<(j*8);
            x->bb=tcg_tb_bbv?tb_feature:lookup_bb(pc);x->excluded=lookup_excluded(pc);
        }
        g_mutex_lock(&lock);g_ptr_array_add(instructions,x);
        qemu_plugin_register_vcpu_insn_exec_cb(qi,instruction_exec,QEMU_PLUGIN_CB_R_REGS,x);
        g_mutex_unlock(&lock);
    }
    if(!has_app)qemu_plugin_register_vcpu_tb_exec_cb(tb,outside_app_tb,QEMU_PLUGIN_CB_R_REGS,NULL);
}
static void at_exit(void *userdata)
{
    scope_close();
    (void)userdata;
    g_mutex_lock(&lock);
    if (state) {
        if (!roi_done) lp_finish(state);
        uint64_t total = 0;
        for (unsigned h = 0; h < state->harts; h++) total += state->total_work[h];
        fprintf(stderr, "From plugin, all exec instrs %" PRIu64 "\n", total);
        flush_edge_census(UINT64_MAX);
        if (regions_file) {
            uint64_t work = 0, raw_work = 0, pre_region = 0;
            for (unsigned h = 0; h < state->harts; h++) {
                work += profiled_work[h];
                raw_work += profiled_raw_work[h];
                pre_region += state->pre_region_work[h];
            }
            fprintf(regions_file,
                    "{\"type\":\"complete\",\"regions\":%" PRIu64
                    ",\"work\":%" PRIu64 ",\"raw_work\":%" PRIu64
                    ",\"total_work\":%" PRIu64 ",\"filtered_total_work\":%" PRIu64
                    ",\"pre_region_work\":%" PRIu64
                    ",\"post_region_work\":%" PRIu64
                    ",\"roi_end_seen\":%s,\"sync_filtered_instructions\":%" PRIu64
                    ",\"nonuser_tb_entries\":%" PRIu64 ",\"nonuser_tb_entries_during_roi\":%" PRIu64
                    ",\"unmapped_instructions\":%" PRIu64 ",\"outside_roi_app_callbacks\":%" PRIu64
                    ",\"bbv_definition\":\"%s\"}\n",
                    state->region_index, work, raw_work,
                    state->raw_total_work[0] + state->raw_total_work[1],
                    total, pre_region, state->post_region_work,
                    roi_done ? "true" : "false", sync_filtered, kernel_tb_entries,
                    kernel_tb_entries_roi, unmapped_instructions, outside_roi_app,
                    tcg_tb_bbv?"hart_x_tcg_TB_instruction_weight":"hart_x_static_BB_instruction_weight");
        }
        if (pc_audit_file) {
            GPtrArray *rows = g_ptr_array_new();
            GHashTableIter pc_iter;
            gpointer value;
            g_hash_table_iter_init(&pc_iter, pc_audit);
            while (g_hash_table_iter_next(&pc_iter, NULL, &value)) {
                g_ptr_array_add(rows, value);
            }
            g_ptr_array_sort(rows, compare_pc_audit);
            for (guint i = 0; i < rows->len; i++) {
                LPPcAudit *row = g_ptr_array_index(rows, i);
                fprintf(pc_audit_file,
                        "{\"type\":\"pc\",\"pc\":\"0x%" PRIx64
                        "\",\"observed\":%" PRIu64 ",\"roi_observed\":%" PRIu64
                        ",\"privilege\":{\"U\":%" PRIu64 ",\"S\":%" PRIu64
                        ",\"M\":%" PRIu64 ",\"UNKNOWN\":%" PRIu64
                        "},\"roi_privilege\":{\"U\":%" PRIu64 ",\"S\":%" PRIu64
                        ",\"M\":%" PRIu64 ",\"UNKNOWN\":%" PRIu64
                        "},\"roi_pc_filtered\":%" PRIu64 ",\"roi_pc_kept\":%" PRIu64
                        ",\"sync_context\":%" PRIu64 ",\"sync_context_observed\":%s}\n",
                        row->pc, row->observed, row->roi_observed,
                        row->privilege[LP_PRIV_USER], row->privilege[LP_PRIV_SUPERVISOR],
                        row->privilege[LP_PRIV_MACHINE], row->privilege[LP_PRIV_UNKNOWN],
                        row->roi_privilege[LP_PRIV_USER], row->roi_privilege[LP_PRIV_SUPERVISOR],
                        row->roi_privilege[LP_PRIV_MACHINE], row->roi_privilege[LP_PRIV_UNKNOWN],
                        row->roi_pc_filtered, row->roi_pc_kept, row->roi_sync_context,
                        sync_operations_path ? "true" : "false");
            }
            fprintf(pc_audit_file,
                    "{\"type\":\"complete\",\"event_semantics\":\"instruction_callback_dispatch_pre_execution\",\"roi_end_seen\":%s,\"unique_pc\":%u}\n",
                    roi_done ? "true" : "false", rows->len);
            fclose(pc_audit_file);
            pc_audit_file = NULL;
            g_ptr_array_free(rows, TRUE);
        }
        if (loop_bodies_file) {
            GHashTableIter body_iter;
            gpointer branch_key, body_value;
            g_hash_table_iter_init(&body_iter, state->loop_body_pcs);
            while (g_hash_table_iter_next(&body_iter, &branch_key, &body_value)) {
                uint64_t branch_pc = *(uint64_t *)branch_key;
                GHashTable *body = body_value;
                GHashTableIter pc_iter;
                gpointer pc_key;
                bool first = true;
                fprintf(loop_bodies_file,
                        "{\"branch_pc\":\"0x%" PRIx64 "\",\"pcs\":[",
                        branch_pc);
                g_hash_table_iter_init(&pc_iter, body);
                while (g_hash_table_iter_next(&pc_iter, &pc_key, NULL)) {
                    fprintf(loop_bodies_file, "%s\"0x%" PRIx64 "\"",
                            first ? "" : ",", *(uint64_t *)pc_key);
                    first = false;
                }
                fprintf(loop_bodies_file, "]}\n");
            }
        }
    }
    if (regions_file) { fclose(regions_file); regions_file = NULL; }
    if (loops_file) { fclose(loops_file); loops_file = NULL; }
    if (loop_bodies_file) { fclose(loop_bodies_file); loop_bodies_file = NULL; }
    if (tiles_file) { fclose(tiles_file); tiles_file = NULL; }
    if (barriers_file) { fclose(barriers_file); barriers_file = NULL; }
    if (pc_audit_file) { fclose(pc_audit_file); pc_audit_file = NULL; }
    if (audit_marks_file) { fclose(audit_marks_file); audit_marks_file = NULL; }
    if(tb_features){
        char *path=g_build_filename(target_dir,"tb-features.jsonl",NULL);
        lp_tb_export(tb_features,path);g_free(path);g_hash_table_destroy(tb_features);tb_features=NULL;
    }
    if (selections_file) {fclose(selections_file);selections_file=NULL;}
    if (selection_window) {g_array_free(selection_window,true);selection_window=NULL;}
    if (stable_contexts) {g_hash_table_destroy(stable_contexts);stable_contexts=NULL;}
    if (edge_census) { g_hash_table_destroy(edge_census); edge_census = NULL; }
    if (pc_audit) { g_hash_table_destroy(pc_audit); pc_audit = NULL; }
    if (audit_mark_sites) { g_hash_table_destroy(audit_mark_sites); audit_mark_sites = NULL; }
    g_mutex_unlock(&lock);
    if (state) { lp_free(state); state = NULL; }
    if (instructions) { g_ptr_array_free(instructions, true); instructions = NULL; }
    for (unsigned h = 0; h < LP_MAX_HARTS; h++) {
        g_clear_pointer(&priv_values[h], g_byte_array_unref);
        priv_registers[h] = NULL;
    }
    g_mutex_clear(&lock);
}
QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id,
                                            const qemu_info_t *info,
                                            int argc, char **argv)
{
    uint64_t harts = info->system.max_vcpus;
    const uint64_t qemu_harts = info->system.max_vcpus;
    target_dir = NULL; workload = NULL;
    gem5_backedge_mode = false;
    GPtrArray *exclude_ranges = g_ptr_array_new_with_free_func(g_free);
    for (int i = 0; i < argc; i++) {
        g_auto(GStrv) kv = g_strsplit(argv[i], "=", 2);
        uint64_t n;
        if (!kv[0] || !kv[1]) { g_ptr_array_free(exclude_ranges, TRUE); return -1; }
        if (!strcmp(kv[0], "target")) target_dir = g_strdup(kv[1]);
        else if (!strcmp(kv[0], "workload")) workload = g_strdup(kv[1]);
        else if (!strcmp(kv[0], "interval") && parse_u64(kv[1], &interval)) {}
        else if (!strcmp(kv[0], "app-begin") && parse_u64(kv[1], &app_begin)) {}
        else if (!strcmp(kv[0], "app-end") && parse_u64(kv[1], &app_end)) {}
        else if (!strcmp(kv[0], "marker-begin") && parse_u64(kv[1], &marker_begin)) {}
        else if (!strcmp(kv[0], "marker-end") && parse_u64(kv[1], &marker_end)) {}
        else if (!strcmp(kv[0], "harts") && parse_u64(kv[1], &harts)) {}
        else if (!strcmp(kv[0], "boundary-mode") &&
                 !strcmp(kv[1], "gem5-backedge")) gem5_backedge_mode = true;
        else if (!strcmp(kv[0], "boundary-mode") &&
                 !strcmp(kv[1], "selected")) gem5_backedge_mode = false;
        else if (!strcmp(kv[0], "roi-begin") && parse_u64(kv[1], &roi_begin)) {}
        else if (!strcmp(kv[0], "roi-end") && parse_u64(kv[1], &roi_end)) {}
        else if (!strcmp(kv[0], "sync-operations")) sync_operations_path = g_strdup(kv[1]);
        else if (!strcmp(kv[0], "sync-context-apply")) sync_context_apply = !strcmp(kv[1], "true");
        else if (!strcmp(kv[0], "bbv-source")) {
            if(!strcmp(kv[1],"tcg-tb"))tcg_tb_bbv=true;
            else if(!strcmp(kv[1],"static"))tcg_tb_bbv=false;
            else return -1;
        }
        else if (!strcmp(kv[0], "static-blocks")) static_blocks_path = g_strdup(kv[1]);
        else if (!strcmp(kv[0], "sync-ranges")) sync_ranges_path = g_strdup(kv[1]);
        else if (!strcmp(kv[0], "barrier-markers")) barrier_markers_path = g_strdup(kv[1]);
        else if (!strcmp(kv[0], "audit-markers")) audit_markers_path = g_strdup(kv[1]);
        else if (!strcmp(kv[0], "tile-work") && parse_u64(kv[1], &tile_work_interval)) {}
        else if (!strcmp(kv[0], "eligible-loop-headers")) eligible_loop_headers_path=g_strdup(kv[1]);
        else if (!strcmp(kv[0], "stable-map")) {stable_map_path=g_strdup(kv[1]); canonical_mode=true;}
        else if (!strcmp(kv[0], "region-tolerance-pct") && parse_u64(kv[1], &region_tolerance_pct)) {}
        else if (!strcmp(kv[0], "loop-headers")) loop_header_path = g_strdup(kv[1]);
        else if (!strcmp(kv[0], "boundary-mode") &&
                 !strcmp(kv[1], "loop-header")) loop_header_mode = true;
        else if (!strcmp(kv[0], "loop-markers")) loop_marker_path = g_strdup(kv[1]);
        else if (!strcmp(kv[0], "exclude-work-pcs")) excluded_work_pcs_path = g_strdup(kv[1]);
        else if (!strcmp(kv[0], "exclude")) g_ptr_array_add(exclude_ranges, g_strdup(kv[1]));
        else { fprintf(stderr, "looppoint: invalid plugin argument %s\n", kv[0]); g_ptr_array_free(exclude_ranges, TRUE); return -1; }
        (void)n;
    }
    expected_harts = harts;
    if (!target_dir || !workload || !interval || !app_begin || app_end <= app_begin ||
        !marker_begin || marker_end <= marker_begin || harts != 2 ||
        !info->system_emulation || qemu_harts != harts ||
        !g_str_has_prefix(info->target_name, "riscv")) {
        fprintf(stderr, "looppoint: require system RISC-V, two harts, target/workload, interval and valid app/marker ranges\n"); return -1;
    }
    if (!roi_begin || !roi_end || (!tcg_tb_bbv && !static_blocks_path) || (tcg_tb_bbv && static_blocks_path) || !sync_ranges_path ||
        region_tolerance_pct > 50) return -1;
    if (loop_header_mode && (!loop_header_path || loop_marker_path || gem5_backedge_mode)) {
        fprintf(stderr, "looppoint-header: loop-header mode requires loop-headers and cannot mix marker modes\n");
        return -1;
    }
    if (gem5_backedge_mode && (loop_header_path || loop_marker_path || !tile_work_interval)) {
        fprintf(stderr, "looppoint: gem5-backedge mode requires tile-work and forbids static marker files\n");
        return -1;
    }
    if (!loop_header_mode && !gem5_backedge_mode && !loop_marker_path) {
        fprintf(stderr, "looppoint: selected mode requires loop-markers\n");
        return -1;
    }
    if (canonical_mode && !gem5_backedge_mode) return -1;
    if (barrier_markers_path && !gem5_backedge_mode) {
        fprintf(stderr, "looppoint: barrier-markers require gem5-backedge discovery mode\n");
        return -1;
    }
    if(tcg_tb_bbv)tb_features=lp_tb_registry_new();
    static_blocks=g_array_new(false,false,sizeof(StaticBlock));
    sync_ranges=g_array_new(false,false,sizeof(StaticBlock));
    const char *files[2]={static_blocks_path,sync_ranges_path};
    GArray *arrays[2]={static_blocks,sync_ranges};
    for(unsigned i=0;i<2;++i){
        if(i==0 && tcg_tb_bbv)continue;
        FILE *f=fopen(files[i],"r");if(!f)return -1;char line[256];
        while(fgets(line,sizeof(line),f)){
            StaticBlock block;unsigned long long begin,end;
            if(sscanf(line,"%llx %llx",&begin,&end)!=2 || end<=begin){fclose(f);return -1;}
            block.begin=begin;block.end=end;
            if(arrays[i]->len && g_array_index(arrays[i],StaticBlock,arrays[i]->len-1).end>block.begin){fclose(f);return -1;}
            g_array_append_val(arrays[i],block);
        }
        fclose(f);
    }
    if (g_mkdir_with_parents(target_dir, 0775)) return -1;
    char *p = g_build_filename(target_dir, "looppoint-regions.jsonl", NULL);
    regions_file = fopen(p, "w"); g_free(p);
    if (!regions_file) return -1;
    p = g_build_filename(target_dir, "looppoint-loops.jsonl", NULL);
    loops_file = fopen(p, "w"); g_free(p);
    if (!loops_file) return -1;
    pc_audit = g_hash_table_new_full(g_int64_hash, g_int64_equal, g_free, g_free);
    p = g_build_filename(target_dir, "instruction-pcs.jsonl", NULL);
    pc_audit_file = fopen(p, "w"); g_free(p);
    if (!pc_audit_file) return -1;
    p = g_build_filename(target_dir, "mark-events.jsonl", NULL);
    audit_marks_file = fopen(p, "w"); g_free(p);
    if (!audit_marks_file) return -1;
    audit_mark_sites = g_hash_table_new_full(g_int64_hash, g_int64_equal, g_free,
                                             (GDestroyNotify)g_ptr_array_unref);
    if (audit_markers_path) {
        FILE *marks = fopen(audit_markers_path, "r");
        if (!marks) return -1;
        char line[512];
        while (fgets(line, sizeof(line), marks)) {
            unsigned long long pc;
            char type[96], trigger[128], status[64] = "UNKNOWN";
            if (line[0] == '#' || line[0] == '\n') continue;
            int fields = sscanf(line, "%llx %95s %127s %63s", &pc, type, trigger, status);
            if (fields < 3 || pc < app_begin || pc >= app_end) {
                fclose(marks);
                return -1;
            }
            uint64_t lookup = (uint64_t)pc;
            GPtrArray *sites = g_hash_table_lookup(audit_mark_sites, &lookup);
            if (!sites) {
                uint64_t *key = g_new(uint64_t, 1);
                *key = lookup;
                sites = g_ptr_array_new_with_free_func(audit_mark_free);
                g_hash_table_insert(audit_mark_sites, key, sites);
            }
            LPAuditMark *site = g_new0(LPAuditMark, 1);
            site->type = g_strdup(type);
            site->trigger = g_strdup(trigger);
            site->selection_priority =
                (fields >= 4 && !strcmp(status, "STABLE") &&
                 (!strcmp(type, "TEAM_FORK_BEGIN") || !strcmp(type, "TEAM_JOIN_COMPLETE"))) ? 1 : 5;
            g_ptr_array_add(sites, site);
        }
        fclose(marks);
    }
    p = g_build_filename(target_dir, "looppoint-loop-bodies.jsonl", NULL);
    loop_bodies_file = fopen(p, "w"); g_free(p);
    if (!loop_bodies_file) return -1;
    if (gem5_backedge_mode) {
        edge_census = g_hash_table_new_full(edge_census_hash, edge_census_equal,
                                            g_free, g_free);
        p = g_build_filename(target_dir, "looppoint-tiles.jsonl", NULL);
        tiles_file = fopen(p, "w"); g_free(p);
        if (!tiles_file) return -1;
        p = g_build_filename(target_dir, "looppoint-barriers.jsonl", NULL);
        barriers_file = fopen(p, "w"); g_free(p);
        if (!barriers_file) return -1;
    }
    expected_harts = harts;
    state = lp_new(harts, interval, app_begin, app_end, marker_begin, marker_end,
                   on_marker, on_region, NULL);
    lp_set_gem5_backedge_mode(state, gem5_backedge_mode);
    if (gem5_backedge_mode) {
        lp_set_tile_interval(state, tile_work_interval);
        lp_set_tile_callback(state, on_tile);
        lp_set_barrier_callback(state, on_barrier);
        if (barrier_markers_path) {
            g_autofree char *barrier_text = NULL;
            gsize barrier_length = 0;
            if (!g_file_get_contents(barrier_markers_path, &barrier_text,
                                     &barrier_length, NULL)) return -1;
            g_auto(GStrv) barrier_lines = g_strsplit(barrier_text, "\n", -1);
            for (guint i = 0; barrier_lines[i]; i++) {
                uint64_t pc;
                if (!barrier_lines[i][0] || barrier_lines[i][0] == '#') continue;
                if (!parse_u64(barrier_lines[i], &pc) || pc < app_begin ||
                    pc >= app_end || lookup_excluded(pc)) return -1;
                lp_add_barrier_marker(state, pc);
            }
        }
    }
    if (loop_header_mode) {
        g_autofree char *text = NULL;
        gsize length = 0;
        if (!g_file_get_contents(loop_header_path, &text, &length, NULL)) return -1;
        g_auto(GStrv) lines = g_strsplit(text, "\n", -1);
        for (guint i = 0; lines[i]; i++) {
            uint64_t pc;
            if (!lines[i][0] || lines[i][0] == '#') continue;
            if (!parse_u64(lines[i], &pc) || pc < marker_begin || pc >= marker_end ||
                lookup_excluded(pc)) return -1;
            lp_add_loop_header(state, pc);
        }
        if (!g_hash_table_size(state->loop_headers)) return -1;
    }
    state->instruction_weighted_bbv=true;
    state->skip_loop_bodies=true;
    if (canonical_mode) {
        if (!eligible_loop_headers_path) return -1;
        eligible_loop_headers=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,NULL);
        gchar *allowed_text=NULL;
        if (!g_file_get_contents(eligible_loop_headers_path,&allowed_text,NULL,NULL)) return -1;
        gchar **allowed_lines=g_strsplit(allowed_text,"\n",-1);
        for(unsigned i=0;allowed_lines[i];i++) {
            uint64_t pc;
            if(!allowed_lines[i][0] || allowed_lines[i][0]=='#')continue;
            if(!parse_u64(allowed_lines[i],&pc) || pc<app_begin || pc>=app_end || lookup_excluded(pc)) {
                g_strfreev(allowed_lines);g_free(allowed_text);return -1;
            }
            uint64_t *key=g_new(uint64_t,1);*key=pc;g_hash_table_add(eligible_loop_headers,key);
        }
        g_strfreev(allowed_lines);g_free(allowed_text);
        state->suppress_region_close=true;
        selection_window=g_array_new(false,false,sizeof(WindowInstruction));
        stable_contexts=g_hash_table_new_full(g_str_hash,g_str_equal,g_free,g_free);
        gchar *contents=NULL;
        if(!g_file_get_contents(stable_map_path,&contents,NULL,NULL))return -1;
        gchar **lines=g_strsplit(contents,"\n",-1);
        for(unsigned i=0;lines[i];i++) {
            if(!lines[i][0] || lines[i][0]=='#')continue;
            gchar *separator=strchr(lines[i],'\t');
            const char *status="STABLE_LOOPHEAD";
            if(separator){*separator='\0';status=separator+1;}
            if(!lines[i][0] || (strcmp(status,"STABLE_LOOPHEAD") &&
               strcmp(status,"UNKNOWN_LOOPHEAD") && strcmp(status,"UNSTABLE_LOOPHEAD") &&
               strcmp(status,"UNVALIDATED_FALLBACK"))) {
                g_strfreev(lines);g_free(contents);return -1;
            }
            g_hash_table_insert(stable_contexts,g_strdup(lines[i]),g_strdup(status));
        }
        g_strfreev(lines);g_free(contents);
        char *selection_path=g_build_filename(target_dir,"boundary-selections.jsonl",NULL);
        selections_file=fopen(selection_path,"w");g_free(selection_path);
        if(!selections_file)return -1;
        selection_bounds();
    }
    if (loop_marker_path) {
        g_autofree char *marker_text = NULL;
        gsize marker_length = 0;
        if (!g_file_get_contents(loop_marker_path, &marker_text,
                                 &marker_length, NULL)) {
            fprintf(stderr, "looppoint: cannot read selected loop-marker file\n");
            return -1;
        }
        g_auto(GStrv) marker_lines = g_strsplit(marker_text, "\n", -1);
        for (guint i = 0; marker_lines[i]; i++) {
            uint64_t branch_pc;
            if (!marker_lines[i][0] || marker_lines[i][0] == '#') {
                continue;
            }
            if (!parse_u64(marker_lines[i], &branch_pc)) {
                fprintf(stderr, "looppoint: invalid selected loop marker line %u\n", i + 1);
                return -1;
            }
            lp_add_loop_marker(state, branch_pc);
        }
        if (!g_hash_table_size(state->loop_markers)) {
            fprintf(stderr, "looppoint: selected loop-marker file is empty\n");
            return -1;
        }
    }
    if (excluded_work_pcs_path) {
        g_autofree char *pc_text = NULL;
        gsize pc_length = 0;
        if (!g_file_get_contents(excluded_work_pcs_path, &pc_text,
                                 &pc_length, NULL)) {
            fprintf(stderr, "looppoint: cannot read filtered-work PC file\n");
            return -1;
        }
        g_auto(GStrv) pc_lines = g_strsplit(pc_text, "\n", -1);
        for (guint i = 0; pc_lines[i]; i++) {
            uint64_t pc;
            if (!pc_lines[i][0] || pc_lines[i][0] == '#') {
                continue;
            }
            if (!parse_u64(pc_lines[i], &pc)) {
                fprintf(stderr, "looppoint: invalid filtered-work PC line %u\n", i + 1);
                return -1;
            }
            lp_exclude_work_pc(state, pc);
        }
    }
    for (guint i = 0; i < exclude_ranges->len; i++) {
        char *range = g_ptr_array_index(exclude_ranges, i);
        char *sep = strchr(range, ':'); uint64_t begin, end;
        if (!sep) { fprintf(stderr, "looppoint: exclude must be BEGIN:END\n"); return -1; }
        *sep++ = 0;
        if (!parse_u64(range, &begin) || !parse_u64(sep, &end) || end <= begin ||
            begin < app_begin || end > app_end) {
            fprintf(stderr, "looppoint: invalid excluded address range\n"); return -1;
        }
        lp_exclude(state, begin, end);
    }
    g_ptr_array_free(exclude_ranges, TRUE);
    instructions = g_ptr_array_new_with_free_func(g_free);
    g_mutex_init(&lock);
    plugin_id = id;
    if (!scope_load()) return -1;
    qemu_plugin_register_vcpu_init_cb(id, vcpu_init, NULL);
    qemu_plugin_register_vcpu_tb_trans_cb(id, tb_translate, NULL);
    qemu_plugin_register_atexit_cb(id, at_exit, NULL);
    fprintf(regions_file,
            "{\"type\":\"profile\",\"workload\":\"%s\",\"harts\":%u,\"interval\":%" PRIu64 ",\"tile_work\":%" PRIu64 ",\"app_begin\":\"0x%" PRIx64 "\",\"app_end\":\"0x%" PRIx64 "\",\"marker_begin\":\"0x%" PRIx64 "\",\"marker_end\":\"0x%" PRIx64 "\",\"privilege_filter\":\"riscv-user-mode\",\"boundary_mode\":\"%s\",\"bbv_source\":\"%s\",\"bbv_identity\":\"%s\"}\n",
            workload, expected_harts, interval, tile_work_interval, app_begin, app_end, marker_begin,
            marker_end, loop_header_mode ? "loop-header" : (gem5_backedge_mode ? "gem5-backedge" : "selected"),
            tcg_tb_bbv?"tcg-tb":"static",tcg_tb_bbv?"riscv-tcg-tb-v1-content-sha256-64":"static-block-start-pc");
    fprintf(stderr, "looppoint: enabled workload=%s harts=%u interval=%" PRIu64 " app=[0x%" PRIx64 ",0x%" PRIx64 ") markers=[0x%" PRIx64 ",0x%" PRIx64 ")\n",
            workload, expected_harts, interval, app_begin, app_end, marker_begin, marker_end);
    return 0;
}
