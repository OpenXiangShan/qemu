/* SPDX-License-Identifier: GPL-2.0-or-later */
/* RV64 Linux main-ELF coverage. Only public QEMU plugin APIs are used. */
#include <qemu-plugin.h>
#include <glib.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <inttypes.h>
#include "../appcov/protocol.h"

#define USER_VA_LIMIT (UINT64_C(1) << 63)

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;

typedef struct {
    char *elf_hash, *id;
    struct appcov_instruction *records;
    size_t count;
    uint64_t low, high;
    bool fixed, fast_fixed;
} Index;

typedef struct {
    Index *index;
    struct appcov_request request;
    uint64_t satp_root;
    bool bound;
    uint8_t *hits, *branches;
    char *directory;
    char *error;
    uint64_t tb_checks, tb_flushes;
} Session;

typedef struct {
    struct qemu_plugin_register *gpr[32], *satp, *priv, *pc;
    GByteArray *buffer;
} Registers;

typedef struct Tb Tb;
typedef struct {
    Tb *tb;
    uint64_t pc;
    uint32_t opcode;
    uint8_t size;
    size_t index;
} Insn;
struct Tb {
    uint64_t pc, cached_bias;
    Index *cached_index;
    size_t count;
    struct qemu_plugin_scoreboard *pending;
    Insn insns[];
};

static GPtrArray *indexes, *translations;
static Registers regs;
static Session *session;
static char *output_dir;
static uint64_t last_sequence;
static bool verbose, registers_ready;
static struct qemu_plugin_scoreboard *scoreboard;
static qemu_plugin_u64 enabled, gate;
typedef struct {
    uint64_t enabled, gate;
} Gates;

static uint64_t read_register(struct qemu_plugin_register *handle)
{
    uint64_t value = 0;
    g_byte_array_set_size(regs.buffer, 0);
    if (!handle || qemu_plugin_read_register(handle, regs.buffer) != 8) {
        return UINT64_MAX;
    }
    memcpy(&value, regs.buffer->data, 8);
    return GUINT64_FROM_LE(value);
}

static bool read_memory(uint64_t address, void *dst, size_t length)
{
    if (!qemu_plugin_read_memory_vaddr(address, regs.buffer, length)) {
        return false;
    }
    memcpy(dst, regs.buffer->data, length);
    return true;
}

static void write_status(uint64_t address, struct appcov_request *r,
                         uint32_t status, const char *reason)
{
    r->status = GUINT32_TO_LE(status);
    g_strlcpy(r->reason, reason ? reason : "", sizeof(r->reason));
    g_byte_array_set_size(regs.buffer, sizeof(*r));
    memcpy(regs.buffer->data, r, sizeof(*r));
    if (!qemu_plugin_write_memory_vaddr(address, regs.buffer)) {
        qemu_plugin_outs("appcov: failed to acknowledge launcher\n");
    }
}

static bool test_bit(const uint8_t *data, size_t index)
{
    return data[index / 8] & (1u << (index & 7));
}

static bool is_conditional(uint32_t op, size_t length)
{
    return (length == 4 && (op & 0x7f) == 0x63) ||
           (length == 2 && (op & 3) == 1 && (op >> 13 == 6 || op >> 13 == 7));
}

static void set_bit(uint8_t *data, size_t index)
{
    data[index / 8] |= 1u << (index & 7);
}

static size_t lookup(Index *index, uint64_t pc)
{
    size_t lo = 0, hi = index->count;
    while (lo < hi) {
        size_t mid = lo + (hi - lo) / 2;
        if (index->records[mid].address < pc) {
            lo = mid + 1;
        } else {
            hi = mid;
        }
    }
    return lo < index->count && index->records[lo].address == pc ? lo
                                                                 : SIZE_MAX;
}

static void reset_translation_gates(bool active)
{
    for (size_t i = 0; i < translations->len; i++) {
        Tb *tb = g_ptr_array_index(translations, i);
        uint64_t *pending = qemu_plugin_scoreboard_find(tb->pending, 0);
        for (size_t j = 0; j < tb->count; j++) {
            pending[j] = 1;
        }
        pending[tb->count] = !active;
    }
}

static void invalidate(const char *reason)
{
    if (session && !session->error) {
        session->error = g_strdup(reason);
    }
    qemu_plugin_u64_set(enabled, 0, 0);
    qemu_plugin_u64_set(gate, 0, 0);
    reset_translation_gates(false);
}

static bool save_result(const char *state)
{
    if (!session) {
        return false;
    }
    Session *s = session;
    size_t hit_len = (s->index->count + 7) / 8;
    size_t branch_len = (s->index->count * 2 + 7) / 8;
    g_autofree char *hits =
        g_build_filename(s->directory, "instructions.bits", NULL);
    g_autofree char *branches =
        g_build_filename(s->directory, "branches.bits", NULL);
    g_autofree char *result =
        g_build_filename(s->directory, "result.json", NULL);
    g_autofree char *hit_hash =
        g_compute_checksum_for_data(G_CHECKSUM_SHA256, s->hits, hit_len);
    g_autofree char *branch_hash =
        g_compute_checksum_for_data(G_CHECKSUM_SHA256, s->branches, branch_len);
    /* reason is internal text or a bounded launcher string; escape JSON. */
    g_autofree char *reason = g_strescape(s->error ? s->error : "", NULL);
    g_autofree char *json = g_strdup_printf(
        "{\n\"version\":1,\"index_id\":\"%s\",\"elf_sha256\":\"%s\",\n"
        "\"run_id\":\"%s\",\"status\":\"%s\",\"reason\":\"%s\",\n"
        "\"pid\":%" PRIu64 ",\"bound\":%s,\"satp_root\":%" PRIu64 ","
        "\"load_bias\":%" PRIu64 ",\"wait_status\":%u,\"tb_checks\":%" PRIu64
        ",\n"
        "\"tb_flushes\":%" PRIu64
        ",\"instructions_sha256\":\"%s\",\"branches_sha256\":\"%s\"\n}\n",
        s->index->id, s->index->elf_hash, s->request.run_id, state, reason,
        GUINT64_FROM_LE(s->request.pid), s->bound ? "true" : "false",
        s->satp_root, GUINT64_FROM_LE(s->request.load_bias),
        GUINT32_FROM_LE(s->request.wait_status), s->tb_checks, s->tb_flushes,
        hit_hash, branch_hash);
    GError *error = NULL;
    bool ok = g_file_set_contents(hits, (char *)s->hits, hit_len, &error) &&
              g_file_set_contents(branches, (char *)s->branches, branch_len,
                                  &error) &&
              g_file_set_contents(result, json, -1, &error);
    if (error) {
        qemu_plugin_outs(error->message);
        qemu_plugin_outs("\n");
        g_error_free(error);
    }
    return ok;
}

static void free_session(void)
{
    if (session) {
        g_free(session->hits);
        g_free(session->branches);
        g_free(session->directory);
        g_free(session->error);
        g_free(session);
        session = NULL;
    }
}

static bool valid_id(const char *id)
{
    if (!id[0] || !strcmp(id, ".") || !strcmp(id, "..")) {
        return false;
    }
    for (const char *p = id; *p; p++) {
        if (!(g_ascii_isalnum(*p) || *p == '.' || *p == '-' || *p == '_')) {
            return false;
        }
    }
    return true;
}

static void marker(unsigned int cpu_index, void *userdata)
{
    uint64_t ptr = read_register(regs.gpr[10]);
    struct appcov_request r;
    if (verbose) {
        g_autofree char *msg = g_strdup_printf(
            "appcov: marker priv=%" PRIx64 " a7=%" PRIx64 " ptr=%" PRIx64 "\n",
            read_register(regs.priv), read_register(regs.gpr[17]), ptr);
        qemu_plugin_outs(msg);
    }
    if (read_register(regs.priv) != 0 ||
        read_register(regs.gpr[17]) != APPCOV_MAGIC ||
        !read_memory(ptr, &r, sizeof(r)) ||
        GUINT64_FROM_LE(r.magic) != APPCOV_MAGIC) {
        return;
    }
    if (GUINT32_FROM_LE(r.version) != APPCOV_VERSION ||
        GUINT32_FROM_LE(r.size) != sizeof(r) ||
        !memchr(r.run_id, 0, sizeof(r.run_id)) || !valid_id(r.run_id) ||
        !memchr(r.elf_sha256, 0, sizeof(r.elf_sha256)) ||
        !memchr(r.reason, 0, sizeof(r.reason))) {
        write_status(ptr, &r, APPCOV_ERROR, "invalid protocol packet");
        return;
    }
    if (!registers_ready) {
        write_status(ptr, &r, APPCOV_ERROR,
                     "required RV64 registers unavailable");
        return;
    }
    uint64_t seq = GUINT64_FROM_LE(r.sequence);
    uint32_t op = GUINT32_FROM_LE(r.operation);
    /* Sequence numbers belong to a launcher, not to the whole VM. */
    if (op != APPCOV_PREPARE && (!session || seq <= last_sequence ||
                                 strcmp(r.run_id, session->request.run_id))) {
        write_status(ptr, &r, APPCOV_ERROR,
                     "no matching session or stale sequence");
        return;
    }
    if (op == APPCOV_PREPARE) {
        if (session) {
            write_status(ptr, &r, APPCOV_ERROR, "another collection is active");
            return;
        }
        Index *index = NULL;
        for (size_t i = 0; i < indexes->len; i++) {
            Index *candidate = g_ptr_array_index(indexes, i);
            if (!strcmp(candidate->elf_hash, r.elf_sha256)) {
                index = candidate;
                break;
            }
        }
        if (!index || !GUINT64_FROM_LE(r.initial_pc) ||
            !GUINT64_FROM_LE(r.initial_sp) ||
            !GUINT64_FROM_LE(r.random_address) ||
            GUINT64_FROM_LE(r.initial_pc) >= USER_VA_LIMIT ||
            (index &&
             GUINT64_FROM_LE(r.load_bias) > USER_VA_LIMIT - index->high) ||
            (index && index->fixed && GUINT64_FROM_LE(r.load_bias))) {
            write_status(ptr, &r, APPCOV_ERROR,
                         "unknown ELF or invalid initial context");
            return;
        }
        g_autofree char *dir = g_build_filename(output_dir, r.run_id, NULL);
        if (g_file_test(dir, G_FILE_TEST_EXISTS) ||
            g_mkdir_with_parents(dir, 0755)) {
            write_status(ptr, &r, APPCOV_ERROR,
                         "run id already exists or output is unwritable");
            return;
        }
        session = g_new0(Session, 1);
        session->index = index;
        session->request = r;
        session->directory = g_steal_pointer(&dir);
        session->hits = g_malloc0((index->count + 7) / 8);
        session->branches = g_malloc0((index->count * 2 + 7) / 8);
        if (!save_result("incomplete")) {
            free_session();
            write_status(ptr, &r, APPCOV_ERROR,
                         "cannot persist initial result");
            return;
        }
        qemu_plugin_u64_set(enabled, cpu_index, 1);
        reset_translation_gates(true);
        last_sequence = seq;
        write_status(ptr, &r, APPCOV_OK, "prepared");
    } else if (op == APPCOV_FINISH || op == APPCOV_CANCEL) {
        qemu_plugin_u64_set(enabled, cpu_index, 0);
        qemu_plugin_u64_set(gate, cpu_index, 0);
        reset_translation_gates(false);
        session->request.wait_status = r.wait_status;
        if (op == APPCOV_CANCEL) {
            invalidate(r.reason[0] ? r.reason : "cancelled");
        }
        if (!session->bound && !session->error) {
            session->error = g_strdup("target never bound");
        }
        bool valid = !session->error;
        bool saved = save_result(valid ? "complete" : "invalid");
        write_status(ptr, &r, valid && saved ? APPCOV_OK : APPCOV_ERROR,
                     session->error ? session->error
                     : saved        ? "finished"
                                    : "result write failed");
        free_session();
        last_sequence = seq;
    } else if (op == APPCOV_QUERY) {
        last_sequence = seq;
        write_status(ptr, &r, session->error ? APPCOV_ERROR : APPCOV_OK,
                     session->bound ? "bound" : "prepared");
    } else {
        write_status(ptr, &r, APPCOV_ERROR, "unsupported operation");
    }
}

static uint64_t address_space(uint64_t satp)
{
    /* ASID can change without replacing the process page-table root. */
    return satp & UINT64_C(0xf0000fffffffffff);
}

static void tb_gate(unsigned int cpu_index, void *userdata)
{
    Tb *tb = userdata;
    Session *s = session;
    if (!s || s->error) {
        return;
    }
    /*
     * RV64 uses CF_PCREL: one cached physical TB can execute at several
     * virtual addresses (notably the same PIE/loader after another exec).
     * PC is current at TB entry; translation-time addresses are only offsets.
     */
    uint64_t actual_pc = read_register(regs.pc);
    uint64_t bias = GUINT64_FROM_LE(s->request.load_bias);
    bool in_range = actual_pc >= bias && actual_pc - bias >= s->index->low &&
                    actual_pc - bias < s->index->high;
    if (s->bound && !in_range) {
        return;
    }
    if (!s->bound && actual_pc != GUINT64_FROM_LE(s->request.initial_pc)) {
        return;
    }
    s->tb_checks++;
    if (read_register(regs.priv) != 0) {
        return;
    }
    uint64_t satp = read_register(regs.satp);
    if (satp == UINT64_MAX || !(satp >> 60)) {
        invalidate("unavailable or bare address space");
        return;
    }
    if (!s->bound) {
        uint8_t random_bytes[16];
        if (read_register(regs.gpr[2]) !=
                GUINT64_FROM_LE(s->request.initial_sp) ||
            !read_memory(GUINT64_FROM_LE(s->request.random_address),
                         random_bytes, 16) ||
            memcmp(random_bytes, s->request.random_bytes, 16)) {
            return;
        }
        s->bound = true;
        s->satp_root = address_space(satp);
        qemu_plugin_outs("appcov: target address space bound\n");
    }
    if (s->satp_root != address_space(satp) || !in_range) {
        return;
    }
    if (tb->cached_index != s->index || tb->cached_bias != actual_pc - bias) {
        tb->cached_index = s->index;
        tb->cached_bias = actual_pc - bias;
        for (size_t i = 0; i < tb->count; i++) {
            Insn *insn = &tb->insns[i];
            uint64_t pc = actual_pc + (insn->pc - tb->pc);
            insn->index = pc >= bias ? lookup(s->index, pc - bias) : SIZE_MAX;
            if (insn->index != SIZE_MAX) {
                struct appcov_instruction *rec =
                    &s->index->records[insn->index];
                if (rec->length != insn->size || rec->opcode != insn->opcode) {
                    invalidate("executed code differs from indexed ELF");
                    return;
                }
            }
        }
    }
    /*
     * Once an instruction (or both branch directions) is covered, skip its
     * expensive C callback. Recompute from this session, so cached TBs also
     * work after another exec/ASLR mapping or a new collection.
     */
    uint64_t *pending = qemu_plugin_scoreboard_find(tb->pending, cpu_index);
    bool complete = true;
    for (size_t i = 0; i < tb->count; i++) {
        Insn *in = &tb->insns[i];
        bool done = in->index == SIZE_MAX;
        if (!done) {
            done = test_bit(s->hits, in->index);
            if (is_conditional(in->opcode, in->size)) {
                done = test_bit(s->branches, in->index * 2) &&
                       test_bit(s->branches, in->index * 2 + 1);
            }
        }
        pending[i] = done;
        complete &= done;
    }
    /*
     * An immutable ET_EXEC with one executable PT_LOAD has one fixed main
     * text mapping. Once all indexed instructions and branch directions in
     * this physical TB are covered, revisits cannot add coverage. Do not
     * apply this to PIE/ASLR or ELF layouts with executable aliases. Every
     * PREPARE re-enables the TB, including cached TBs from earlier sessions.
     */
    if (complete && s->index->fast_fixed) {
        pending[tb->count] = 1;
    }
    qemu_plugin_u64_set(gate, cpu_index, 1);
}

static bool branch_direction(uint32_t op, size_t length, bool *conditional)
{
    uint64_t a = 0, b = 0;
    *conditional = false;
    if (length == 4 && (op & 0x7f) == 0x63) {
        unsigned kind = (op >> 12) & 7;
        if (kind == 2 || kind == 3) {
            return false;
        }
        *conditional = true;
        unsigned rs1 = (op >> 15) & 31, rs2 = (op >> 20) & 31;
        a = rs1 ? read_register(regs.gpr[rs1]) : 0;
        b = rs2 ? read_register(regs.gpr[rs2]) : 0;
        switch (kind) {
        case 0:
            return a == b;
        case 1:
            return a != b;
        case 4:
            return (int64_t)a < (int64_t)b;
        case 5:
            return (int64_t)a >= (int64_t)b;
        case 6:
            return a < b;
        case 7:
            return a >= b;
        }
    } else if (length == 2 && (op & 3) == 1 &&
               (op >> 13 == 6 || op >> 13 == 7)) {
        *conditional = true;
        a = read_register(regs.gpr[8 + ((op >> 7) & 7)]);
        return op >> 13 == 6 ? a == 0 : a != 0;
    }
    return false;
}

static void instruction_exec(unsigned int cpu_index, void *userdata)
{
    Insn *insn = userdata;
    if (!qemu_plugin_u64_get(gate, cpu_index) || insn->index == SIZE_MAX ||
        !session || session->error) {
        return;
    }
    set_bit(session->hits, insn->index);
    bool conditional;
    bool taken = branch_direction(insn->opcode, insn->size, &conditional);
    if (conditional) {
        set_bit(session->branches, insn->index * 2 + taken);
    }
}

static void translate(qemu_plugin_id_t id, struct qemu_plugin_tb *tb)
{
    /*
     * Standard RV64 Linux user VAs are in the lower half. Kernel translations
     * cannot be reused in U mode: RISC-V TB keys include privilege. Avoid
     * instrumenting high-half kernel TBs, especially the timer/IRQ paths.
     * Lower-half TBs still use runtime PC, privilege and SATP checks.
     */
    if (qemu_plugin_tb_vaddr(tb) >= USER_VA_LIMIT) {
        return;
    }
    size_t count = qemu_plugin_tb_n_insns(tb);
    Tb *data = g_malloc0(sizeof(*data) + count * sizeof(Insn));
    data->pc = qemu_plugin_tb_vaddr(tb);
    data->count = count;
    data->pending = qemu_plugin_scoreboard_new((count + 1) * sizeof(uint64_t));
    uint64_t *pending = qemu_plugin_scoreboard_find(data->pending, 0);
    for (size_t i = 0; i < count; i++) {
        pending[i] = 1;
    }
    pending[count] = !qemu_plugin_u64_get(enabled, 0);
    g_ptr_array_add(translations, data);
    qemu_plugin_register_vcpu_tb_exec_inline_per_vcpu(
        tb, QEMU_PLUGIN_INLINE_STORE_U64, gate, 0);
    qemu_plugin_register_vcpu_tb_exec_cond_cb(
        tb, tb_gate, QEMU_PLUGIN_CB_R_REGS, QEMU_PLUGIN_COND_EQ,
        (qemu_plugin_u64){data->pending, count * sizeof(uint64_t)}, 0, data);
    for (size_t i = 0; i < count; i++) {
        struct qemu_plugin_insn *insn = qemu_plugin_tb_get_insn(tb, i);
        Insn *record = &data->insns[i];
        record->tb = data;
        record->pc = qemu_plugin_insn_vaddr(insn);
        record->size = qemu_plugin_insn_size(insn);
        record->index = SIZE_MAX;
        uint32_t raw = 0;
        if (record->size <= 4) {
            qemu_plugin_insn_data(insn, &raw, record->size);
        }
        record->opcode = GUINT32_FROM_LE(raw);
        if (record->size == 4 && record->opcode == APPCOV_MARKER) {
            qemu_plugin_register_vcpu_insn_exec_cb(insn, marker,
                                                   QEMU_PLUGIN_CB_R_REGS, NULL);
        }
        qemu_plugin_register_vcpu_insn_exec_cond_cb(
            insn, instruction_exec, QEMU_PLUGIN_CB_R_REGS, QEMU_PLUGIN_COND_EQ,
            (qemu_plugin_u64){data->pending, i * sizeof(uint64_t)}, 0, record);
    }
}

static void vcpu_init(qemu_plugin_id_t id, unsigned int vcpu_index)
{
    if (vcpu_index) {
        qemu_plugin_outs("appcov: multiple vCPUs are unsupported\n");
        return;
    }
    regs.buffer = g_byte_array_new();
    g_autoptr(GArray) all = qemu_plugin_get_registers();
    static const char *abi[] = {
        "zero", "ra", "sp", "gp", "tp",  "t0",  "t1", "t2", "s0", "s1", "a0",
        "a1",   "a2", "a3", "a4", "a5",  "a6",  "a7", "s2", "s3", "s4", "s5",
        "s6",   "s7", "s8", "s9", "s10", "s11", "t3", "t4", "t5", "t6"};
    for (size_t i = 0; i < all->len; i++) {
        qemu_plugin_reg_descriptor *r =
            &g_array_index(all, qemu_plugin_reg_descriptor, i);
        if (!strcmp(r->name, "pc")) {
            regs.pc = r->handle;
        }
        if (!strcmp(r->name, "priv")) {
            regs.priv = r->handle;
        }
        if (!strcmp(r->name, "satp")) {
            regs.satp = r->handle;
        }
        for (size_t j = 0; j < 32; j++) {
            g_autofree char *numeric = g_strdup_printf("x%zu", j);
            if (!strcmp(r->name, abi[j]) || !strcmp(r->name, numeric) ||
                (j == 8 && !strcmp(r->name, "fp"))) {
                regs.gpr[j] = r->handle;
            }
        }
    }
    registers_ready = regs.pc && regs.satp && regs.priv;
    for (size_t i = 1; i < 32; i++) {
        registers_ready = registers_ready && regs.gpr[i];
    }
    if (!registers_ready) {
        qemu_plugin_outs("appcov: required RV64 registers unavailable\n");
    }
}

static Index *load_index(const char *directory)
{
    g_autofree char *ini = g_build_filename(directory, "runtime.ini", NULL);
    g_autofree char *bin =
        g_build_filename(directory, "instructions.bin", NULL);
    g_autoptr(GKeyFile) file = g_key_file_new();
    GError *error = NULL;
    g_autofree char *expected = NULL, *type = NULL, *actual = NULL;
    if (!g_key_file_load_from_file(file, ini, 0, &error)) {
        goto failed;
    }
    if (g_key_file_get_integer(file, "index", "version", NULL) !=
        APPCOV_VERSION) {
        return NULL;
    }
    Index *index = g_new0(Index, 1);
    index->elf_hash = g_key_file_get_string(file, "index", "elf_sha256", NULL);
    index->id = g_key_file_get_string(file, "index", "index_id", NULL);
    expected = g_key_file_get_string(file, "index", "binary_sha256", NULL);
    type = g_key_file_get_string(file, "index", "elf_type", NULL);
    gsize length;
    char *contents;
    if (!index->elf_hash || strlen(index->elf_hash) != 64 || !index->id ||
        strlen(index->id) != 64 || !expected ||
        !g_file_get_contents(bin, &contents, &length, &error)) {
        g_free(index);
        goto failed;
    }
    actual = g_compute_checksum_for_data(G_CHECKSUM_SHA256, (guint8 *)contents,
                                         length);
    index->count = length / sizeof(*index->records);
    if (strcmp(actual, expected) || length % sizeof(*index->records) ||
        !index->count ||
        index->count !=
            g_key_file_get_uint64(file, "index", "instruction_count", NULL)) {
        g_free(contents);
        g_free(index);
        return NULL;
    }
    index->records = (void *)contents;
    if (g_strcmp0(type, "ET_EXEC") && g_strcmp0(type, "ET_DYN")) {
        g_free(contents);
        g_free(index);
        return NULL;
    }
    index->fixed = !g_strcmp0(type, "ET_EXEC");
    index->fast_fixed =
        index->fixed &&
        g_key_file_get_boolean(file, "index", "single_exec_segment", NULL);
    for (size_t i = 0; i < index->count; i++) {
        struct appcov_instruction *r = &index->records[i];
        r->address = GUINT64_FROM_LE(r->address);
        r->opcode = GUINT32_FROM_LE(r->opcode);
        if (r->address >= USER_VA_LIMIT ||
            (i && r->address <= index->records[i - 1].address) ||
            (r->length != 2 && r->length != 4)) {
            g_free(contents);
            g_free(index);
            return NULL;
        }
    }
    index->low = index->records[0].address;
    index->high = index->records[index->count - 1].address +
                  index->records[index->count - 1].length;
    if (index->high > USER_VA_LIMIT || index->low >= USER_VA_LIMIT) {
        g_free(contents);
        g_free(index);
        return NULL;
    }
    return index;
failed:
    if (error) {
        qemu_plugin_outs(error->message);
        g_error_free(error);
    }
    return NULL;
}

static void clear_translations(qemu_plugin_id_t id)
{
    /* Global TB flush guarantees no generated code still refers to these. */
    if (session) {
        session->tb_flushes++;
    }
    if (verbose) {
        qemu_plugin_outs(
            "appcov: clearing translation metadata after TB flush\n");
    }
    for (size_t i = 0; i < translations->len; i++) {
        Tb *tb = g_ptr_array_index(translations, i);
        qemu_plugin_scoreboard_free(tb->pending);
    }
    g_ptr_array_set_size(translations, 0);
}

static void plugin_exit(qemu_plugin_id_t id, void *userdata)
{
    if (session) {
        invalidate("QEMU exited before FINISH");
        save_result("incomplete");
        free_session();
    }
    for (size_t i = 0; i < indexes->len; i++) {
        Index *index = g_ptr_array_index(indexes, i);
        g_free(index->elf_hash);
        g_free(index->id);
        g_free(index->records);
        g_free(index);
    }
    g_ptr_array_free(indexes, true);
    clear_translations(id);
    g_ptr_array_free(translations, true);
    if (regs.buffer) {
        g_byte_array_unref(regs.buffer);
    }
    qemu_plugin_scoreboard_free(scoreboard);
    g_free(output_dir);
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id,
                                           const qemu_info_t *info, int argc,
                                           char **argv)
{
    if (!info->system_emulation || strcmp(info->target_name, "riscv64") ||
        info->system.max_vcpus != 1) {
        fprintf(stderr,
                "appcov requires RV64 system TCG and exactly one vCPU\n");
        return -1;
    }
    indexes = g_ptr_array_new();
    translations = g_ptr_array_new_with_free_func(g_free);
    for (int i = 0; i < argc; i++) {
        if (g_str_has_prefix(argv[i], "index=")) {
            Index *index = load_index(argv[i] + 6);
            if (!index) {
                fprintf(stderr, "appcov: invalid index %s\n", argv[i] + 6);
                return -1;
            }
            g_ptr_array_add(indexes, index);
        } else if (g_str_has_prefix(argv[i], "verbose=")) {
            if (!qemu_plugin_bool_parse("verbose", argv[i] + 8, &verbose)) {
                return -1;
            }
        } else if (g_str_has_prefix(argv[i], "out-dir=")) {
            g_free(output_dir);
            output_dir = g_strdup(argv[i] + 8);
        } else {
            fprintf(stderr, "appcov: unknown option %s\n", argv[i]);
            return -1;
        }
    }
    if (!indexes->len || !output_dir ||
        g_mkdir_with_parents(output_dir, 0755)) {
        fprintf(stderr,
                "usage: libappcov.so,index=DIR[,index=DIR],out-dir=DIR\n");
        return -1;
    }
    scoreboard = qemu_plugin_scoreboard_new(sizeof(Gates));
    enabled = qemu_plugin_scoreboard_u64(scoreboard);
    gate = qemu_plugin_scoreboard_u64_in_struct(scoreboard, Gates, gate);
    qemu_plugin_register_vcpu_init_cb(id, vcpu_init);
    qemu_plugin_register_vcpu_tb_trans_cb(id, translate);
    qemu_plugin_register_flush_cb(id, clear_translations);
    qemu_plugin_register_atexit_cb(id, plugin_exit, NULL);
    return 0;
}
