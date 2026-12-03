#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/crc32c.h"
#include "qemu/cutils.h"
#include "qemu/error-report.h"
#include "qemu/main-loop.h"
#include "qemu/atomic.h"
#include "hw/riscv/xiangshan_kmh.h"
#include "third_party/kmh-portable-restore/native-abi.h"
#include "third_party/kmh-portable-restore/xiangshan-native-resources.inc"
#ifdef CONFIG_MY_VIRTIO
#include "hw/misc/my_virtio.h"
#endif
#include "hw/intc/riscv_aplic.h"
#include "hw/intc/riscv_imsic.h"
#include "hw/intc/riscv_aclint.h"
#include "system/memory.h"
#include "exec/cpu-common.h"
#include "exec/cputlb.h"
#include "hw/core/cpu.h"
#include "system/cpus.h"
#include "system/kvm.h"
#include "system/runstate.h"
#include "system/reset.h"
#include "target/riscv/cpu.h"
#include "target/riscv/cpu_bits.h"
#include "target/riscv/internals.h"
#include "zstd.h"
#include "qobject/qdict.h"
#include "qobject/qlist.h"
#include "qobject/qjson.h"
#ifdef CONFIG_LINUX
#include <linux/fs.h>
#include <sys/ioctl.h>
#endif

#define KMH_DRAM_BASE              UINT64_C(0x80000000)
#define KMH_CPU_RESERVE_SIZE       (64 * MiB)
#define KMH_CPU_STATE_SIZE         UINT64_C(0x00100000)
#define KMH_STUB_BASE              KMH_NATIVE_WORK
#define KMH_DEVICE_STATE_BASE      UINT64_C(0x92000000)
#define KMH_DEVICE_STATE_SIZE      UINT64_C(0x00400000)
#define KMH_CPT_MAGIC              UINT64_C(0x31545043484d4b58)
#define KMH_CPT_VERSION            3U
#define KMH_CPT_PLATFORM           UINT32_C(0x33564d4b)
#define KMH_CPT_HEADER_SIZE        KMH_NATIVE_HEADER_SIZE
#define KMH_CPT_ENTRY_SIZE         32U
#define KMH_CPT_SECTION_VIRTIO_BLK 2U
#define KMH_CPT_SECTION_BLK_IMAGE  3U
#define CPU_MAGIC_OFF              0xECDB0U
#define CPU_PC_OFF                 0xECDB8U
#define CPU_MODE_OFF               0xECDC0U
#define CPU_MTIME_OFF              0xECDC8U
#define CPU_MTIMECMP_OFF           0xECDD0U
#define CPU_MISC_OFF               0xECDE0U
#define CPU_GPR_OFF                0xEDDE0U
#define CPU_FPR_OFF                0xEDEE8U
#define CPU_CSR_OFF                0xEDFF0U
#define CPU_CSR_RESERVED_OFF       0xF5FF8U
#define CPU_VECTOR_OFF             0xFDFF8U
#define CPU_MAGIC                  UINT64_C(0xbeef)
#define KMH_MTIMECMP_ADDR          UINT64_C(0x38004000)
#define KMH_MTIME_ADDR             UINT64_C(0x3800bff8)
#define APLIC_STATE_PENDING        (1U << 0)
#define IMSIC_STATE_PENDING        (1U << 0)
#define KMH_CPT_QUERY_STATUS_COOKIE UINT64_C(0x585343505451)
#define KMH_CPT_MARKER_STATUS_COOKIE UINT64_C(0x585343505453)
#define KMH_CPT_MARKER_STATUS_ABI   1U
#define KMH_CPT_QUERY_STATUS_ABI    2U

enum {
    KMH_CPT_COMMITTED = 1,
    KMH_CPT_BUSY = 2,
    KMH_CPT_FAILED = 3,
};

#ifndef QEMU_ALIGN_PTR_UP
#define QEMU_ALIGN_PTR_UP(p, a) ((typeof(p))QEMU_ALIGN_UP((uintptr_t)(p), (a)))
#endif

typedef struct KmhCheckpointState {
    XiangshanKmhState *machine;
    char *restore_path;
    char *save_path;
    VMChangeStateEntry *vmstate_handler;
    bool restore_pending;
    bool restored;
    bool save_pending;
    bool save_bh_scheduled;
    bool saving;
    bool interval_enabled;
    unsigned save_result;
    uint64_t save_sequence;
    bool save_busy;
    RISCVCPU *marker_status_cpu;
    uint64_t marker_status_hart;
    int require_virt_hart;
    uint32_t native_pending_mask;
    RISCVCPU *cpu;
    DeviceState *mtimer;
    DeviceState *aplic[8];
    DeviceState *imsic[128];
    SerialMM *uart[4];
    unsigned int num_uart;
    unsigned int num_aplic;
    unsigned int num_imsic;
    uint64_t active_hart_mask;
    unsigned int active_hart_count;
    unsigned int trigger_hartid;
    uint64_t cpu_state_base;
} KmhCheckpointState;

static KmhCheckpointState kmh_cpt;

static void kmh_marker_reply(unsigned result, uint64_t sequence)
{
    RISCVCPU *cpu = kmh_cpt.marker_status_cpu;
    uint64_t hart = kmh_cpt.marker_status_hart;

    if (!cpu) {
        return;
    }
    /* Reply on the triggering hart, even if another hart is selected for V=1. */
    cpu->env.gpr[12] = result;
    cpu->env.gpr[13] = sequence;
    cpu->env.gpr[14] = hart < kmh_cpt.active_hart_count ?
        RISCV_CPU(cpu_by_arch_id(hart))->env.profiling_insns : 0;
    cpu->env.gpr[15] = KMH_CPT_MARKER_STATUS_ABI;
}

static uint32_t get_le32(const uint8_t *p)
{
    uint32_t v = 0;
    for (unsigned int i = 0; i < 4; i++) v |= (uint32_t)p[i] << (i * 8);
    return v;
}

static uint64_t get_le64(const uint8_t *p)
{
    uint64_t v = 0;
    for (unsigned int i = 0; i < 8; i++) v |= (uint64_t)p[i] << (i * 8);
    return v;
}

static void put_le32(uint8_t *p, uint32_t v)
{
    for (unsigned int i = 0; i < 4; i++) p[i] = v >> (i * 8);
}

static void put_le64(uint8_t *p, uint64_t v)
{
    for (unsigned int i = 0; i < 8; i++) p[i] = v >> (i * 8);
}

static uint32_t kmh_crc32c(const uint8_t *bot, size_t len)
{
    uint32_t crc = 0;
    while (len) {
        unsigned int n = MIN(len, UINT_MAX);
        crc = crc32c(crc, bot, n) ^ UINT32_MAX;
        bot += n;
        len -= n;
    }
    return crc ^ UINT32_MAX;
}

static uint8_t *kmh_ram_ptr(XiangshanKmhState *s, uint64_t pa, size_t len,
                            Error **errp)
{
    MachineState *ms = MACHINE(s);
    if (pa < KMH_DRAM_BASE || pa - KMH_DRAM_BASE > ms->ram_size ||
        len > ms->ram_size - (pa - KMH_DRAM_BASE)) {
        error_setg(errp, "checkpoint reserved range is outside guest DRAM");
        return NULL;
    }
    return memory_region_get_ram_ptr(ms->ram) + pa - KMH_DRAM_BASE;
}

static bool kmh_cpu_save_one(XiangshanKmhState *s, RISCVCPU *cpu,
                             uint64_t mtime, Error **errp)
{
    MachineState *ms = MACHINE(s);
    CPURISCVState *env;
    uint8_t *p;
    uint64_t mstatus, mepc, val;
    unsigned hart = cpu->env.mhartid;
    uint8_t mtimecmp[8];
    env = &cpu->env;
    if (env->priv > PRV_S) {
        kmh_cpt.save_busy = true;
        error_setg(errp, "native v3 checkpoint requires U/S "
                   "mode on hart %u", hart);
        return false;
    }
    if (cpu->cfg.vlenb != 16) {
        error_setg(errp, "portable Xiangshan checkpoint v3 requires "
                   "VLEN=128 on hart %u", hart);
        return false;
    }
    p = kmh_ram_ptr(s, kmh_cpt.cpu_state_base + hart * KMH_CPU_STATE_SIZE,
                   KMH_CPU_STATE_SIZE, errp);
    if (!p) return false;
    memset(p, 0, KMH_CPU_STATE_SIZE);
    for (unsigned int i = 0; i < 32; i++) {
        put_le64(p + CPU_GPR_OFF + i * 8, env->gpr[i]);
        put_le64(p + CPU_FPR_OFF + i * 8, env->fpr[i]);
    }
    /* QEMU keeps the active VS bank in the S fields. Normalize to the
     * architectural M/V=0 view without changing the running CPU on continue.
     * CSR debug reads also require M privilege for H and masked stateen CSRs.
     */
    g_autofree CPURISCVState *live = g_memdup2(env, sizeof(*env));
    if (env->virt_enabled) {
        riscv_cpu_swap_hypervisor_regs(env);
    }
    env->virt_enabled = false;
    env->priv = PRV_M;
    for (unsigned int i = 0; i < CSR_TABLE_SIZE; i++) {
        val = 0;
        if (csr_ops[i].predicate &&
            riscv_csrrw_debug(env, i, &val, 0, 0) == RISCV_EXCP_NONE) {
            put_le64(p + CPU_CSR_OFF + i * 8, val);
            p[CPU_MISC_OFF + 64 + i / 8] |= 1U << (i % 8);
        }
    }
    memcpy(p + CPU_VECTOR_OFF, env->vreg, 32 * cpu->cfg.vlenb);
    mstatus = env->mstatus;
    mepc = live->pc;
    /* Save injection state only. Timers, IMSIC and external lines recreate
     * their pending bits; never turn those derived bits into software IRQs.
     */
    put_le64(p + CPU_CSR_OFF + CSR_MIP * 8,
             (env->mip & ~(MIP_MEIP | MIP_SEIP | MIP_MTIP | MIP_MSIP |
                           MIP_SGEIP)) | (env->software_seip ? MIP_SEIP : 0));
    if (live->priv != PRV_M) {
        mstatus = set_field(mstatus, MSTATUS_MPIE,
                            get_field(mstatus, MSTATUS_MIE));
        mstatus = set_field(mstatus, MSTATUS_MIE, 0);
        mstatus = set_field(mstatus, MSTATUS_MPP, live->priv);
        mstatus = set_field(mstatus, MSTATUS_MPV, live->virt_enabled);
    }
    put_le64(p + CPU_CSR_OFF + CSR_MSTATUS * 8, mstatus);
    put_le64(p + CPU_CSR_OFF + CSR_MEPC * 8, mepc);
    cpu_physical_memory_read(KMH_MTIMECMP_ADDR + hart * 8,
                             mtimecmp, sizeof(mtimecmp));
    put_le64(p + CPU_MAGIC_OFF, CPU_MAGIC);
    put_le64(p + CPU_PC_OFF, env->pc);
    put_le64(p + CPU_MODE_OFF, live->priv);
    put_le64(p + CPU_MTIME_OFF, mtime);
    memcpy(p + CPU_MTIMECMP_OFF, mtimecmp, sizeof(mtimecmp));
    put_le32(p + CPU_MISC_OFF, KMH_XS_CPU_ABI);
    put_le32(p + CPU_MISC_OFF + 4, cpu->cfg.vlenb);
    put_le64(p + CPU_MISC_OFF + 8, env->mstatus);
    put_le64(p + CPU_MISC_OFF + 16, env->mepc);
    cpu_physical_memory_read(0x38000000 + hart * 4, p + CPU_MISC_OFF + 24, 4);
    put_le64(p + CPU_MISC_OFF + 32, env->profiling_insns);
    put_le64(p + CPU_MISC_OFF + 40, hart);
    put_le32(p + CPU_MISC_OFF + KMH_CPU_SAVED_VIRT, live->virt_enabled);
    put_le32(p + CPU_MISC_OFF + KMH_CPU_GUEST_FILES, env->geilen);
    put_le64(p + CPU_CSR_RESERVED_OFF, ms->smp.cpus);
    memcpy(env, live, sizeof(*env));
    return true;
}

static bool kmh_cpu_save(XiangshanKmhState *s, Error **errp)
{
    uint8_t clock[8];

    /* The caller has stopped every vCPU. Sample the shared clock once. */
    cpu_physical_memory_read(KMH_MTIME_ADDR, clock, sizeof(clock));
    for (unsigned hart = 0; hart < kmh_cpt.active_hart_count; hart++) {
        RISCVCPU *cpu = RISCV_CPU(cpu_by_arch_id(hart));

        if (!cpu || cpu->env.mhartid != hart || CPU(cpu)->start_powered_off) {
            error_setg(errp, "checkpoint requires running contiguous harts "
                       "(hart %u)", hart);
            return false;
        }
        if (!kmh_cpu_save_one(s, cpu, get_le64(clock), errp)) {
            return false;
        }
    }
    return true;
}

static bool kmh_aia_quiet(XiangshanKmhState *s)
{
    DeviceState *aplic_devs[] = { s->soc.aplic_m, s->soc.aplic_s };
    for (unsigned int d = 0; d < ARRAY_SIZE(aplic_devs); d++) {
        RISCVAPLICState *a = aplic_devs[d] ? RISCV_APLIC(aplic_devs[d]) : NULL;
        if (!a) continue;
        for (unsigned int i = 1; i < a->num_irqs; i++) {
            if (a->state[i] & APLIC_STATE_PENDING) return false;
        }
    }
    for (unsigned int h = 0; h < MACHINE(s)->smp.cpus; h++) {
        DeviceState *imsic_devs[] = { s->soc.imsic_m[h], s->soc.imsic_s[h] };
        for (unsigned int d = 0; d < ARRAY_SIZE(imsic_devs); d++) {
            RISCVIMSICState *i = imsic_devs[d] ? RISCV_IMSIC(imsic_devs[d]) : NULL;
            if (!i) continue;
            for (unsigned int n = 1; n < i->num_eistate; n++) {
                if (i->eistate[n] & IMSIC_STATE_PENDING) return false;
            }
        }
    }
    return true;
}

static void put_entry(uint8_t *e, uint32_t type, uint64_t off,
                      uint64_t len, uint32_t crc)
{
    put_le32(e, type);
    put_le32(e + 4, 0);
    put_le64(e + 8, off);
    put_le64(e + 16, len);
    put_le32(e + 24, crc);
}

#include "xiangshan_kmh_checkpoint_native.c.inc"

static bool kmh_prepare_directory(XiangshanKmhState *s, Error **errp)
{
    MachineState *ms = MACHINE(s);
    uint8_t *dir, *entry, *p;
    size_t native_len;
    unsigned int sections = 1;
#ifdef CONFIG_MY_VIRTIO
    size_t virtio_len;
    uint64_t disk_size;
    uint8_t sha[32];

    if (s->my_virtio_blk) {
        sections = 3;
    }
#endif
    dir = kmh_ram_ptr(s, KMH_DEVICE_STATE_BASE, KMH_DEVICE_STATE_SIZE, errp);
    if (!dir) return false;
    memset(dir, 0, KMH_DEVICE_STATE_SIZE);
    g_autoptr(GByteArray) ops = g_byte_array_new();
    if (!kmh_native_program(s, ops, errp)) return false;
    native_len = KMH_NATIVE_OPS_OFFSET + ops->len + KMH_NATIVE_SEGMENT_SIZE;
#ifdef CONFIG_MY_VIRTIO
    virtio_len = s->my_virtio_blk ? my_virtio_blk_checkpoint_size() : 0;
#endif
    p = QEMU_ALIGN_PTR_UP(dir + KMH_CPT_HEADER_SIZE + sections * KMH_CPT_ENTRY_SIZE, 64);
    entry = dir + KMH_CPT_HEADER_SIZE;
    kmh_native_encode(s, dir, p, ops);
    put_entry(entry, KMH_NATIVE_SECTION, p - dir, native_len, kmh_crc32c(p, native_len));
    entry += KMH_CPT_ENTRY_SIZE;
    p = QEMU_ALIGN_PTR_UP(p + native_len, 64);
#ifdef CONFIG_MY_VIRTIO
    if (s->my_virtio_blk) {
        int ret = my_virtio_blk_checkpoint_save(p, virtio_len);
        if (ret) {
            error_setg(errp, "my-virtio-blk portable export failed: %d", ret);
            return false;
        }
        put_entry(entry, KMH_CPT_SECTION_VIRTIO_BLK, p - dir, virtio_len,
                  kmh_crc32c(p, virtio_len));
        entry += KMH_CPT_ENTRY_SIZE;
        p = QEMU_ALIGN_PTR_UP(p + virtio_len, 64);
        if (my_virtio_blk_checkpoint_backing(&disk_size, sha)) {
            error_setg(errp, "failed to identify my-virtio-blk backing image");
            return false;
        }
        put_le32(p, 0x31474d49U);
        put_le32(p + 4, 1);
        put_le64(p + 8, disk_size);
        memcpy(p + 16, sha, sizeof(sha));
        put_entry(entry, KMH_CPT_SECTION_BLK_IMAGE, p - dir, 48, kmh_crc32c(p, 48));
        p += 48;
    }
#endif
    if (p > dir + KMH_DEVICE_STATE_SIZE) {
        error_setg(errp, "portable device directory overflow");
        return false;
    }
    put_le64(dir, KMH_CPT_MAGIC);
    put_le32(dir + 8, KMH_CPT_VERSION);
    put_le32(dir + 12, KMH_CPT_HEADER_SIZE);
    put_le32(dir + 16, KMH_CPT_PLATFORM);
    put_le32(dir + 20, ms->smp.cpus);
    put_le32(dir + 24, sections);
    put_le32(dir + 28, p - dir);
    put_le64(dir + 32, ms->ram_size);
    put_le64(dir + 40, RISCV_CPU(cpu_by_arch_id(0))->env.profiling_insns);
    put_le32(dir + 48, 0);
    put_le32(dir + 48, kmh_crc32c(dir, p - dir));
    return true;
}

static bool kmh_validate_directory(XiangshanKmhState *s, uint8_t **out,
                                   Error **errp)
{
    MachineState *ms = MACHINE(s);
    uint8_t *dir = kmh_ram_ptr(s, KMH_DEVICE_STATE_BASE, KMH_DEVICE_STATE_SIZE, errp);
    uint32_t total, expected, stored;
    unsigned int sections = 1;
#ifdef CONFIG_MY_VIRTIO
    if (s->my_virtio_blk) {
        sections = 3;
    }
#endif
    if (!dir) return false;
    if (get_le64(dir) != KMH_CPT_MAGIC || get_le32(dir + 8) != KMH_CPT_VERSION ||
        get_le32(dir + 12) != KMH_CPT_HEADER_SIZE ||
        get_le32(dir + 16) != KMH_CPT_PLATFORM ||
        get_le32(dir + 20) != ms->smp.cpus || get_le64(dir + 32) != ms->ram_size) {
        error_setg(errp, "checkpoint topology/RAM mismatch or invalid "
                   "portable Xiangshan v3 DRAM image");
        return false;
    }
    total = get_le32(dir + 28);
    if (total < KMH_CPT_HEADER_SIZE + get_le32(dir + 24) * KMH_CPT_ENTRY_SIZE || total > KMH_DEVICE_STATE_SIZE ||
        get_le32(dir + 24) != sections) {
        error_setg(errp, "invalid portable checkpoint directory size");
        return false;
    }
    stored = get_le32(dir + 48);
    put_le32(dir + 48, 0);
    expected = kmh_crc32c(dir, total);
    put_le32(dir + 48, stored);
    if (stored != expected) {
        error_setg(errp, "portable checkpoint directory checksum mismatch");
        return false;
    }
    *out = dir;
    return true;
}

static const uint8_t *find_section(uint8_t *dir, uint32_t type,
                                   size_t *len, Error **errp)
{
    uint32_t count = get_le32(dir + 24), total = get_le32(dir + 28);
    for (unsigned int i = 0; i < count; i++) {
        uint8_t *e = dir + KMH_CPT_HEADER_SIZE + i * KMH_CPT_ENTRY_SIZE;
        uint64_t off = get_le64(e + 8), n = get_le64(e + 16);
        if (off > total || n > total - off) {
            error_setg(errp, "portable checkpoint section is out of bounds");
            return NULL;
        }
        if (get_le32(e) == type) {
            if (get_le32(e + 24) != kmh_crc32c(dir + off, n)) {
                error_setg(errp, "portable checkpoint section checksum mismatch");
                return NULL;
            }
            *len = n;
            return dir + off;
        }
    }
    error_setg(errp, "portable checkpoint section %u is missing", type);
    return NULL;
}

static bool native_operation_valid(XiangshanKmhState *s, const uint8_t *p)
{
    uint64_t addr = ldq_le_p(p), value = ldq_le_p(p + 8);
    uint32_t hart = ldl_le_p(p + 16);
    unsigned kind = lduw_le_p(p + 20), phase = lduw_le_p(p + 22);

    if (phase > 1) {
        return false;
    }
    if (hart != KMH_NATIVE_GLOBAL) {
        if (hart >= 64 || !(kmh_cpt.active_hart_mask & (UINT64_C(1) << hart)) ||
            (kind != KMH_NATIVE_MIREG && kind != KMH_NATIVE_SIREG &&
             kind != KMH_NATIVE_VSIREG)) {
            return false;
        }
        if (kind == KMH_NATIVE_VSIREG) {
            unsigned file = addr >> KMH_NATIVE_VS_FILE_SHIFT;
            RISCVCPU *cpu = RISCV_CPU(cpu_by_arch_id(hart));
            if (!file || file > cpu->env.geilen ||
                ldl_le_p(kmh_ram_ptr(s, KMH_DEVICE_STATE_BASE, 192,
                                    &error_abort) + 172) != KMH_XS_CPU_ABI) {
                return false;
            }
            addr &= UINT32_MAX;
        }
        return addr == 0x70 || addr == 0x72 ||
               ((addr >= 0x80 && addr <= 0x86 && !(addr & 1)) ||
                (addr >= 0xc0 && addr <= 0xc6 && !(addr & 1)));
    }
    uint64_t uart = 0x310b0000;
    if ((kind == KMH_NATIVE_MMIO32 || kind == KMH_NATIVE_MMIO8) &&
        addr >= uart &&
        addr <= uart + 7 * 4 && !((addr - uart) & 3) && value <= 255) {
        return true;
    }
    for (unsigned level = 0; level < 2; level++) {
        uint64_t base = (0x31100000 + level * 0x20000);
        uint64_t off = addr - base;
        if (kind == KMH_NATIVE_MMIO32 && value <= UINT32_MAX &&
            !(off & 3) && (off == 0 ||
            (off >= 4 && off <= 0x1000) ||
            (off >= 0x1bc0 && off <= 0x1bcc) ||
            off == 0x1cdc || off == 0x1edc ||
            (off >= 0x3004 && off < 0x4000))) {
            return true;
        }
    }
    return false;
}

static bool kmh_validate_native(XiangshanKmhState *s, uint8_t *dir, Error **errp)
{
    size_t size;
    const uint8_t *p = find_section(dir, KMH_NATIVE_SECTION, &size, errp);
    uint64_t stage_size = ldq_le_p(dir + 160);
    uint8_t *entry = kmh_ram_ptr(s, KMH_NATIVE_ENTRY, KMH_NATIVE_ENTRY_SIZE, errp);
    uint8_t *work = kmh_ram_ptr(s, KMH_NATIVE_WORK, KMH_NATIVE_WORK_SIZE, errp);
    uint64_t count, segments;

    if (!p || !entry || !work) {
        return false;
    }
    if (MACHINE(s)->ram_size < 512 * MiB ||
        size < KMH_NATIVE_OPS_OFFSET || ldl_le_p(p) != KMH_NATIVE_MAGIC ||
        ldq_le_p(dir + 128) != KMH_NATIVE_ENTRY ||
        ldq_le_p(dir + 136) != KMH_NATIVE_ENTRY_SIZE ||
        ldq_le_p(dir + 152) != KMH_NATIVE_WORK ||
        !stage_size || stage_size > KMH_NATIVE_WORK_SIZE ||
        ldl_le_p(dir + 168) != kmh_crc32c(work, stage_size) ||
        (ldl_le_p(dir + 172) != KMH_NATIVE_CPU_ABI &&
         ldl_le_p(dir + 172) != KMH_XS_CPU_ABI) ||
        ldq_le_p(dir + 176) != KMH_DEVICE_STATE_BASE + (p - dir) ||
        ldq_le_p(dir + 184) != size ||
        ldq_le_p(dir + 144) != ldq_le_p(dir + 176) + KMH_NATIVE_BACKUP_OFFSET ||
        memcmp(entry, kmh_native_entry, KMH_NATIVE_ENTRY_SIZE) ||
        ldq_le_p(p + 8) != 0x310b0000) {
        goto bad;
    }
    count = ldl_le_p(p + 4);
    segments = ldl_le_p(p + 16);
    if (KMH_NATIVE_OPS_OFFSET + count * KMH_NATIVE_OP_SIZE +
        segments * KMH_NATIVE_SEGMENT_SIZE != size || segments != 1) {
        goto bad;
    }
    for (unsigned i = 0; i < count; i++) {
        if (!native_operation_valid(s, p + KMH_NATIVE_OPS_OFFSET + i * KMH_NATIVE_OP_SIZE)) {
            goto bad;
        }
    }
    const uint8_t *seg = p + KMH_NATIVE_OPS_OFFSET + count * KMH_NATIVE_OP_SIZE;
    if (ldq_le_p(seg) != KMH_DRAM_BASE || ldq_le_p(seg + 8) != 0 ||
        ldq_le_p(seg + 16) != MACHINE(s)->ram_size) {
        goto bad;
    }
    if (ldq_le_p(dir + 96) != kmh_cpt.cpu_state_base ||
        ldl_le_p(dir + 64) != kmh_cpt.active_hart_count ||
        ldl_le_p(dir + 68) != 0 ||
        ldq_le_p(dir + 72) != kmh_cpt.active_hart_mask ||
        ldq_le_p(dir + 104) != KMH_CPU_STATE_SIZE ||
        ldq_le_p(dir + 112) != KMH_CPU_RESERVE_SIZE) {
        goto bad;
    }
    for (unsigned hart = 0; hart < kmh_cpt.active_hart_count; hart++) {
        const uint8_t *record = kmh_ram_ptr(s, kmh_cpt.cpu_state_base +
                                           hart * KMH_CPU_STATE_SIZE,
                                           KMH_CPU_STATE_SIZE, errp);
        RISCVCPU *cpu = RISCV_CPU(cpu_by_arch_id(hart));

        if (!record) {
            return false;
        }
        if (!cpu || cpu->cfg.vlenb != 16 ||
            ldq_le_p(record + CPU_MAGIC_OFF) != CPU_MAGIC ||
            ldl_le_p(record + CPU_MISC_OFF) != ldl_le_p(dir + 172) ||
            ldl_le_p(record + CPU_MISC_OFF + 4) != cpu->cfg.vlenb ||
            ldq_le_p(record + CPU_MODE_OFF) > PRV_S ||
            (ldl_le_p(dir + 172) == KMH_NATIVE_CPU_ABI &&
             ((ldq_le_p(record + CPU_MISC_OFF + 8) |
               ldq_le_p(record + CPU_CSR_OFF + CSR_MSTATUS * 8)) & MSTATUS_MPV)) ||
            (ldl_le_p(dir + 172) == KMH_XS_CPU_ABI &&
             (ldl_le_p(record + CPU_MISC_OFF + KMH_CPU_SAVED_VIRT) > 1 ||
              ldl_le_p(record + CPU_MISC_OFF + KMH_CPU_GUEST_FILES) != cpu->env.geilen ||
              get_field(ldq_le_p(record + CPU_CSR_OFF + CSR_HSTATUS * 8),
                        HSTATUS_VGEIN) > cpu->env.geilen ||
              get_field(ldq_le_p(record + CPU_CSR_OFF + CSR_MSTATUS * 8),
                        MSTATUS_MPV) != ldl_le_p(record + CPU_MISC_OFF + KMH_CPU_SAVED_VIRT))) ||
            get_field(ldq_le_p(record + CPU_CSR_OFF + CSR_MSTATUS * 8),
                      MSTATUS_MPP) != ldq_le_p(record + CPU_MODE_OFF) ||
            ldq_le_p(record + CPU_MISC_OFF + 40) != hart ||
            ldq_le_p(record + CPU_CSR_OFF + CSR_MHARTID * 8) != hart ||
            ldq_le_p(record + CPU_CSR_RESERVED_OFF) != kmh_cpt.active_hart_count) {
            goto bad;
        }
    }
    return true;
bad:
    error_setg(errp, "invalid native checkpoint entry, firmware or operations");
    return false;
}

static bool kmh_restore_devices(XiangshanKmhState *s, uint8_t *dir, Error **errp)
{
#ifdef CONFIG_MY_VIRTIO
    const uint8_t *virtio, *image;
    size_t virtio_len, image_len;
    uint64_t disk_size;
    uint8_t sha[32];

    if (!s->my_virtio_blk) return true;
    virtio = find_section(dir, KMH_CPT_SECTION_VIRTIO_BLK, &virtio_len, errp);
    image = find_section(dir, KMH_CPT_SECTION_BLK_IMAGE, &image_len, errp);
    if (!virtio || !image || image_len != 48 || get_le32(image) != 0x31474d49U ||
        my_virtio_blk_checkpoint_backing(&disk_size, sha) ||
        disk_size != get_le64(image + 8) || memcmp(sha, image + 16, 32)) {
        if (!*errp) error_setg(errp, "my-virtio-blk backing image mismatch");
        return false;
    }
    if (my_virtio_blk_checkpoint_load(virtio, virtio_len)) {
        error_setg(errp, "my-virtio-blk portable import failed");
        return false;
    }
    return true;
#else
    return true;
#endif
}

static bool kmh_uart_quiet(XiangshanKmhState *s)
{
    for (unsigned int n = 0; n < kmh_cpt.num_uart; n++) {
        SerialState *u = &kmh_cpt.uart[n]->serial;

        if (!fifo8_is_empty(&u->recv_fifo) ||
            !fifo8_is_empty(&u->xmit_fifo) ||
            (u->lsr & 0x61) != 0x60 || u->tsr_retry ||
            (u->iir & 0xf) != 1 || u->timeout_ipending) {
            return false;
        }
    }
    return true;
}

static bool kmh_quiesce(XiangshanKmhState *s, Error **errp)
{
    if (!kmh_uart_quiet(s)) {
        kmh_cpt.save_busy = true;
        error_setg(errp, "checkpoint busy: UART has pending I/O or interrupts");
        return false;
    }
    info_report("checkpoint: CPU stopped at instruction boundary");
#ifdef CONFIG_MY_VIRTIO
    if (s->my_virtio_blk) {
        for (unsigned int i = 0; i < 1024; i++) {
            aio_bh_poll(qemu_get_aio_context());
            if (!my_virtio_blk_checkpoint_inflight()) break;
        }
        if (my_virtio_blk_checkpoint_quiesce() || my_virtio_blk_checkpoint_inflight()) {
            kmh_cpt.save_busy = true;
            error_setg(errp, "checkpoint busy: my-virtio inflight != 0");
            return false;
        }
        info_report("checkpoint: doorbells blocked; my-virtio inflight = 0");
    }
#endif
    if (!kmh_aia_quiet(s)) {
        kmh_cpt.save_busy = true;
#ifdef CONFIG_MY_VIRTIO
        if (s->my_virtio_blk) my_virtio_blk_checkpoint_resume();
#endif
        error_setg(errp, "checkpoint busy: APLIC/IMSIC pending interrupt");
        return false;
    }
    info_report("checkpoint: APLIC pending = 0; IMSIC EIP = 0");
    return true;
}

static bool kmh_zstd_save(XiangshanKmhState *s, const char *path, Error **errp)
{
    MachineState *ms = MACHINE(s);
    uint8_t *ram = memory_region_get_ram_ptr(ms->ram);
    g_autofree char *tmp = g_strdup_printf("%s.tmp", path);
    g_autofree char *dirname = g_path_get_dirname(path);
    FILE *fp = NULL;
    ZSTD_CCtx *cctx = NULL;
    void *out = NULL;
    g_autofree uint8_t *chunk = NULL;
    size_t out_size, pos = 0;
    bool ok = false;
    if (g_mkdir_with_parents(dirname, 0755) < 0) {
        error_setg_errno(errp, errno, "cannot create checkpoint directory");
        return false;
    }
    fp = fopen(tmp, "wb");
    cctx = ZSTD_createCCtx();
    out_size = ZSTD_CStreamOutSize();
    out = g_malloc(out_size);
    if (!fp || !cctx || ZSTD_isError(ZSTD_CCtx_setParameter(cctx, ZSTD_c_compressionLevel, 1)) ||
        ZSTD_isError(ZSTD_CCtx_setPledgedSrcSize(cctx, ms->ram_size))) {
        error_setg(errp, "failed to initialize portable checkpoint writer");
        goto out;
    }
    chunk = g_malloc(64 * MiB);
    while (pos < ms->ram_size) {
        size_t n = MIN(ms->ram_size - pos, 64 * MiB);
        uint8_t *source = ram + pos;
        bool copied = false;
        const uint64_t starts[] = { 0, KMH_STUB_BASE - KMH_DRAM_BASE };
        const uint64_t sizes[] = { KMH_NATIVE_ENTRY_SIZE, KMH_NATIVE_WORK_SIZE };
        const uint8_t *blobs[] = { kmh_native_entry, xiangshan_kmh_native_firmware };
        const size_t lengths[] = { sizeof(kmh_native_entry), sizeof(xiangshan_kmh_native_firmware) };
        for (unsigned int j = 0; j < ARRAY_SIZE(starts); j++) {
            if (pos < starts[j] + sizes[j] && pos + n > starts[j]) {
                if (!copied) { memcpy(chunk, source, n); source = chunk; copied = true; }
                uint64_t lo = MAX(pos, starts[j]);
                uint64_t hi = MIN(pos + n, starts[j] + sizes[j]);
                memset(source + lo - pos, 0, hi - lo);
                uint64_t blob_hi = MIN(hi, starts[j] + lengths[j]);
                if (blob_hi > lo) memcpy(source + lo - pos, blobs[j] + lo - starts[j], blob_hi - lo);
            }
        }
        ZSTD_inBuffer in = { source, n, 0 };
        while (in.pos < in.size) {
            ZSTD_outBuffer ob = { out, out_size, 0 };
            size_t ret = ZSTD_compressStream2(cctx, &ob, &in, ZSTD_e_continue);
            if (ZSTD_isError(ret) || (ob.pos && fwrite(out, 1, ob.pos, fp) != ob.pos)) {
                error_setg(errp, "portable checkpoint compression/write failed");
                goto out;
            }
        }
        pos += n;
    }
    for (;;) {
        ZSTD_inBuffer in = { NULL, 0, 0 };
        ZSTD_outBuffer ob = { out, out_size, 0 };
        size_t ret = ZSTD_compressStream2(cctx, &ob, &in, ZSTD_e_end);
        if (ZSTD_isError(ret) || (ob.pos && fwrite(out, 1, ob.pos, fp) != ob.pos)) {
            error_setg(errp, "failed to finish portable checkpoint");
            goto out;
        }
        if (!ret) break;
    }
    if (fflush(fp) || fsync(fileno(fp)) || fclose(fp)) {
        fp = NULL;
        error_setg_errno(errp, errno, "failed to flush portable checkpoint");
        goto out;
    }
    fp = NULL;
    if (rename(tmp, path)) {
        error_setg_errno(errp, errno, "failed to commit portable checkpoint");
        goto out;
    }
    info_report("checkpoint: portable checkpoint committed: %s", path);
    ok = true;
out:
    if (fp) fclose(fp);
    if (!ok) unlink(tmp);
    ZSTD_freeCCtx(cctx);
    g_free(out);
    return ok;
}

bool xiangshan_kmh_checkpoint_is_zstd(const char *path)
{
    uint8_t magic[4];
    FILE *fp = fopen(path, "rb");
    bool match = fp && fread(magic, 1, 4, fp) == 4 &&
                 get_le32(magic) == ZSTD_MAGICNUMBER;
    if (fp) fclose(fp);
    return match;
}

static bool kmh_zstd_load(XiangshanKmhState *s, const char *path, Error **errp)
{
    MachineState *ms = MACHINE(s);
    uint8_t *ram = memory_region_get_ram_ptr(ms->ram);
    FILE *fp = fopen(path, "rb");
    if (fp && !xiangshan_kmh_checkpoint_is_zstd(path)) {
        bool ok = fread(ram, 1, ms->ram_size, fp) == ms->ram_size &&
                  fgetc(fp) == EOF;
        fclose(fp);
        if (!ok) error_setg(errp, "raw checkpoint DRAM size mismatch");
        return ok;
    }
    ZSTD_DCtx *dctx = ZSTD_createDCtx();
    size_t is = ZSTD_DStreamInSize(), os = ZSTD_DStreamOutSize(), pos = 0;
    uint8_t *ib = g_malloc(is), *ob = g_malloc(os);
    bool done = false, ok = false;
    if (!fp || !dctx) {
        error_setg_errno(errp, errno, "cannot open portable checkpoint '%s'", path);
        goto out;
    }
    while (!done) {
        size_t nr = fread(ib, 1, is, fp);
        ZSTD_inBuffer in = { ib, nr, 0 };
        if (!nr) {
            error_setg(errp, "truncated portable checkpoint");
            goto out;
        }
        while (in.pos < in.size) {
            ZSTD_outBuffer output = { ob, os, 0 };
            size_t ret = ZSTD_decompressStream(dctx, &output, &in);
            if (ZSTD_isError(ret) || output.pos > ms->ram_size - pos) {
                error_setg(errp, "invalid portable checkpoint stream");
                goto out;
            }
            /* Keep identical zero DDR pages sparse. This also checks the
             * destination, so reset-time FDT/loader bytes are cleared when
             * the saved page is zero. Every frame byte is still decoded.
             */
            if (!buffer_is_zero(ob, output.pos) ||
                !buffer_is_zero(ram + pos, output.pos)) {
                memcpy(ram + pos, ob, output.pos);
            }
            pos += output.pos;
            if (!ret) {
                done = true;
                if (in.pos != in.size) {
                    error_setg(errp, "portable checkpoint has trailing frames");
                    goto out;
                }
            }
        }
    }
    if (pos != ms->ram_size || fgetc(fp) != EOF) {
        error_setg(errp, "portable checkpoint DRAM size mismatch");
        goto out;
    }
    ok = true;
out:
    if (fp) fclose(fp);
    ZSTD_freeDCtx(dctx);
    g_free(ib);
    g_free(ob);
    return ok;
}

#include "xiangshan_kmh_checkpoint_series.c.inc"

bool xiangshan_kmh_checkpoint_save(XiangshanKmhState *s, const char *path,
                                   Error **errp)
{
    bool ok;
    kmh_cpt.save_result = KMH_CPT_FAILED;
    kmh_cpt.save_busy = false;
    if (kvm_enabled() || !path || !*path) {
        error_setg(errp, "portable checkpoint requires TCG and a path");
        return false;
    }
    if (MACHINE(s)->ram_size < 512 * MiB) {
        error_setg(errp, "native checkpoint requires at least 512 MiB RAM");
        return false;
    }
    if (kmh_cpt.restore_pending || qatomic_read(&kmh_cpt.native_pending_mask)) {
        error_setg(errp, "checkpoint restore is still in progress");
        return false;
    }
    if (kmh_cpt.saving) {
        error_setg(errp, "checkpoint save already in progress");
        return false;
    }
    kmh_cpt.saving = true;
    if (kmh_cpt.marker_status_cpu &&
        kmh_cpt.marker_status_hart >= kmh_cpt.active_hart_count) {
        error_setg(errp, "invalid marker status hart");
        ok = false;
    } else if (kmh_cpt.require_virt_hart == -2) {
        error_setg(errp, "invalid requested V=1 hart");
        ok = false;
    } else if (kmh_cpt.require_virt_hart >= 0 &&
        !RISCV_CPU(cpu_by_arch_id(kmh_cpt.require_virt_hart))->env.virt_enabled) {
        kmh_cpt.save_busy = true;
        error_setg(errp, "checkpoint busy: requested hart is outside V=1");
        ok = false;
    } else {
        ok = kmh_quiesce(s, errp);
        if (ok) {
            /* Native replay must see success without executing a guest query. */
            kmh_marker_reply(KMH_CPT_COMMITTED, kmh_cpt.save_sequence + 1);
            ok = kmh_cpu_save(s, errp) && kmh_prepare_directory(s, errp);
        }
    }
    kmh_cpt.require_virt_hart = -1;
    if (ok) {
        ok = s->checkpoint_series ? kmh_series_save(s, errp) :
             kmh_zstd_save(s, path, errp);
    }
    kmh_cpt.save_result = ok ? KMH_CPT_COMMITTED :
                         (kmh_cpt.save_busy ? KMH_CPT_BUSY : KMH_CPT_FAILED);
    if (ok) {
        kmh_cpt.save_sequence++;
    }
#ifdef CONFIG_MY_VIRTIO
    if (s->my_virtio_blk) my_virtio_blk_checkpoint_resume();
#endif
    kmh_cpt.saving = false;
    return ok;
}

bool xiangshan_kmh_checkpoint_load(XiangshanKmhState *s, const char *path,
                                   Error **errp)
{
    FILE *fp;
    if (kvm_enabled() || MACHINE(s)->smp.cpus < 1 || MACHINE(s)->smp.cpus > 16) {
        error_setg(errp, "portable checkpoint restore requires TCG and "
                   "1..16 contiguous harts");
        return false;
    }
    fp = fopen(path, "rb");
    if (!fp) {
        error_setg_errno(errp, errno, "cannot open checkpoint '%s'", path);
        return false;
    }
    fclose(fp);
    g_free(kmh_cpt.restore_path);
    kmh_cpt.restore_path = g_strdup(path);
    kmh_cpt.machine = s;
    kmh_cpt.restore_pending = true;
    kmh_cpt.restored = false;
    return true;
}

static void kmh_restore_before_start(void *opaque, bool running, RunState state)
{
    XiangshanKmhState *s = opaque;
    RISCVCPU *cpu;
    uint8_t *dir;
    Error *err = NULL;
    if (!running || kmh_cpt.machine != s || !kmh_cpt.restore_pending || kmh_cpt.restored) return;
    if (!kmh_zstd_load(s, kmh_cpt.restore_path, &err) ||
        !kmh_validate_directory(s, &dir, &err) ||
        !kmh_validate_native(s, dir, &err) || !kmh_restore_devices(s, dir, &err)) {
        error_report_err(err);
        exit(EXIT_FAILURE);
    }
    qatomic_set(&kmh_cpt.native_pending_mask, kmh_cpt.active_hart_mask);
    for (unsigned hart = 0; hart < kmh_cpt.active_hart_count; hart++) {
        uint8_t *record = kmh_ram_ptr(s, kmh_cpt.cpu_state_base +
                                    hart * KMH_CPU_STATE_SIZE,
                                    KMH_CPU_STATE_SIZE, &error_abort);
        cpu = RISCV_CPU(cpu_by_arch_id(hart));
        CPU(cpu)->halted = false;
        CPU(cpu)->exception_index = -1;
        cpu->env.pc = KMH_NATIVE_ENTRY;
        cpu->env.profiling_insns = get_le64(record + CPU_MISC_OFF + 32);
        cpu->env.priv = PRV_M;
        cpu->env.virt_enabled = false;
        /* xl is a translator cache; architectural state belongs to firmware. */
        cpu->env.xl = riscv_cpu_mxl(&cpu->env);
        cpu->env.load_res = -1;
        cpu_resume(CPU(cpu));
        tlb_flush(CPU(cpu));
    }
    s->checkpoint_next = kmh_cpt.cpu->env.profiling_insns + s->checkpoint_interval;
    kmh_cpt.restored = true;
    kmh_cpt.restore_pending = false;
    info_report("checkpoint: virtio imported; CPU/platform restored by embedded native firmware");
}

static void kmh_save_bh(void *opaque)
{
    XiangshanKmhState *s = opaque;
    g_autofree char *path = g_steal_pointer(&kmh_cpt.save_path);
    Error *err = NULL;
    bool ok;
    kmh_cpt.save_bh_scheduled = false;
    kmh_cpt.save_pending = false;
    ok = xiangshan_kmh_checkpoint_save(s, path, &err);
    /* Override provisional success on every failure before the guest resumes. */
    kmh_marker_reply(kmh_cpt.save_result, kmh_cpt.save_sequence);
    kmh_cpt.marker_status_cpu = NULL;
    if (!ok) error_report_err(err);
    if (ok && s->checkpoint_exit) qemu_system_shutdown_request(SHUTDOWN_CAUSE_GUEST_SHUTDOWN);
    else vm_start();
}

static void kmh_vm_state_change(void *opaque, bool running, RunState state)
{
    if (running || state != RUN_STATE_SAVE_VM || !kmh_cpt.save_pending ||
        kmh_cpt.save_bh_scheduled) return;
    kmh_cpt.save_bh_scheduled = true;
    aio_bh_schedule_oneshot(qemu_get_aio_context(), kmh_save_bh, opaque);
}

static bool kmh_schedule_save(XiangshanKmhState *s, const char *path)
{
    BQL_LOCK_GUARD();
    if (kmh_cpt.saving || kmh_cpt.save_pending || kmh_cpt.restore_pending ||
        qatomic_read(&kmh_cpt.native_pending_mask) || !path || !*path) return false;
    g_free(kmh_cpt.save_path);
    kmh_cpt.save_path = g_strdup(path);
    kmh_cpt.save_pending = true;
    vm_stop(RUN_STATE_SAVE_VM);
    return true;
}

void xiangshan_kmh_checkpoint_machine_done(Notifier *notifier, void *data)
{
    XiangshanKmhState *s = kmh_cpt.machine;
    kmh_cpt.vmstate_handler = qemu_add_vm_change_state_handler_prio_full(
        kmh_vm_state_change, kmh_restore_before_start, NULL, s, INT_MIN);
}

bool xiangshan_kmh_checkpoint_marker(CPURISCVState *env)
{
    XiangshanKmhState *s = kmh_cpt.machine;
    bool status = env->gpr[16] == KMH_CPT_MARKER_STATUS_COOKIE;

    BQL_LOCK_GUARD();
    if (!s || !s->checkpoint_marker || !s->checkpoint_path ||
        kmh_cpt.saving || kmh_cpt.save_pending ||
        (status && env->gpr[17] != KMH_CPT_MARKER_STATUS_ABI)) {
        return false;
    }
    kmh_cpt.marker_status_cpu = status ? RISCV_CPU(env_cpu(env)) : NULL;
    kmh_cpt.marker_status_hart = env->gpr[11];
    kmh_cpt.trigger_hartid = env->mhartid;
    kmh_cpt.require_virt_hart = -1;
    if (env->gpr[10] == UINT64_C(0x5853435054)) {
        kmh_cpt.require_virt_hart = env->gpr[11] < kmh_cpt.active_hart_count ?
                                   env->gpr[11] : -2;
    }
    env->pc += 4;
    if (!kmh_schedule_save(s, s->checkpoint_path)) {
        kmh_cpt.marker_status_cpu = NULL;
        env->pc -= 4;
        return false;
    }
    return true;
}

/* Called by the real mret before the next interrupt can redirect the PC. */
static void kmh_checkpoint_return(RISCVCPU *cpu, target_ulong pc)
{
    CPURISCVState *env = &cpu->env;
    uint32_t bit = 1U << env->mhartid;
    if (!(qatomic_read(&kmh_cpt.native_pending_mask) & bit)) {
        return;
    }
    uint8_t *record = kmh_ram_ptr(kmh_cpt.machine, kmh_cpt.cpu_state_base +
                                  env->mhartid * KMH_CPU_STATE_SIZE,
                                  KMH_CPU_STATE_SIZE, &error_abort);
    unsigned virt = ldl_le_p(record + CPU_MISC_OFF) == KMH_XS_CPU_ABI ?
                    ldl_le_p(record + CPU_MISC_OFF + KMH_CPU_SAVED_VIRT) : 0;
    if (pc != get_le64(record + CPU_PC_OFF) ||
        env->priv != get_le64(record + CPU_MODE_OFF) || env->virt_enabled != virt) {
        return;
    }
    env->profiling_insns = get_le64(record + CPU_MISC_OFF + 32);
    if (qatomic_fetch_and(&kmh_cpt.native_pending_mask, ~bit) == bit) {
        info_report("checkpoint: native firmware returned to all %u harts; "
                    "no host CSR/device fixups", kmh_cpt.active_hart_count);
    }
}

static bool xiangshan_kmh_checkpoint_marker_cpu(RISCVCPU *cpu) { return xiangshan_kmh_checkpoint_marker(&cpu->env); }
static bool xiangshan_kmh_checkpoint_interval_cpu(RISCVCPU *cpu, target_ulong pc) { return xiangshan_kmh_checkpoint_interval(&cpu->env, pc); }

bool xiangshan_kmh_checkpoint_interval(CPURISCVState *env, target_ulong pc)
{
    XiangshanKmhState *s = kmh_cpt.machine;
    CPUState *cpu = env_cpu(env);
    g_autofree char *path = NULL;
    if (!s || !s->checkpoint_interval || !s->checkpoint_path ||
        cpu->cpu_index != 0 || env->profiling_insns < s->checkpoint_next ||
        qatomic_read(&kmh_cpt.native_pending_mask)) {
        return false;
    }
    BQL_LOCK_GUARD();
    if (kmh_cpt.restore_pending || kmh_cpt.saving || kmh_cpt.save_pending) {
        return false;
    }
    env->pc = pc;
    path = s->checkpoint_exit ? g_strdup(s->checkpoint_path) :
        g_strdup_printf("%s.%" PRIu64 ".zst", s->checkpoint_path, env->profiling_insns);
    s->checkpoint_next += s->checkpoint_interval;
    return kmh_schedule_save(s, path);
}

bool xiangshan_kmh_checkpoint_interval_enabled(void)
{
    return kmh_cpt.interval_enabled;
}

void xiangshan_kmh_checkpoint_init(XiangshanKmhState *s)
{
    memset(&kmh_cpt, 0, sizeof(kmh_cpt));
    kmh_cpt.machine = s;
    kmh_cpt.require_virt_hart = -1;
    kmh_cpt.interval_enabled = s->checkpoint_interval != 0;
    if (s->checkpoint_series) {
        /* mkdir is exclusive: never adopt or overwrite another producer's set. */
        if (g_mkdir_with_parents(s->checkpoint_path, 0755) < 0) {
            error_report("cannot create checkpoint series: %s", strerror(errno));
            exit(1);
        }
        GDir *dir = g_dir_open(s->checkpoint_path, 0, NULL);
        if (!dir || g_dir_read_name(dir)) {
            error_report("checkpoint series directory must be empty");
            exit(1);
        }
        g_dir_close(dir);
        g_autofree char *lock = g_build_filename(s->checkpoint_path, ".producer", NULL);
        int fd = open(lock, O_WRONLY | O_CREAT | O_EXCL, 0600);
        if (fd < 0) {
            error_report("checkpoint series already owned: %s", strerror(errno));
            exit(1);
        }
        close(fd);
    }
    kmh_cpt.cpu = RISCV_CPU(cpu_by_arch_id(0));
    kmh_cpt.mtimer = s->soc.mtimer;
    kmh_cpt.num_aplic = 0;
    if (s->soc.aplic_m) kmh_cpt.aplic[kmh_cpt.num_aplic++] = s->soc.aplic_m;
    if (s->soc.aplic_s) kmh_cpt.aplic[kmh_cpt.num_aplic++] = s->soc.aplic_s;
    kmh_cpt.num_imsic = 0;
    for (unsigned int h = 0; h < MACHINE(s)->smp.cpus; h++) {
        if (s->soc.imsic_m[h]) kmh_cpt.imsic[kmh_cpt.num_imsic++] = s->soc.imsic_m[h];
        if (s->soc.imsic_s[h]) kmh_cpt.imsic[kmh_cpt.num_imsic++] = s->soc.imsic_s[h];
    }
    kmh_cpt.num_uart = s->soc.uart0 ? 1 : 0;
    if (s->soc.uart0) kmh_cpt.uart[0] = s->soc.uart0;
    kmh_cpt.active_hart_count = MACHINE(s)->smp.cpus;
    kmh_cpt.active_hart_mask = (UINT64_C(1) << kmh_cpt.active_hart_count) - 1;
    kmh_cpt.trigger_hartid = 0;
    kmh_cpt.cpu_state_base = KMH_DRAM_BASE + MACHINE(s)->ram_size - KMH_CPU_RESERVE_SIZE;
    for (unsigned hart = 0; hart < kmh_cpt.active_hart_count; hart++) {
        RISCVCPU *cpu = RISCV_CPU(cpu_by_arch_id(hart));
        cpu->checkpoint_opaque = s;
        cpu->checkpoint_return = kmh_checkpoint_return;
        cpu->checkpoint_marker = xiangshan_kmh_checkpoint_marker_cpu;
        cpu->checkpoint_control = kmh_guest_control;
        /* The guest query ABI exposes execution counts on every hart. */
        cpu->checkpoint_count = true;
        cpu->checkpoint_interval = xiangshan_kmh_checkpoint_interval_cpu;
    }
}
