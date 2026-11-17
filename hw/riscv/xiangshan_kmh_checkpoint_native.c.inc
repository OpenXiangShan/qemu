/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Producer-only encoding of architectural MMIO/CSR operations. */
static void native_op(GByteArray *ops, uint64_t address, uint64_t value,
                      uint32_t hart, uint16_t kind, uint16_t phase)
{
    uint8_t p[KMH_NATIVE_OP_SIZE] = { 0 };

    stq_le_p(p, address);
    stq_le_p(p + 8, value);
    stl_le_p(p + 16, hart);
    stw_le_p(p + 20, kind);
    stw_le_p(p + 22, phase);
    g_byte_array_append(ops, p, sizeof(p));
}

static bool kmh_native_program(XiangshanKmhState *s, GByteArray *ops,
                               Error **errp)
{
    for (unsigned n = 0; n < kmh_cpt.num_aplic; n++) {
        RISCVAPLICState *a = RISCV_APLIC(kmh_cpt.aplic[n]);
        unsigned die = 0;
        uint64_t base = (a->mmode ? 0x31100000 : 0x31120000);

        native_op(ops, base, 0, KMH_NATIVE_GLOBAL, KMH_NATIVE_MMIO32, 0);
        if (a->mmode) {
            native_op(ops, base + 0x1bc0, a->mmsicfgaddr,
                      KMH_NATIVE_GLOBAL, KMH_NATIVE_MMIO32, 0);
            native_op(ops, base + 0x1bc8, a->smsicfgaddr,
                      KMH_NATIVE_GLOBAL, KMH_NATIVE_MMIO32, 0);
            native_op(ops, base + 0x1bcc, a->smsicfgaddrH,
                      KMH_NATIVE_GLOBAL, KMH_NATIVE_MMIO32, 0);
            /* Program the lock-bearing register last. */
            native_op(ops, base + 0x1bc4, a->mmsicfgaddrH,
                      KMH_NATIVE_GLOBAL, KMH_NATIVE_MMIO32, 0);
        }
        for (unsigned irq = 1; irq < a->num_irqs; irq++) {
            uint32_t state = a->state[irq];

            if (state & ~3U) {
                error_setg(errp, "native checkpoint requires quiescent "
                           "external IRQ inputs (die %u source %u)",
                           die, irq);
                return false;
            }
            /* A restore starts with reset devices. Omit reset-valued slots;
             * scanning hundreds of inactive IRQs dominates RTL simulation.
             */
            if (a->sourcecfg[irq]) {
                native_op(ops, base + irq * 4, a->sourcecfg[irq],
                          KMH_NATIVE_GLOBAL, KMH_NATIVE_MMIO32, 0);
            }
            if (a->target[irq]) {
                native_op(ops, base + 0x3000 + irq * 4, a->target[irq],
                          KMH_NATIVE_GLOBAL, KMH_NATIVE_MMIO32, 0);
            }
            if (state & 1) {
                native_op(ops, base + 0x1cdc, irq,
                          KMH_NATIVE_GLOBAL, KMH_NATIVE_MMIO32, 0);
            }
            if (state & 2) {
                native_op(ops, base + 0x1edc, irq,
                          KMH_NATIVE_GLOBAL, KMH_NATIVE_MMIO32, 0);
            }
        }
        native_op(ops, base, a->domaincfg, KMH_NATIVE_GLOBAL,
                  KMH_NATIVE_MMIO32, 1);
    }
    for (unsigned n = 0; n < kmh_cpt.num_uart; n++) {
        SerialState *u = &kmh_cpt.uart[n]->serial;
        uint64_t base = 0x310b0000;
        const uint8_t regs[] = { 1, 3, 0, 1, 3, 4, 7, 2 };
        uint8_t values[] = { 0, u->lcr | 0x80, u->divider,
                             u->divider >> 8, u->lcr, u->mcr, u->scr, u->fcr };

        for (unsigned j = 0; j < ARRAY_SIZE(regs); j++) {
            native_op(ops, base + regs[j] * 4, values[j],
                      KMH_NATIVE_GLOBAL, KMH_NATIVE_MMIO32, 0);
        }
        native_op(ops, base + 4, u->ier, KMH_NATIVE_GLOBAL,
                  KMH_NATIVE_MMIO32, 1);
    }
    for (unsigned n = 0; n < kmh_cpt.num_imsic; n++) {
        RISCVIMSICState *i = RISCV_IMSIC(kmh_cpt.imsic[n]);
        unsigned hart = i->hartid;
        unsigned kind = i->mmode ? KMH_NATIVE_MIREG : KMH_NATIVE_SIREG;

        if (!(kmh_cpt.active_hart_mask & (UINT64_C(1) << hart))) {
            continue;
        }
        /* VS interrupt files are outside the native nonvirtualized ABI. */
        for (unsigned page = 1; page < i->num_pages; page++) {
            if (i->eidelivery[page] || i->eithreshold[page]) {
                goto active_vs;
            }
            for (unsigned id = 1; id < i->num_irqs; id++) {
                if (i->eistate[page * i->num_irqs + id] & 3) {
                    goto active_vs;
                }
            }
        }
        native_op(ops, 0x70, 0, hart, kind, 0);
        for (unsigned first = 0; first < i->num_irqs; first += 64) {
            uint64_t pending = 0, enabled = 0;
            for (unsigned bit = 0; bit < 64 && first + bit < i->num_irqs; bit++) {
                if (!first && !bit) {
                    continue;
                }
                uint32_t state = i->eistate[first + bit];
                pending |= (uint64_t)(state & 1) << bit;
                enabled |= (uint64_t)((state >> 1) & 1) << bit;
            }
            if (pending) {
                native_op(ops, 0x80 + first / 32, pending, hart, kind, 0);
            }
            if (enabled) {
                native_op(ops, 0xc0 + first / 32, enabled, hart, kind, 0);
            }
        }
        native_op(ops, 0x72, i->eithreshold[0], hart, kind, 0);
        native_op(ops, 0x70, i->eidelivery[0], hart, kind, 1);
    }
    return true;
active_vs:
    error_setg(errp, "native checkpoint does not support active VS interrupt files");
    return false;
}

static void kmh_native_encode(XiangshanKmhState *s, uint8_t *dir,
                              uint8_t *p, GByteArray *ops)
{
    uint8_t *seg = p + KMH_NATIVE_OPS_OFFSET + ops->len;
    put_le32(p, KMH_NATIVE_MAGIC);
    put_le32(p + 4, ops->len / KMH_NATIVE_OP_SIZE);
    put_le64(p + 8, 0x310b0000);
    put_le32(p + 16, 1);
    memcpy(p + KMH_NATIVE_BACKUP_OFFSET,
           kmh_ram_ptr(s, KMH_NATIVE_ENTRY, KMH_NATIVE_ENTRY_SIZE, &error_abort),
           KMH_NATIVE_ENTRY_SIZE);
    memcpy(p + KMH_NATIVE_OPS_OFFSET, ops->data, ops->len);
    put_le64(seg, KMH_DRAM_BASE);
    put_le64(seg + 8, 0);
    put_le64(seg + 16, MACHINE(s)->ram_size);
    put_le32(dir + 52, 1);
    put_le32(dir + 56, 1);
    put_le32(dir + 60, 1);
    put_le32(dir + 64, kmh_cpt.active_hart_count);
    put_le32(dir + 68, 0);
    put_le64(dir + 72, kmh_cpt.active_hart_mask);
    put_le32(dir + 80, 1);
    put_le64(dir + 96, kmh_cpt.cpu_state_base);
    put_le64(dir + 104, KMH_CPU_STATE_SIZE);
    put_le64(dir + 112, KMH_CPU_RESERVE_SIZE);
    put_le64(dir + 128, KMH_NATIVE_ENTRY);
    put_le64(dir + 136, KMH_NATIVE_ENTRY_SIZE);
    put_le64(dir + 144, KMH_DEVICE_STATE_BASE + (p - dir) + KMH_NATIVE_BACKUP_OFFSET);
    put_le64(dir + 152, KMH_NATIVE_WORK);
    put_le64(dir + 160, sizeof(xiangshan_kmh_native_firmware));
    put_le32(dir + 168, kmh_crc32c(xiangshan_kmh_native_firmware,
                                sizeof(xiangshan_kmh_native_firmware)));
    put_le32(dir + 172, KMH_NATIVE_CPU_ABI);
    put_le64(dir + 176, KMH_DEVICE_STATE_BASE + (p - dir));
    put_le64(dir + 184, seg + KMH_NATIVE_SEGMENT_SIZE - p);
}

