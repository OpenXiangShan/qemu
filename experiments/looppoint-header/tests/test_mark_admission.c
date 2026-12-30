#include <glib.h>
#include <stdint.h>
#include <stdbool.h>
#include "../frontend/mark_admission.h"
int main(void) {
    GHashTable *allowed=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,NULL);
    uint64_t *pc=g_new(uint64_t,1);*pc=0x100;g_hash_table_add(allowed,pc);
    g_assert_true(lp_loop_mark_admitted(allowed,0x100,false,false));
    g_assert_false(lp_loop_mark_admitted(allowed,0x200,false,false));
    g_assert_false(lp_loop_mark_admitted(allowed,0x100,true,false));
    g_assert_false(lp_loop_mark_admitted(allowed,0x100,false,true));
    g_assert_false(lp_loop_mark_admitted(NULL,0x100,false,false));
    g_hash_table_destroy(allowed);return 0;
}
