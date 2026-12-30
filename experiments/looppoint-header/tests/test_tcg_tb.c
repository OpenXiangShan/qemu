#include <assert.h>
#include <glib.h>
#define LP_TB_TEST
#include "../frontend/tcg_tb.h"
int main(void) {
    LPTBInsn first[]={{0x1000,0x00052303,4},{0x1004,0xfe030ee3,4}};
    LPTBInsn same[]={{0x1000,0x00052303,4},{0x1004,0xfe030ee3,4}};
    LPTBInsn prefix[]={{0x1000,0x00052303,4}};
    LPTBInsn changed[]={{0x1000,0x00452303,4},{0x1004,0xfe030ee3,4}};
    GHashTable *left=lp_tb_registry_new(),*right=lp_tb_registry_new();
    uint64_t id=lp_tb_intern(left,first,2);
    assert(id && id==lp_tb_intern(left,same,2));
    assert(lp_tb_intern(left,prefix,1)!=id);
    assert(lp_tb_intern(left,changed,2)!=id);
    lp_tb_intern(right,changed,2);
    assert(lp_tb_intern(right,same,2)==id);
    assert(g_hash_table_size(left)==3);
    g_hash_table_destroy(left);g_hash_table_destroy(right);
    return 0;
}
