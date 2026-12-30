#ifndef LP_DCFG_TRANSITION_H
#define LP_DCFG_TRANSITION_H
#include <stdbool.h>
#include <stdint.h>
static inline unsigned lp_dcfg_edge_kind(unsigned previous_kind,uint64_t previous_pc,
        unsigned previous_size,uint64_t pc,bool suspended,bool different_function)
{
    /* A call into uninstrumented code (for example vDSO) has already returned
     * if the next admitted PC is its architectural return PC. */
    if(previous_kind==1 && suspended && pc==previous_pc+previous_size)return 6;
    if(previous_kind==1)return 1;
    if(previous_kind==2)return 2;
    if(suspended && different_function)return 4;
    return different_function?3:0;
}
/* Function-entry roots describe invocations, not ordinary caller returns. */
static inline bool lp_dcfg_observed_entry(bool have,unsigned previous_kind,
        uint64_t previous_function,uint64_t function,bool entry_seen)
{
    return !have || !entry_seen || (previous_function!=function && previous_kind!=2);
}
#endif
