/* Operation evidence is collected independently of the active filter ranges. */
#include "sync_context_core.h"
#ifndef LP_SCOPE_WORK
#define LP_SCOPE_WORK() cumulative_effective_work(state)
#endif
#ifndef LP_SCOPE_BARRIER
#define LP_SCOPE_BARRIER(pc, generation, hart) on_barrier(state, pc, generation, hart, NULL)
#endif
#ifndef LP_SCOPE_ROI_ACTIVE
#define LP_SCOPE_ROI_ACTIVE roi_active
#endif
#ifndef LP_SCOPE_ROI_DONE
#define LP_SCOPE_ROI_DONE roi_done
#endif
#ifndef LP_SCOPE_TARGET_DIR
#define LP_SCOPE_TARGET_DIR target_dir
#endif
typedef struct { uint64_t begin, end; unsigned kind; } LPSyncOperation;
static GArray *sync_operations;
static GHashTable *sync_operation_entries;
static GHashTable *sync_threads, *sync_barrier_generations, *sync_barrier_returns;
static char *sync_operations_path;
static bool sync_context_apply, current_sync_context;
static FILE *sync_events;
static uint64_t sync_entries, sync_returns, sync_missing_registers, sync_protocol_conflicts;
static struct qemu_plugin_register *scope_registers[LP_MAX_HARTS][6];
static GByteArray *scope_register_value;
static bool scope_read(unsigned hart, unsigned index, uint64_t *out)
{
    if (!scope_registers[hart][index]) return false;
    g_byte_array_set_size(scope_register_value,0);
    if (!qemu_plugin_read_register(scope_registers[hart][index],scope_register_value) ||
        !scope_register_value->len || scope_register_value->len>8) return false;
    *out=0;
    for (unsigned i=0;i<scope_register_value->len;i++)
        *out|=(uint64_t)scope_register_value->data[i]<<(i*8);
    return true;
}
static bool scope_memory_word(uint64_t address, uint64_t *out)
{
    g_byte_array_set_size(scope_register_value,0);
    if (!qemu_plugin_read_memory_vaddr(address,scope_register_value,8) || scope_register_value->len!=8) return false;
    *out=0;
    for(unsigned i=0;i<8;i++) *out|=(uint64_t)scope_register_value->data[i]<<(i*8);
    return true;
}
static void scope_register_init(unsigned hart, GArray *registers)
{
    const char *names[6]={"tp","ra","sp","a0","a4","a3"};
    const char *xnames[6]={"x4","x1","x2","x10","x14","x13"};
    for (guint i=0;i<registers->len;i++) {
        qemu_plugin_reg_descriptor *r=&g_array_index(registers,qemu_plugin_reg_descriptor,i);
        for (unsigned j=0;j<6;j++)
            if (!g_strcmp0(r->name,names[j]) || !g_strcmp0(r->name,xnames[j]))
                scope_registers[hart][j]=r->handle;
    }
}
static void scope_emit(const char *event, unsigned hart, uint64_t tp,
                       uint64_t pc, const LPSyncScope *s)
{
    if (!sync_events) return;
    fprintf(sync_events,"{\"event\":\"%s\",\"hart\":%u,\"thread_tp\":\"0x%"PRIx64
        "\",\"pc\":\"0x%"PRIx64"\",\"entry\":\"0x%"PRIx64
        "\",\"object\":\"0x%"PRIx64"\",\"kind\":%u,\"generation\":%"PRIu64
        ",\"participants\":%"PRIu64",\"work\":%"PRIu64"}\n",
        event,hart,tp,pc,s->entry,s->object,s->kind,s->generation,s->participants,
        LP_SCOPE_WORK());
}
static bool scope_observe(unsigned hart, uint64_t pc)
{
    if (!sync_operations || !sync_operations->len) return false;
    uint64_t tp,sp;
    if (!scope_read(hart,0,&tp) || !scope_read(hart,2,&sp) || !tp) {
        sync_missing_registers++; return false;
    }
    LPSyncScope *s=g_hash_table_lookup(sync_threads,&tp);
    if (!s) {
        uint64_t *key=g_new(uint64_t,1); *key=tp;
        s=g_new0(LPSyncScope,1);g_hash_table_insert(sync_threads,key,s);
    }
    if (s->active && pc==s->return_pc && sp>=s->stack_pointer) {
        sync_returns++;scope_emit("RETURN",hart,tp,pc,s);
        uint64_t cycle_after=0;
        bool protocol_ok = s->kind!=2 ||
            (scope_memory_word(s->cycle_address,&cycle_after) && cycle_after!=s->cycle_before);
        if (!protocol_ok) {sync_protocol_conflicts++;scope_emit("BARRIER_PROTOCOL_CONFLICT",hart,tp,pc,s);}
        if (s->kind==2 && protocol_ok) {
            char *key=g_strdup_printf("%"PRIx64":%"PRIx64":%"PRIu64,s->entry,s->object,s->generation);
            GHashTable *arrived=g_hash_table_lookup(sync_barrier_returns,key);
            if (!arrived) {
                arrived=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,NULL);
                g_hash_table_insert(sync_barrier_returns,g_strdup(key),arrived);
            }
            uint64_t *thread=g_new(uint64_t,1);*thread=tp;
            g_hash_table_add(arrived,thread);
            if (s->participants && g_hash_table_size(arrived)==s->participants) {
                scope_emit("BARRIER_ALL_RETURNED",hart,tp,pc,s);
                if (LP_SCOPE_ROI_ACTIVE) LP_SCOPE_BARRIER(pc,s->generation,hart);
            }
            g_free(key);
        }
        s->active=false;
    }
    if (!s->active) {
        LPSyncOperation *op=g_hash_table_lookup(sync_operation_entries,&pc);
        if (op) {
            uint64_t ret=0,object=0,n=0;
            if (!scope_read(hart,1,&ret) || !scope_read(hart,3,&object) ||
                (op->kind==2 && !scope_read(hart,4,&n))) {
                sync_missing_registers++;return false;
            }
            lp_sync_enter(s,pc,ret,sp,object,n);s->kind=op->kind;
            if (s->kind==2) {
                if (!scope_read(hart,5,&s->cycle_address) ||
                    !scope_memory_word(s->cycle_address,&s->cycle_before)) sync_missing_registers++;
                char *key=g_strdup_printf("%"PRIx64":%"PRIx64":%"PRIx64,tp,pc,object);
                uint64_t *generation=g_hash_table_lookup(sync_barrier_generations,key);
                if (!generation) {generation=g_new0(uint64_t,1);g_hash_table_insert(sync_barrier_generations,g_strdup(key),generation);}
                s->generation=++*generation;g_free(key);
            }
            sync_entries++;scope_emit("ENTER",hart,tp,pc,s);
        }
    }
    return s->active;
}
static bool scope_load(void)
{
    if (!sync_operations_path) return true;
    gchar *text=NULL;GError *error=NULL;
    if (!g_file_get_contents(sync_operations_path,&text,NULL,&error)) {
        fprintf(stderr,"sync operation map: %s\n",error->message);g_error_free(error);return false;
    }
    sync_operations=g_array_new(FALSE,FALSE,sizeof(LPSyncOperation));
    sync_threads=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,g_free);
    sync_barrier_generations=g_hash_table_new_full(g_str_hash,g_str_equal,g_free,g_free);
    sync_barrier_returns=g_hash_table_new_full(g_str_hash,g_str_equal,g_free,(GDestroyNotify)g_hash_table_destroy);
    scope_register_value=g_byte_array_new();
    gchar **lines=g_strsplit(text,"\n",-1);
    for (unsigned i=0;lines[i];i++) {
        if (!*lines[i] || lines[i][0]=='#') continue;
        LPSyncOperation op;
        if (sscanf(lines[i],"%"SCNx64" %"SCNx64" %u",&op.begin,&op.end,&op.kind)!=3 || op.end<=op.begin) {
            g_strfreev(lines);g_free(text);return false;
        }
        g_array_append_val(sync_operations,op);
    }
    g_strfreev(lines);g_free(text);
    sync_operation_entries=g_hash_table_new(g_int64_hash,g_int64_equal);
    for(guint i=0;i<sync_operations->len;i++) {
        LPSyncOperation *op=&g_array_index(sync_operations,LPSyncOperation,i);
        g_hash_table_insert(sync_operation_entries,&op->begin,op);
    }
    char *path=g_build_filename(LP_SCOPE_TARGET_DIR,"sync-events.jsonl",NULL);
    sync_events=fopen(path,"w");g_free(path);return sync_events!=NULL;
}
static void scope_close(void)
{
    if (!sync_events) return;
    unsigned open=0;GHashTableIter iter;gpointer value;
    g_hash_table_iter_init(&iter,sync_threads);
    while(g_hash_table_iter_next(&iter,NULL,&value)) if (((LPSyncScope *)value)->active) open++;
    fprintf(sync_events,"{\"event\":\"COMPLETE\",\"entries\":%"PRIu64
       ",\"returns\":%"PRIu64",\"open_scopes_at_exit\":%u,\"missing_registers\":%"PRIu64
       ",\"protocol_conflicts\":%"PRIu64",\"roi_end_seen\":%s,\"limitation\":\"signal and cancellation unwinding not validated\"}\n",
       sync_entries,sync_returns,open,sync_missing_registers,sync_protocol_conflicts,LP_SCOPE_ROI_DONE?"true":"false");
    fclose(sync_events);sync_events=NULL;
}
