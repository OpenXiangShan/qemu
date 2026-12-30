/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef LP_TCG_TB_H
#define LP_TCG_TB_H
#include <glib.h>
#include <stdint.h>
#include <stdio.h>
#include <inttypes.h>

typedef struct { uint64_t pc; uint32_t opcode; unsigned size; } LPTBInsn;
static inline GHashTable *lp_tb_registry_new(void)
{
    return g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,g_free);
}
/* Content identities are independent of translation order and host pointers.
 * Cache variants with identical guest instruction sequences share a feature.
 * Different prefixes/overlapping TBs remain distinct; never re-partition them.
 */
static inline uint64_t lp_tb_intern(GHashTable *registry,const LPTBInsn *ins,size_t n)
{
    if(!n)g_error("empty TCG TB");
    GString *signature=g_string_new("riscv-tcg-tb-v1");
    for(size_t i=0;i<n;i++) {
        if(ins[i].size!=2 && ins[i].size!=4)g_error("unsupported TCG guest instruction size");
        g_string_append_printf(signature,"|%"PRIx64":%u:%08x",ins[i].pc,ins[i].size,ins[i].opcode);
    }
    char *digest=g_compute_checksum_for_string(G_CHECKSUM_SHA256,signature->str,signature->len);
    char prefix[17];memcpy(prefix,digest,16);prefix[16]=0;
    uint64_t id=g_ascii_strtoull(prefix,NULL,16);
    if(!id)g_error("reserved zero TCG TB identity");
    const char *previous=g_hash_table_lookup(registry,&id);
    if(previous && strcmp(previous,signature->str))g_error("TCG TB feature identity collision");
    if(!previous){uint64_t *key=g_new(uint64_t,1);*key=id;g_hash_table_insert(registry,key,g_strdup(signature->str));}
    g_free(digest);g_string_free(signature,TRUE);return id;
}
static inline void lp_tb_export(GHashTable *registry,const char *path)
{
    FILE *stream=fopen(path,"w");if(!stream)g_error("cannot write TCG TB identity table");
    GHashTableIter iter;gpointer key,value;g_hash_table_iter_init(&iter,registry);
    while(g_hash_table_iter_next(&iter,&key,&value))
        fprintf(stream,"{\"feature\":\"0x%"PRIx64"\",\"signature\":\"%s\"}\n",*(uint64_t*)key,(char*)value);
    fclose(stream);
}
#ifndef LP_TB_TEST
static inline uint64_t lp_tb_from_translation(GHashTable *registry,struct qemu_plugin_tb *tb)
{
    size_t n=qemu_plugin_tb_n_insns(tb);LPTBInsn *ins=g_new0(LPTBInsn,n);
    for(size_t i=0;i<n;i++){
        struct qemu_plugin_insn *q=qemu_plugin_tb_get_insn(tb,i);uint8_t bytes[4]={0};
        ins[i].pc=qemu_plugin_insn_vaddr(q);ins[i].size=qemu_plugin_insn_size(q);
        if(ins[i].size>sizeof(bytes)||qemu_plugin_insn_data(q,bytes,ins[i].size)!=ins[i].size)
            g_error("cannot decode TCG TB identity");
        for(unsigned j=0;j<ins[i].size;j++)ins[i].opcode|=(uint32_t)bytes[j]<<(8*j);
    }
    uint64_t id=lp_tb_intern(registry,ins,n);g_free(ins);return id;
}
#endif
#endif
