#ifndef CONFIG_USER_ONLY
#include "qemu/osdep.h"
#include "checkpoint/checkpoint.h"
#include "checkpoint/looppoint-core.h"
#include "checkpoint/timer-policy.h"
#include "cpu_bits.h"
#include "exec/cpu-common.h"
#include "accel/tcg/cpu-loop.h"
#include "hw/core/cpu.h"
#include "hw/riscv/nemu.h"
#include "qemu/error-report.h"
#include "cpu.h"
#include "qemu/typedefs.h"
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/cdefs.h>
#include <zlib.h>
#include <zstd.h>
#include "hw/core/boards.h"
#include "checkpoint/checkpoint.h"
#include "checkpoint/checkpoint.pb.h"
#include "checkpoint/serializer_utils.h"
#include "system/cpu-timers.h"
#include "system/physmem.h"
#include "system/runstate.h"
#include "system/tcg.h"
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>
#include <inttypes.h>

static uint64_t global_mtime = 0;
gint simpoint_checkpoint_exit = 0;

#define relative_kernel_exec_insns(ns, cpu_idx) (ns->sync_info.workload_insns[cpu_idx] - ns->sync_info.kernel_insns[cpu_idx])

static void try_sync(NEMUState* ns, uint64_t icount, int cpu_idx,
                             bool exit_sync_period, bool *sync_end);
static bool __attribute_maybe_unused__
serialize(uint64_t memory_addr, int cpu_idx, int cpus, uint64_t inst_count);

__attribute_maybe_unused__ static inline void multicore_try_take_cpt(NEMUState* ns, uint64_t icount, int cpu_idx,
                             bool exit_sync_period);


static inline void send_fifo(NEMUState *ns){
    ns->q2d_buf.cpt_ready = true;
    if (qemu_write_full(ns->q2d_fifo, &ns->q2d_buf,
                        sizeof(Qemu2Detail)) != sizeof(Qemu2Detail)) {
        error_report("failed to send checkpoint state to detail model");
    }
}

static inline void read_fifo(NEMUState *ns){
    ns->sync_control_info.info_vaild_periods -= 1;
    if (ns->sync_control_info.info_vaild_periods <= 0) {
        if (read(ns->d2q_fifo, &ns->sync_control_info.u_arch_info,
                 sizeof(Detail2Qemu)) != sizeof(Detail2Qemu)) {
            error_report("failed to read checkpoint state from detail model");
        }
    }
}

inline uint64_t simpoint_get_next_instructions(NEMUState *ns)
{
    GList *first_insns_item = g_list_first(ns->simpoint_info.cpt_instructions);
    if (first_insns_item == NULL) {
        set_simpoint_checkpoint_exit();
        return UINT64_MAX;
    }

    return GPOINTER_TO_UINT(first_insns_item->data) *
           ns->nemu_args.cpt_interval;
}

MODE_DEF_HELPER(simpoint,
    uint64_t, get_cpt_limit_instructions, (NEMUState *ns), {
        return simpoint_get_next_instructions(ns);
    },
    uint64_t, get_sync_limit_instructions, (NEMUState *ns, int cpu_idx), {
        if (ns->nemu_args.sync_interval != 0) {
            return ns->sync_info.uniform_sync_limit;
        }
        return simpoint_get_next_instructions(ns);
    },
    void, try_take_cpt, (NEMUState* ns, uint64_t icount, int cpu_idx, bool exit_sync_period), {
        return multicore_try_take_cpt(ns, icount, cpu_idx, exit_sync_period);
    },
    void, after_take_cpt, (NEMUState *ns, int cpu_idx), {
        GList* first_insns_item = g_list_first(ns->simpoint_info.cpt_instructions);
        if (first_insns_item == NULL) {
            set_simpoint_checkpoint_exit();
        }
    },
    void, update_cpt_limit_instructions, (NEMUState *ns, uint64_t icount), {
        info_report("Taking checkpoint @ instruction count %lu", icount);
        guint cpt_insns_list_length=g_list_length(ns->simpoint_info.cpt_instructions);
        if (cpt_insns_list_length!=0) {
            ns->simpoint_info.cpt_instructions=g_list_remove(ns->simpoint_info.cpt_instructions,g_list_first(ns->simpoint_info.cpt_instructions)->data);
            ns->path_manager.checkpoint_path_list=g_list_remove(ns->path_manager.checkpoint_path_list,g_list_first(ns->path_manager.checkpoint_path_list)->data);
        }
    },
    void, try_set_mie, (void *env, NEMUState *ns), {
        assert(0);
    },
    void, update_sync_limit_instructions, (NEMUState *ns), {
        if (ns->nemu_args.sync_interval != 0) {
            ns->sync_info.uniform_sync_limit += ns->nemu_args.sync_interval;
        }
    }
)

MODE_DEF_HELPER(uniform,
    uint64_t, get_cpt_limit_instructions, (NEMUState *ns), {
        return ns->checkpoint_info.next_uniform_point;
    },
    uint64_t, get_sync_limit_instructions, (NEMUState *ns, int cpu_idx), {
        return ns->sync_info.uniform_sync_limit;
    },
    void, try_take_cpt, (NEMUState* ns, uint64_t icount, int cpu_idx, bool exit_sync_period), {
        return multicore_try_take_cpt(ns, icount, cpu_idx, exit_sync_period);
    },
    void, after_take_cpt, (NEMUState *ns, int cpu_idx), {
    },
    void, update_cpt_limit_instructions, (NEMUState *ns, uint64_t icount), {
        ns->checkpoint_info.next_uniform_point += ns->nemu_args.cpt_interval;
    },
    void, try_set_mie, (void *env, NEMUState *ns), {
    },
    void, update_sync_limit_instructions, (NEMUState *ns), {
        ns->sync_info.uniform_sync_limit += ns->nemu_args.sync_interval;
    }
)

MODE_DEF_HELPER(sync_uni,
    uint64_t, get_cpt_limit_instructions, (NEMUState *ns), {
        return ns->checkpoint_info.next_uniform_point;
    },
    uint64_t, get_sync_limit_instructions, (NEMUState *ns, int cpu_idx), {
        return (uint64_t)((double)ns->nemu_args.sync_interval /
                  ns->sync_control_info.u_arch_info.CPI[cpu_idx]);

    },
    void, try_take_cpt, (NEMUState* ns, uint64_t icount, int cpu_idx, bool exit_sync_period), {
        return multicore_try_take_cpt(ns, icount, cpu_idx, exit_sync_period);
    },
    void, after_take_cpt, (NEMUState *ns, int cpu_idx), {
        // send fifo message
        ns->q2d_buf.cpt_id = ns->cpt_func.get_cpt_limit_instructions(ns);
        ns->q2d_buf.total_inst_count = relative_kernel_exec_insns(ns, cpu_idx);
        send_fifo(ns);
        // when period <= 0, next cpi will update
        read_fifo(ns);
    },
    void, update_cpt_limit_instructions, (NEMUState *ns, uint64_t icount), {
        ns->checkpoint_info.next_uniform_point += ns->nemu_args.cpt_interval;
    },
    void, try_set_mie, (void *env, NEMUState *ns), {
    },
    void, update_sync_limit_instructions, (NEMUState *ns), {
    }
)

MODE_DEF_HELPER(no_cpt,
    uint64_t, get_cpt_limit_instructions, (NEMUState *ns), {
        assert(0);
    },
    uint64_t, get_sync_limit_instructions, (NEMUState *ns, int cpu_idx), {
        assert(0);
    },
    void, try_take_cpt, (NEMUState* ns, uint64_t icount, int cpu_idx, bool exit_sync_period), {
    },
    void, after_take_cpt, (NEMUState *ns, int cpu_idx), {
    },
    void, update_cpt_limit_instructions, (NEMUState *ns, uint64_t icount), {
    },
    void, try_set_mie, (void *env, NEMUState *ns), {
    },
    void, update_sync_limit_instructions, (NEMUState *ns), {
    }
)

static void single_try_set_mie(void *env, NEMUState *ns)
{
    CPURISCVState *cpu_env = env;

    cpu_env->mie = lp_guest_timer_policy(cpu_env->mie,
                                         ns->keep_guest_timer_interrupts);
    if (ns->keep_guest_timer_interrupts) {
        info_report("Notify: preserve guest timer interrupts");
    } else {
        info_report("Notify: disable guest timer interrupts");
    }
}

#define NO_PRINT

void set_simpoint_checkpoint_exit(void){
    g_atomic_int_set(&simpoint_checkpoint_exit, 1);
}

__attribute__((unused)) static void set_global_mtime(void)
{
    physical_memory_read(CLINT_MMIO + CLINT_MTIME, &global_mtime, 8);
}

static bool __attribute_maybe_unused__
serialize(uint64_t memory_addr, int cpu_idx, int cpus, uint64_t inst_count)
{
    MachineState *ms = MACHINE(qdev_get_machine());
    NEMUState *ns = NEMU_MACHINE(ms);
    checkpoint_header cpt_header = default_cpt_header;
    single_core_rvgc_rvv_rvh_memlayout cpt_percpu_layout =
        single_core_rvgcvh_default_memlayout;
    uint64_t serialize_reg_base_addr;
    bool using_gcpt_mmio = false;
    char *hardware_status_buffer = (char *)ns->gcpt_memory;

#ifdef USING_PROTOBUF


    serialize_reg_base_addr =
        (uint64_t)cpt_header.cpt_offset + (uint64_t)hardware_status_buffer;

    cpt_header_encode(hardware_status_buffer, &cpt_header, &cpt_percpu_layout);
#else
    serialize_reg_base_addr = (uint64_t)hardware_status_buffer;

#endif

    for (int i = 0; i < cpus; i++) {
        serializeRegs(i, (char *)(serialize_reg_base_addr + i * (1024 * 1024)),
                      &cpt_percpu_layout, cpt_header.cpu_num, global_mtime);
        info_report("buffer %d serialize success, start addr %lx", i,
                    serialize_reg_base_addr + (i * 1024 * 1024));
    }

    if (!using_gcpt_mmio) {
        physical_memory_write(memory_addr, hardware_status_buffer,
                              cpt_header.cpt_offset + 1024 * 1024 * cpus);
    }
    return serialize_pmem(inst_count, false, hardware_status_buffer,
                          cpt_header.cpt_offset + 1024 * 1024 * cpus);
}

static inline int sync_multicore(NEMUState *ns, uint64_t icount, int cpu_idx, int early_exit){
    if (g_atomic_int_get(&ns->sync_info.online_cpus) != ns->sync_info.cpus) {
        return EXIT;
    }

    if (early_exit || ns->cs_vec[cpu_idx]->halted == 1) {
        return WAIT;
    }

    if (ns->nemu_args.checkpoint_mode == LoopPointCheckpointing &&
        g_atomic_int_get(&ns->looppoint_pending) >= 0) {
        return WAIT;
    }
    if ((icount - ns->sync_info.kernel_insns[cpu_idx]) >= ns->cpt_func.get_sync_limit_instructions(ns, cpu_idx)) {
        return WAIT;
    }

    return RUNNING;
}


static void try_sync(NEMUState* ns, uint64_t icount, int cpu_idx,
                             bool exit_sync_period, bool *sync_end)
{
    if (sync_multicore(ns, icount, cpu_idx, exit_sync_period) == WAIT) {
        /* A generation prevents arrivals leaking into the next barrier. */
        int my_gen = g_atomic_int_get(&ns->sync_info.barrier_gen);
        int arrived = g_atomic_int_add(&ns->sync_info.barrier_arrive, 1) + 1;
        bool is_leader = (arrived == ns->sync_info.cpus);
        g_assert(arrived <= ns->sync_info.cpus);
        if (arrived == 1) {
            /* The first arrival freezes global time. */
            cpu_disable_ticks();
            set_global_mtime();
        }
        if (is_leader) {
            *sync_end = true;
        } else {
            while (g_atomic_int_get(&ns->sync_info.barrier_gen) == my_gen) {
                cpu_relax();
            }
        }
    }
}

void check_exit(uint64_t icount) {
    if (simpoint_checkpoint_exit) {
        // exit;
        printf("icount instructions = %ld\n", icount);
        qemu_system_shutdown_request(SHUTDOWN_CAUSE_HOST_QMP_QUIT);
    }
}

__attribute_maybe_unused__ static inline void multicore_try_take_cpt(NEMUState* ns, uint64_t icount, int cpu_idx,
                             bool exit_sync_period){
    bool sync_end = false;
    static uint64_t wait_times;

    try_sync(ns, icount, cpu_idx, exit_sync_period, &sync_end);

    if (sync_end) {
        wait_times++;
        ns->cpt_func.update_sync_limit_instructions(ns);

        if ((icount - ns->sync_info.kernel_insns[cpu_idx]) >= ns->cpt_func.get_cpt_limit_instructions(ns)) {

            info_report("cpu %d get cpt limit wait times %" PRIu64, cpu_idx,
                        wait_times);
            wait_times = 0;

            if (serialize(0x80300000, cpu_idx, ns->sync_info.cpus,
                          icount)) {
                /* Consume the SimPoint only after its checkpoint is written. */
                ns->cpt_func.update_cpt_limit_instructions(ns, icount);
                ns->cpt_func.after_take_cpt(ns, cpu_idx);
            }
        }

        /* Reset arrivals before releasing peers into the next generation. */
        g_atomic_int_set(&ns->sync_info.barrier_arrive, 0);
        g_atomic_int_add(&ns->sync_info.barrier_gen, 1);

        cpu_enable_ticks();
    }

    check_exit(icount);
}

void looppoint_write_marker_snapshot(NEMUState *ns, const char *checkpoint_path,
                                     uint64_t current_pc)
{
    GHashTableIter iter;
    gpointer key, value;
    GString *json;
    g_autofree char *path = NULL;

    if (!ns || !checkpoint_path || !ns->looppoint_pc_counts) {
        if (ns) {
            ns->looppoint_error = g_strdup("marker snapshot is missing state or path");
        }
        set_simpoint_checkpoint_exit();
        return;
    }
    json = g_string_new("{\"pc_counts\":{");
    g_mutex_lock(&ns->looppoint_lock);
    bool first = true;
    g_hash_table_iter_init(&iter, ns->looppoint_pc_counts);
    while (g_hash_table_iter_next(&iter, &key, &value)) {
        uint64_t pc = *(uint64_t *)key;
        uint64_t count = *(uint64_t *)value;
        /* The triggering callback is before the current instruction executes. */
        if (pc == current_pc && count > 0) {
            count--;
        }
        g_string_append_printf(json, "%s\"0x%" PRIx64 "\":%" PRIu64,
                               first ? "" : ",", pc, count);
        first = false;
    }
    g_mutex_unlock(&ns->looppoint_lock);
    g_string_append(json, "}}\n");
    path = g_strconcat(checkpoint_path, ".markers.json", NULL);
    if (!g_file_set_contents(path, json->str, json->len, NULL)) {
        ns->looppoint_error = g_strdup_printf(
            "failed to write marker snapshot %s", path);
        set_simpoint_checkpoint_exit();
    }
    g_string_free(json, true);
}

/* Called with all guest execution stopped: by MTTCG exclusive work or the
 * single TCG execution thread itself. The current helper is pre-instruction. */
static void looppoint_save_pending(NEMUState *ns, int pending,
                                   int cpu_idx, uint64_t icount)
{
    LoopPointTarget *target = g_ptr_array_index(ns->looppoint_targets,
                                                pending);
    /* The serializer consumes the first remaining path, not an absolute
     * target index into this shrinking list. */
    GList *path_node = g_list_first(ns->path_manager.checkpoint_path_list);
    const char *checkpoint_path = path_node ?
        ((GString *)path_node->data)->str : NULL;
    if (serialize(0x80300000, cpu_idx, ns->sync_info.cpus, icount)) {
        looppoint_write_marker_snapshot(ns, checkpoint_path,
                                         ns->looppoint_resume_pc);
        GList *first = g_list_first(ns->path_manager.checkpoint_path_list);
        if (first) {
            g_string_free(first->data, true);
            ns->path_manager.checkpoint_path_list =
                g_list_delete_link(ns->path_manager.checkpoint_path_list,
                                   first);
        }
        info_report("LoopPoint checkpoint saved for region %u",
                    target->region_id);
        ns->looppoint_next++;
        if (ns->looppoint_next >= ns->looppoint_targets->len) {
            set_simpoint_checkpoint_exit();
        }
    } else {
        ns->looppoint_error = g_strdup_printf(
            "checkpoint serialization failed for region %u",
            target->region_id);
        set_simpoint_checkpoint_exit();
    }
}

/* MTTCG peers may be halted in WFI and never reach another instruction
 * helper. QEMU exclusive work stops running peers and also covers idle peers
 * without injecting a guest interrupt or executing extra guest instructions. */
typedef struct {
    NEMUState *ns;
    int pending;
    uint64_t icount;
} LoopPointSaveWork;

static void looppoint_save_exclusive(CPUState *cpu, run_on_cpu_data data)
{
    LoopPointSaveWork *work = data.host_ptr;
    NEMUState *ns = work->ns;

    cpu_disable_ticks();
    set_global_mtime();
    looppoint_save_pending(ns, work->pending, cpu->cpu_index, work->icount);
    g_atomic_int_set(&ns->looppoint_pending, -1);
    cpu_enable_ticks();
    check_exit(work->icount);
    g_free(work);
}

void looppoint_checkpoint_observe(NEMUState *ns, uint64_t pc,
                                  int cpu_idx, uint64_t icount,
                                  uint32_t opcode)
{
    gint pending;
    bool queue_save = false;
    bool target_missed = false;

    if (ns->nemu_args.checkpoint_mode != LoopPointCheckpointing ||
        cpu_idx < 0 || cpu_idx >= ns->sync_info.cpus ||
        g_atomic_int_get(&ns->sync_info.online[cpu_idx]) == 0 ||
        ns->looppoint_next >= ns->looppoint_targets->len) {
        return;
    }

    g_mutex_lock(&ns->looppoint_lock);
    if (g_atomic_int_get(&ns->looppoint_pending) < 0) {
        LPBranchTracker *branch = &ns->looppoint_branches[cpu_idx];
        bool had_branch = branch->valid;
        LPMarker previous = branch->marker;
        /* Checkpoint markers need the saved branch identity, not frontend
         * region state. Resolve against the observed successor directly. */
        bool branch_taken = had_branch && pc == branch->target;
        if (branch_taken) {
            previous.branch_pc = branch->marker.pc;
            previous.branch_count = branch->marker.count;
            previous.target_pc = branch->target;
        }
        branch->valid = false;
        LoopPointTarget *target = g_ptr_array_index(ns->looppoint_targets,
                                                    ns->looppoint_next);
        uint64_t *count = g_hash_table_lookup(ns->looppoint_pc_counts, &pc);
        if (!count) {
            uint64_t *key = g_new(uint64_t, 1);
            count = g_new0(uint64_t, 1);
            *key = pc;
            g_hash_table_insert(ns->looppoint_pc_counts, key, count);
        }
        (*count)++;
        bool hit = false;
        uint64_t marker_count = 0;
        if (target->require_taken_branch) {
            uint64_t resolved_branch_pc = branch_taken ? previous.branch_pc : previous.pc;
            uint64_t resolved_branch_count = branch_taken ?
                previous.branch_count : previous.count;
            if (had_branch && resolved_branch_pc == target->pc) {
                marker_count = resolved_branch_count;
                if (resolved_branch_count == target->count && branch_taken) {
                    hit = true;
                } else if (resolved_branch_count >= target->count) {
                    target_missed = true;
                }
            }
        } else {
            LPTarget match_target = {
                .region_id = target->region_id,
                .pc = target->pc,
                .count = target->count,
                .require_taken_branch = false,
            };
            LPTargetMatch match = lp_target_match(&match_target, pc, *count);
            hit = match == LP_TARGET_HIT;
            target_missed = match == LP_TARGET_MISSED;
            marker_count = *count;
        }
        if (hit) {
            queue_save = true;
            g_atomic_int_set(&ns->looppoint_pending, ns->looppoint_next);
            ns->looppoint_resume_pc = pc;
            info_report("LoopPoint boundary region %u global PC 0x%" PRIx64
                        " count %" PRIu64 " kind %s confirmed at hart %d PC 0x%" PRIx64,
                        target->region_id, target->pc, marker_count,
                        target->require_taken_branch ? "taken" : "pc",
                        cpu_idx, pc);
        } else if (target_missed) {
            ns->looppoint_error = g_strdup_printf(
                "region %u global PC 0x%" PRIx64 " count %" PRIu64
                " was not reached with the profiled trigger semantics",
                target->region_id, target->pc, target->count);
        }
        if (!hit) {
            lp_branch_arm(branch, cpu_idx, pc, *count, opcode, true);
        }
    }
    pending = g_atomic_int_get(&ns->looppoint_pending);
    g_mutex_unlock(&ns->looppoint_lock);
    if (pending < 0) {
        if (target_missed) {
            error_report("LoopPoint checkpoint pipeline failed: %s",
                         ns->looppoint_error);
            set_simpoint_checkpoint_exit();
            qemu_system_shutdown_request(SHUTDOWN_CAUSE_HOST_QMP_QUIT);
        }
        return;
    }

    if (!qemu_tcg_mttcg_enabled()) {
        /* Both virtual harts share this execution thread. Waiting for another
         * callback would deadlock; other harts are already between TBs. */
        cpu_disable_ticks();
        set_global_mtime();
        looppoint_save_pending(ns, pending, cpu_idx, icount);
        g_atomic_int_set(&ns->looppoint_pending, -1);
        cpu_enable_ticks();
        check_exit(icount);
        if (g_atomic_int_get(&simpoint_checkpoint_exit)) {
            qemu_system_shutdown_request(SHUTDOWN_CAUSE_HOST_QMP_QUIT);
        }
        return;
    }

    CPUState *cpu = qemu_get_cpu(cpu_idx);
    if (queue_save) {
        LoopPointSaveWork *work = g_new0(LoopPointSaveWork, 1);
        work->ns = ns;
        work->pending = pending;
        work->icount = icount;
        async_safe_run_on_cpu(cpu, looppoint_save_exclusive,
                              RUN_ON_CPU_HOST_PTR(work));
    }
    /* The triggering guest instruction has not executed. Leave cpu_exec so
     * queued exclusive work can serialize the exact pre-instruction state.
     * Peers observing pending also exit before executing their next instruction. */
    cpu_loop_exit(cpu);
}

static void sync_init(NEMUState *ns, gint cpus){
    ns->sync_info.cpus = cpus;
    // store online cpu info, when cpu exec before workload, online[cpu_idx] = 1
    ns->sync_info.online = g_malloc0(cpus * sizeof(gint));

    // store online cpu nums
    if(ns->nemu_args.checkpoint != NULL){
        // if checkpoint mode, default online 2 cpud
        ns->sync_info.online_cpus = cpus;
        for (int i = 0; i < cpus; i++) {
            ns->sync_info.online[i] = 1;
        }
    }else{
        // if not, online cpus will add by before_worklod
        ns->sync_info.online_cpus = 0;
    }

    // set uniform next sync limit
    ns->sync_info.uniform_sync_limit = ns->nemu_args.sync_interval;

    // store how many insts exec
    ns->sync_info.workload_insns = g_malloc0(cpus * sizeof(int64_t));
    // store before 'before workload' exec how many insts
    ns->sync_info.kernel_insns = g_malloc0(cpus * sizeof(int64_t));

    // if exec halt or nemu_trap, will get early exit
    ns->sync_info.early_exit = g_malloc0(cpus * sizeof(bool));
    // check checkpoint status
    ns->sync_info.checkpoint_end = g_malloc0(cpus * sizeof(bool));
    // check sync status
    ns->sync_info.waiting = g_malloc0(cpus * sizeof(gint));

    ns->sync_info.barrier_arrive = 0;
    ns->sync_info.barrier_gen = 0;
}

NEMUState *local_nemu_state;
void multicore_checkpoint_init(MachineState *machine)
{
    MachineState *ms = machine;
    NEMUState *ns = NEMU_MACHINE(ms);
    int64_t cpus = ms->smp.cpus;
    local_nemu_state = ns;

    if (ns->nemu_args.checkpoint_mode == LoopPointCheckpointing && cpus != 2) {
        error_report("LoopPoint checkpoint prototype currently requires exactly two harts");
        exit(1);
    }
    ns->looppoint_next = 0;
    ns->looppoint_pending = -1;
    if (ns->nemu_args.checkpoint_mode == LoopPointCheckpointing) {
        g_mutex_init(&ns->looppoint_lock);
        ns->looppoint_pc_counts = g_hash_table_new_full(
            g_int64_hash, g_int64_equal, g_free, g_free);
    }
    sync_init(ns, cpus);

    ns->cs_vec = g_malloc0(sizeof(CPUState*)*cpus);
    for (int i = 0; i < cpus; i++) {
        ns->cs_vec[i] = qemu_get_cpu(i);
    }

    if (ns->nemu_args.checkpoint_mode == SyncUniformCheckpoint) {
        const char *detail_to_qemu_fifo_name = "./detail_to_qemu.fifo";
        ns->d2q_fifo = open(detail_to_qemu_fifo_name, O_RDONLY);

        const char *qemu_to_detail_fifo_name = "./qemu_to_detail.fifo";
        ns->q2d_fifo = open(qemu_to_detail_fifo_name, O_WRONLY);

        ns->sync_control_info.info_vaild_periods = 1;
        for (int i = 0; i < 8; i++) {
            ns->sync_control_info.u_arch_info.CPI[i] = 1;
        }
    }

    switch (ns->nemu_args.checkpoint_mode) {
        case UniformCheckpointing:
            ns->cpt_func=uniform_func;
            break;
        case SyncUniformCheckpoint:
            ns->cpt_func=sync_uni_func;
            break;
        case SimpointCheckpointing:
            ns->cpt_func=simpoint_func;
            break;
        default:
            ns->cpt_func=no_cpt_func;
            break;
    }

    if (cpus == 1) {
        ns->cpt_func.try_take_cpt = single_core_try_take_cpt;
        ns->cpt_func.try_set_mie = single_try_set_mie;
    }else{
        ns->cpt_func.try_set_mie = single_try_set_mie;
    }
}

inline void try_take_cpt(NEMUState *ns, uint64_t inst_count, int cpu_idx, bool exit_sync_period)
{
    return ns->cpt_func.try_take_cpt(ns, inst_count, cpu_idx, exit_sync_period);
}
#endif
