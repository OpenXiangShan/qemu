#include <qemu-plugin.h>
#include <assert.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <zlib.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;

#define NEMU_TRAP_INSN 0x0000006b
#define NEMU_TRAP_MASK 0xfff07fff
#define NOTIFY_PROFILER 0x101

typedef enum ProfilingState {
    PROFILING_WAITING,
    PROFILING_STARTING,
    PROFILING_ACTIVE,
} ProfilingState;

/* Translation threads intern PC pairs. Only hart 0 writes id and count. */
typedef struct {
    uint64_t first;
    uint64_t second;
    unsigned int id;
    uint64_t count;
} Block;

typedef struct {
    Block *pending;
    uint64_t before;
    uint64_t origin;
    _Atomic uint64_t prefix;
    uint64_t start; /* Owned by the BBV writer. */
} Hart;

static qemu_plugin_id_t plugin_id;
static ProfilingState state;
static unsigned int next_id = 1;
static GPtrArray *active_blocks;
static uint64_t interval, row, begin0;
static char *target;
static unsigned int n_harts;
static Hart *harts;
static struct qemu_plugin_register *a0;
static GMutex blocks_lock;
static GHashTable *blocks;
static gzFile bbv_file;
static FILE *meta_file;

static void profiling_exit(void *userdata);

static guint hash_pair(gconstpointer key)
{
    const Block *p = key;

    return p->first ^ (p->second << 1);
}

static gboolean compare_pair(gconstpointer a, gconstpointer b)
{
    const Block *p1 = a;
    const Block *p2 = b;

    return p1->first == p2->first && p1->second == p2->second;
}

static void init_bbv_file(void)
{
    g_autofree char *path = g_build_filename(target, "simpoint_bbv.gz", NULL);
    g_autofree char *meta = g_build_filename(target, "simpoint_bbv_meta.tsv",
                                            NULL);

    if (g_mkdir_with_parents(target, 0775) != 0) {
        g_error("profilingv2: cannot create directory %s", target);
    }
    bbv_file = gzopen(path, "w");
    meta_file = fopen(meta, "w");
    if (!bbv_file || !meta_file) {
        g_error("profilingv2: cannot create BBV files in %s", target);
    }
    printf("SimPoint bbv path %s\n", path);
    fprintf(meta_file, "row\tinterval\tharts");
    for (unsigned int i = 0; i < n_harts; i++) {
        fprintf(meta_file, "\tstart%u\tend%u\tsum%u", i, i, i);
    }
    fprintf(meta_file, "\tactive\n");
}

static gint compare_id(gconstpointer a, gconstpointer b)
{
    const Block *x = *(Block *const *)a;
    const Block *y = *(Block *const *)b;

    return (x->id > y->id) - (x->id < y->id);
}

static void output_bbv_vector(void)
{
    g_autofree char *active = g_new(char, n_harts + 1);

    fprintf(meta_file, "%" PRIu64 "\t%" PRIu64 "\t%u", row++, interval,
            n_harts);
    for (unsigned int i = 0; i < n_harts; i++) {
        Hart *h = &harts[i];
        uint64_t end = atomic_load_explicit(&h->prefix, memory_order_relaxed);

        fprintf(meta_file, "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64,
                h->start, end, end - h->start);
        active[i] = end == h->start ? '0' : '1';
        h->start = end;
    }
    active[n_harts] = 0;
    fprintf(meta_file, "\t%s\n", active);

    g_ptr_array_sort(active_blocks, compare_id);
    gzputc(bbv_file, 'T');
    for (unsigned int i = 0; i < active_blocks->len; i++) {
        Block *block = g_ptr_array_index(active_blocks, i);

        if (gzprintf(bbv_file, ":%u:%" PRIu64 " ", block->id,
                     block->count) <= 0) {
            g_error("profilingv2: cannot write BBV feature");
        }
        block->count = 0;
    }
    g_ptr_array_set_size(active_blocks, 0);
    if (gzputc(bbv_file, '\n') < 0 || ferror(meta_file)) {
        g_error("profilingv2: cannot finish BBV row");
    }
}

/*
 * At the next TB boundary the target has corrected its counter for faults
 * and re-execution. Peers publish just that prefix, without waiting for
 * hart 0 or touching the BBV. In-flight work falls in the next window.
 */
static uint64_t settle_tb(unsigned int cpu, Block *next)
{
    Hart *h = &harts[cpu];
    Block *block = h->pending;
    uint64_t now = qemu_plugin_riscv_insns(cpu);

    if (!h->before) {
        h->origin = cpu == 0 ? begin0 : now;
        if (cpu == 0) {
            h->start = now - begin0;
        }
    } else if (cpu == 0 && block && now != h->before) {
        g_assert(now > h->before);
        if (!block->id) {
            block->id = next_id++;
        }
        if (!block->count) {
            g_ptr_array_add(active_blocks, block);
        }
        block->count += now - h->before;
    }
    h->pending = next;
    h->before = now;
    atomic_store_explicit(&h->prefix, now - h->origin, memory_order_relaxed);
    return now - h->origin;
}

static void vcpu_tb_exec(unsigned int cpu, void *userdata)
{
    uint64_t prefix = settle_tb(cpu, userdata);

    /* Carry overshoot into the next interval without splitting TBs. */
    if (cpu == 0 && active_blocks->len && prefix >= (row + 1) * interval) {
        output_bbv_vector();
    }
}

static void settle_final_tb(unsigned int cpu, void *userdata)
{
    if (harts[cpu].pending) {
        settle_tb(cpu, NULL);
    }
}

static void vcpu_tb_trans(struct qemu_plugin_tb *tb, void *userdata)
{
    size_t last = qemu_plugin_tb_n_insns(tb) - 1;
    Block key = {
        .first = qemu_plugin_tb_vaddr(tb),
        .second = qemu_plugin_insn_vaddr(qemu_plugin_tb_get_insn(tb, last)),
    };
    Block *block;

    g_mutex_lock(&blocks_lock);
    block = g_hash_table_lookup(blocks, &key);
    if (!block) {
        block = g_new(Block, 1);
        *block = key;
        g_hash_table_add(blocks, block);
    }
    g_mutex_unlock(&blocks_lock);
    qemu_plugin_register_vcpu_tb_exec_cb(tb, vcpu_tb_exec,
                                         QEMU_PLUGIN_CB_R_REGS, block);
}

static void enable_profiling(void *userdata)
{
    init_bbv_file();
    blocks = g_hash_table_new_full(hash_pair, compare_pair, g_free, NULL);
    harts = g_new0(Hart, n_harts);
    active_blocks = g_ptr_array_new();
    state = PROFILING_ACTIVE;
    qemu_plugin_register_vcpu_tb_trans_cb(plugin_id, vcpu_tb_trans, NULL);
    qemu_plugin_register_vcpu_idle_cb(plugin_id, settle_final_tb, NULL);
    qemu_plugin_register_atexit_cb(plugin_id, profiling_exit, NULL);
    printf("PLUGIN: workload loaded, profiling enabled\n");
}

static void vcpu_init(unsigned int vcpu_index, void *userdata)
{
    g_autoptr(GArray) registers = NULL;

    if (vcpu_index != 0) {
        return;
    }
    registers = qemu_plugin_get_registers();
    for (size_t i = 0; i < registers->len; i++) {
        qemu_plugin_reg_descriptor *reg = &g_array_index(
            registers, qemu_plugin_reg_descriptor, i);

        if (g_strcmp0(reg->name, "a0") == 0) {
            a0 = reg->handle;
            return;
        }
    }

    g_error("profilingv2: RISC-V register a0 is unavailable");
}

static void nemu_trap_check(unsigned int vcpu_index, void *userdata)
{
    g_autoptr(GByteArray) value = NULL;
    uint64_t marker = 0;

    if (vcpu_index != 0 || state != PROFILING_WAITING) {
        return;
    }
    value = g_byte_array_new();
    if (!qemu_plugin_read_register(a0, value) || value->len > sizeof(marker)) {
        g_error("profilingv2: cannot read RISC-V a0 marker code");
    }
    for (size_t i = 0; i < value->len; i++) {
        marker |= (uint64_t)value->data[i] << (i * 8);
    }
    if (marker == NOTIFY_PROFILER) {
        /* The checkpoint helper records BEGIN after executing the trap. */
        begin0 = qemu_plugin_riscv_insns(0) + 1;
        state = PROFILING_STARTING;
        qemu_plugin_reset(plugin_id, enable_profiling, NULL);
    }
}

static void waiting_vcpu_tb_trans(struct qemu_plugin_tb *tb, void *userdata)
{
    size_t tb_instrs = qemu_plugin_tb_n_insns(tb);

    for (size_t i = 0; i < tb_instrs; i++) {
        struct qemu_plugin_insn *insn = qemu_plugin_tb_get_insn(tb, i);
        uint32_t data = 0;

        uint32_t size = qemu_plugin_insn_data(insn, &data, sizeof(uint32_t));
        assert(size == sizeof(uint32_t) || size == sizeof(uint16_t));
        if (size == sizeof(uint32_t) &&
            (data & NEMU_TRAP_MASK) == NEMU_TRAP_INSN) {
            qemu_plugin_register_vcpu_insn_exec_cb(insn, nemu_trap_check,
                                                   QEMU_PLUGIN_CB_R_REGS, NULL);
        }
    }
}

static void profiling_exit(void *userdata)
{
    if (state == PROFILING_ACTIVE) {
        for (unsigned int i = 0; i < n_harts; i++) {
            settle_final_tb(i, NULL);
            /* Peer prefixes start at the first instrumented TB, not BEGIN. */
            fprintf(stderr, "profilingv2: hart %u origin=%" PRIu64
                    " last=%" PRIu64 "\n", i, harts[i].origin, harts[i].before);
        }
        if (active_blocks->len) {
            output_bbv_vector();
        }
        if (gzclose(bbv_file) != Z_OK || fclose(meta_file)) {
            g_error("profilingv2: error closing BBV output");
        }
        fprintf(stderr,
                "SimPoint profiling exit, total guest instructions = %" PRIu64
                ", total profiling instrs = %" PRIu64 "\n",
                harts[0].start, harts[0].start);
        g_ptr_array_free(active_blocks, true);
        g_free(harts);
        g_hash_table_destroy(blocks);
        g_mutex_clear(&blocks_lock);
    } else {
        fprintf(stderr, "profilingv2: profiling never started; "
                "no BBV produced\n");
    }
    g_free(target);
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id,
                                           const qemu_info_t *info, int argc,
                                           char **argv)
{
    plugin_id = id;

    if (!info->system_emulation ||
        !g_str_has_prefix(info->target_name, "riscv")) {
        return -1;
    }

    for (int i = 0; i < argc; i++) {
        g_auto(GStrv) tokens = g_strsplit(argv[i], "=", 2);
        const char *value = tokens[1];

        if (!value || !*value) {
            return -1;
        }
        if (g_str_equal(tokens[0], "workload")) {
            continue;
        } else if (g_str_equal(tokens[0], "intervals")) {
            if (!g_ascii_string_to_unsigned(value, 10, 1, G_MAXUINT64,
                                            &interval, NULL)) {
                return -1;
            }
        } else if (g_str_equal(tokens[0], "target")) {
            g_free(target);
            target = g_strdup(value);
        } else {
            fprintf(stderr, "profilingv2: invalid argument %s\n", argv[i]);
            return -1;
        }
    }
    if (!target || !interval) {
        fprintf(stderr, "profilingv2: target and intervals are required\n");
        return -1;
    }
    n_harts = info->system.max_vcpus;
    qemu_plugin_register_vcpu_init_cb(id, vcpu_init, NULL);
    qemu_plugin_register_vcpu_tb_trans_cb(id, waiting_vcpu_tb_trans, NULL);
    qemu_plugin_register_atexit_cb(id, profiling_exit, NULL);
    return 0;
}
