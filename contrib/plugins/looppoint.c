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

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;
typedef struct { uint64_t pc; uint32_t op; unsigned size; } LPInsn;
static qemu_plugin_id_t plugin_id;
static LPState *state;
static GMutex lock;
static GPtrArray *instructions;
static FILE *regions_file;
static FILE *loops_file;
static FILE *loop_bodies_file;
static char *target_dir, *workload, *loop_marker_path, *excluded_work_pcs_path;
static uint64_t interval, app_begin, app_end, marker_begin, marker_end;
static unsigned expected_harts;
static bool gem5_backedge_mode;
static uint64_t profiled_work[LP_MAX_HARTS], profiled_raw_work[LP_MAX_HARTS];
static struct qemu_plugin_register *priv_registers[LP_MAX_HARTS];
static GByteArray *priv_values[LP_MAX_HARTS];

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
static void on_marker(LPState *s, const LPMarker *m, void *opaque)
{
    (void)opaque;
    if (!loops_file || !m->taken_branch) {
        return;
    }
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
            ",\"has_load\":%s,\"has_compute\":%s"
            ",\"has_side_effect\":%s,\"has_atomic\":%s}\n",
            m->hart, m->pc, m->count,
            s->gem5_backedge_mode ? "gem5-backedge" : "selected",
            m->target_pc ? m->target_pc : m->pc,
            m->target_count ? m->target_count : m->count,
            m->branch_pc, m->branch_count, m->target_pc,
            m->iteration_index, m->iteration_work,
            m->iteration_has_load ? "true" : "false",
            m->iteration_has_compute ? "true" : "false",
            m->iteration_has_side_effect ? "true" : "false",
            m->iteration_has_atomic ? "true" : "false");
    fflush(loops_file);
    (void)s;
}
static gint compare_string_ptr(gconstpointer a, gconstpointer b)
{
    return g_strcmp0(*(char * const *)a, *(char * const *)b);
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
            s->region_index, s->gem5_backedge_mode ? "gem5-backedge" : "selected",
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
    fprintf(regions_file, "},\"global_bbv\":{");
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
    g_array_free(registers, TRUE);

    if (priv_registers[vcpu]) {
        priv_values[vcpu] = g_byte_array_new();
    } else {
        fprintf(stderr,
                "looppoint: vCPU %u has no RISC-V privilege register; "
                "its instructions will not be counted\n", vcpu);
    }
}

static bool vcpu_is_user_mode(unsigned int vcpu)
{
    GByteArray *value;
    uint64_t privilege = 0;

    if (vcpu >= LP_MAX_HARTS || !priv_registers[vcpu] ||
        !priv_values[vcpu]) {
        return false;
    }

    value = priv_values[vcpu];
    g_byte_array_set_size(value, 0);
    if (!qemu_plugin_read_register(priv_registers[vcpu], value) ||
        value->len == 0 || value->len > sizeof(privilege)) {
        return false;
    }
    for (guint i = 0; i < value->len; i++) {
        privilege |= (uint64_t)value->data[i] << (i * 8);
    }

    /* RISC-V GDB's priv register stores privilege in bits [1:0]. */
    return (privilege & 0x3) == 0;
}

static void instruction_exec(unsigned int vcpu, void *udata)
{
    LPInsn *insn = udata;
    if (vcpu >= expected_harts || insn->pc < app_begin || insn->pc >= app_end) return;
    bool user_mode = vcpu_is_user_mode(vcpu);
    g_mutex_lock(&lock);
    lp_observe(state, vcpu, insn->pc, insn->op, user_mode);
    g_mutex_unlock(&lock);
}
static void tb_translate(struct qemu_plugin_tb *tb, void *userdata)
{
    (void)userdata;
    for (size_t i = 0; i < qemu_plugin_tb_n_insns(tb); i++) {
        struct qemu_plugin_insn *qi = qemu_plugin_tb_get_insn(tb, i);
        LPInsn *x = g_new0(LPInsn, 1);
        x->pc = qemu_plugin_insn_vaddr(qi);
        x->size = qemu_plugin_insn_size(qi);
        uint8_t bytes[4] = {0};
        if (x->size > sizeof(bytes) ||
            qemu_plugin_insn_data(qi, bytes, x->size) != x->size) {
            g_free(x); continue;
        }
        for (unsigned j = 0; j < x->size; j++) {
            x->op |= (uint32_t)bytes[j] << (j * 8);
        }
        /* MTTCG may translate blocks on both vCPU threads concurrently. */
        g_mutex_lock(&lock);
        g_ptr_array_add(instructions, x);
        qemu_plugin_register_vcpu_insn_exec_cb(qi, instruction_exec,
                                                QEMU_PLUGIN_CB_R_REGS, x);
        g_mutex_unlock(&lock);
    }
}
static void at_exit(void *userdata)
{
    (void)userdata;
    g_mutex_lock(&lock);
    if (state) {
        lp_finish(state);
        uint64_t total = 0;
        for (unsigned h = 0; h < state->harts; h++) total += state->total_work[h];
        fprintf(stderr, "From plugin, all exec instrs %" PRIu64 "\n", total);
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
                    ",\"post_region_work\":%" PRIu64 "}\n",
                    state->region_index, work, raw_work,
                    state->raw_total_work[0] + state->raw_total_work[1],
                    total, pre_region, state->post_region_work);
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
    if (gem5_backedge_mode && loop_marker_path) {
        fprintf(stderr, "looppoint: gem5-backedge mode discovers candidates dynamically; do not pass loop-markers\n");
        return -1;
    }
    if (g_mkdir_with_parents(target_dir, 0775)) return -1;
    char *p = g_build_filename(target_dir, "looppoint-regions.jsonl", NULL);
    regions_file = fopen(p, "w"); g_free(p);
    if (!regions_file) return -1;
    p = g_build_filename(target_dir, "looppoint-loops.jsonl", NULL);
    loops_file = fopen(p, "w"); g_free(p);
    if (!loops_file) return -1;
    p = g_build_filename(target_dir, "looppoint-loop-bodies.jsonl", NULL);
    loop_bodies_file = fopen(p, "w"); g_free(p);
    if (!loop_bodies_file) return -1;
    expected_harts = harts;
    state = lp_new(harts, interval, app_begin, app_end, marker_begin, marker_end,
                   on_marker, on_region, NULL);
    lp_set_gem5_backedge_mode(state, gem5_backedge_mode);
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
    qemu_plugin_register_vcpu_init_cb(id, vcpu_init, NULL);
    qemu_plugin_register_vcpu_tb_trans_cb(id, tb_translate, NULL);
    qemu_plugin_register_atexit_cb(id, at_exit, NULL);
    fprintf(regions_file,
            "{\"type\":\"profile\",\"workload\":\"%s\",\"harts\":%u,\"interval\":%" PRIu64 ",\"app_begin\":\"0x%" PRIx64 "\",\"app_end\":\"0x%" PRIx64 "\",\"marker_begin\":\"0x%" PRIx64 "\",\"marker_end\":\"0x%" PRIx64 "\",\"privilege_filter\":\"riscv-user-mode\",\"boundary_mode\":\"%s\"}\n",
            workload, expected_harts, interval, app_begin, app_end, marker_begin,
            marker_end, gem5_backedge_mode ? "gem5-backedge" : "selected");
    fprintf(stderr, "looppoint: enabled workload=%s harts=%u interval=%" PRIu64 " app=[0x%" PRIx64 ",0x%" PRIx64 ") markers=[0x%" PRIx64 ",0x%" PRIx64 ")\n",
            workload, expected_harts, interval, app_begin, app_end, marker_begin, marker_end);
    return 0;
}
