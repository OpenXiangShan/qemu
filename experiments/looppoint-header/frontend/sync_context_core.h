#ifndef LP_SYNC_CONTEXT_CORE_H
#define LP_SYNC_CONTEXT_CORE_H
#include <stdbool.h>
#include <stdint.h>
typedef struct {
    bool active;
    uint64_t entry, return_pc, stack_pointer, object, participants;
    uint64_t generation, cycle_address, cycle_before;
    unsigned kind;
} LPSyncScope;
static inline void lp_sync_enter(LPSyncScope *s, uint64_t entry, uint64_t return_pc,
                                 uint64_t sp, uint64_t object, uint64_t participants)
{
    s->active = true; s->entry = entry; s->return_pc = return_pc;
    s->stack_pointer = sp; s->object = object; s->participants = participants;
}
static inline bool lp_sync_active(LPSyncScope *s, uint64_t pc, uint64_t sp)
{
    if (s->active && pc == s->return_pc && sp >= s->stack_pointer) s->active = false;
    return s->active;
}
#endif
