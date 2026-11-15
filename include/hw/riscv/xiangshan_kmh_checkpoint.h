/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef HW_RISCV_XIANGSHAN_KMH_CHECKPOINT_H
#define HW_RISCV_XIANGSHAN_KMH_CHECKPOINT_H

#include "hw/boards.h"
#include "hw/char/serial-mm.h"
#include "target/riscv/cpu.h"
#include "qemu/notify.h"

typedef struct XiangshanKmhState XiangshanKmhState;

#define XIANGSHAN_KMH_CPT_STUB_BASE UINT64_C(0x80300000)
#define XIANGSHAN_KMH_CPT_CPU_RECORD_SIZE UINT64_C(0x00100000)
#define XIANGSHAN_KMH_CPT_CPU_RECORDS 64U
#define XIANGSHAN_KMH_CPT_CPU_SIZE (XIANGSHAN_KMH_CPT_CPU_RECORD_SIZE * XIANGSHAN_KMH_CPT_CPU_RECORDS)
#define XIANGSHAN_KMH_CPT_DEVICE_BASE UINT64_C(0x92000000)
#define XIANGSHAN_KMH_CPT_DEVICE_SIZE UINT64_C(0x00400000)

bool xiangshan_kmh_checkpoint_is_zstd(const char *path);
bool xiangshan_kmh_checkpoint_save(XiangshanKmhState *s, const char *path,
                              Error **errp);
bool xiangshan_kmh_checkpoint_load(XiangshanKmhState *s, const char *path,
                              Error **errp);
void xiangshan_kmh_checkpoint_init(XiangshanKmhState *s);
void xiangshan_kmh_checkpoint_machine_done(Notifier *notifier, void *data);
bool xiangshan_kmh_checkpoint_marker(CPURISCVState *env);
bool xiangshan_kmh_checkpoint_interval(CPURISCVState *env, target_ulong pc);
bool xiangshan_kmh_checkpoint_interval_enabled(void);

#endif
