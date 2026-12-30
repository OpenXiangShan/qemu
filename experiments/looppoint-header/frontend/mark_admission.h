/* Final-map loop admission is separate from boundary stability priority. */
#ifndef LP_MARK_ADMISSION_H
#define LP_MARK_ADMISSION_H
#include <glib.h>
#include <stdint.h>
#include <stdbool.h>
static inline bool lp_loop_mark_admitted(GHashTable *allowed, uint64_t pc,
                                         bool filtered_pc, bool sync_context)
{
    return allowed && !filtered_pc && !sync_context &&
           g_hash_table_contains(allowed, &pc);
}
#endif
