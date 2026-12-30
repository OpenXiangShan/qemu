/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Passive static-block or TB instruction graph and targeted poll collector. */
#include <qemu-plugin.h>
#include <glib.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
QEMU_PLUGIN_EXPORT int qemu_plugin_version=QEMU_PLUGIN_VERSION;
#include "dcfg_transition.h"
#include "dcfg_predicate.h"
#define HARTS 2
#define DEPTH 128

typedef struct {uint64_t begin,end,function;} Block;
typedef struct {uint64_t pc,block,function;uint32_t op;unsigned size,kind,poll,probe;void *behavior,*runtime;} Insn;
typedef struct {uint64_t return_pc,call_block,caller_function,caller_context;} Frame;
typedef struct {
    uint64_t id,pc,block,function,context; unsigned kind,size,depth,poll,probe;
    uint64_t episode,probe_episode;bool have,suspended;Frame frames[DEPTH];void *behavior,*runtime;
} Thread;
typedef struct {uint64_t thread,src,dst,context;unsigned kind;} Edge;
typedef struct {uint64_t thread,block;} Visit;
typedef struct {uint64_t thread,pc,address,episode;} LoadKey;
typedef struct {uint64_t value,probe_episode;} LastLoad;
typedef struct {uint64_t left,right,probe_episode;} LastTest;
typedef struct {uint64_t address,value,thread,pc,seq,probe_seq,probe_watchers;unsigned size;bool probe_watch;} Publication;
static GArray *blocks;
static GHashTable *instruction_nodes,*observed_pcs,*observed_entries,*entry_functions;
static bool instruction_mode;
static uint64_t code_changes;
static GHashTable *threads,*edges,*visits,*poll_pcs,*watched,*last_loads,*last_tests,*instruction_counts,*probe_pcs,*probe_reads,*probe_stores,*probe_tests;
static GPtrArray *allocated;
static GMutex mutex;
static struct qemu_plugin_register *priv[HARTS],*tp[HARTS],*gpr[HARTS][32];
static GByteArray *regbuf[HARTS];
static Thread *current[HARTS];
static FILE *memory_log;
static char *out_dir,*binary_hash;
static uint64_t roi_begin,roi_end,sequence,missing_regs,unknown_blocks,stack_errors;
static bool active,complete;

static guint edge_hash(gconstpointer p) {
    const Edge *e=p;return (guint)(e->thread^(e->src*131)^(e->dst*997)^(e->context*17)^e->kind);
}
static gboolean edge_equal(gconstpointer a,gconstpointer b) {
    const Edge *x=a,*y=b;return x->thread==y->thread&&x->src==y->src&&x->dst==y->dst&&x->context==y->context&&x->kind==y->kind;
}
static guint visit_hash(gconstpointer p) {const Visit *x=p;return (guint)(x->thread^(x->block*131));}
static gboolean visit_equal(gconstpointer a,gconstpointer b) {const Visit *x=a,*y=b;return x->thread==y->thread&&x->block==y->block;}
static guint load_hash(gconstpointer p) {const LoadKey *x=p;return (guint)(x->thread^(x->pc*17)^(x->address*131)^x->episode);}
static gboolean load_equal(gconstpointer a,gconstpointer b) {const LoadKey*x=a,*y=b;return x->thread==y->thread&&x->pc==y->pc&&x->address==y->address&&x->episode==y->episode;}
static uint64_t number(const char *s) {char *end;uint64_t n=g_ascii_strtoull(s,&end,0);if(!*s||*end||*s=='-')g_error("invalid integer");return n;}
static bool read_reg(unsigned h,struct qemu_plugin_register *reg,uint64_t *v) {
    if(!reg)return false;
    GByteArray *b=regbuf[h];g_byte_array_set_size(b,0);
    if(!qemu_plugin_read_register(reg,b)||!b->len||b->len>8)return false;
    *v=0;for(unsigned i=0;i<b->len;i++)*v|=(uint64_t)b->data[i]<<(8*i);return true;
}
static Block *block_at(uint64_t pc) {
    size_t lo=0,hi=blocks->len;
    while(lo<hi){size_t m=(lo+hi)/2;Block*b=&g_array_index(blocks,Block,m);if(pc<b->begin)hi=m;else if(pc>=b->end)lo=m+1;else return b;}return NULL;
}
static void edge_add(Thread*t,uint64_t src,uint64_t dst,uint64_t ctx,unsigned kind) {
    Edge key={t->id,src,dst,ctx,kind};uint64_t *n=g_hash_table_lookup(edges,&key);
    if(!n){Edge*k=g_memdup2(&key,sizeof(key));n=g_new0(uint64_t,1);g_hash_table_insert(edges,k,n);}(*n)++;
}
static void visit_add(Thread*t,uint64_t block) {
    Visit key={t->id,block};uint64_t*n=g_hash_table_lookup(visits,&key);
    if(!n){Visit*k=g_memdup2(&key,sizeof(key));n=g_new0(uint64_t,1);g_hash_table_insert(visits,k,n);}(*n)++;
}
static const char *edge_name(unsigned k) {
    switch(k){case 1:return "call";case 2:return "return";case 3:return "tail_call";case 4:return "resume";case 5:return "discontinuity";case 6:return "call_return";default:return "flow";}
}
static void poll_event(const char *event,Thread*t,const Insn*x) {
    fprintf(memory_log,"{\"event\":\"%s\",\"seq\":%"PRIu64",\"thread_id\":\"0x%"PRIx64"\",\"loop_id\":%u,\"episode\":%"PRIu64",\"pc\":\"0x%"PRIx64"\"}\n",event,++sequence,t->id,t->poll,t->episode,x->pc);
}
#include "dcfg_probe.h"
#include "dcfg_behavior.h"
#include "dcfg_runtime.h"
static void init(unsigned hart,void *unused) {
    (void)unused;if(hart>=HARTS)return;
    GArray *regs=qemu_plugin_get_registers();
    for(guint i=0;i<regs->len;i++){
        qemu_plugin_reg_descriptor*r=&g_array_index(regs,qemu_plugin_reg_descriptor,i);
        int reg=lp_dcfg_register_number(r->name);
        if(reg>0)gpr[hart][reg]=r->handle;
        if(!strcmp(r->name,"priv"))priv[hart]=r->handle;
        if(reg==4)tp[hart]=r->handle;
    }
    g_array_free(regs,TRUE);regbuf[hart]=g_byte_array_new();
}
static void exec(unsigned hart,void *data) {
    if(hart>=HARTS)return;
    Insn*x=data;uint64_t mode,id;
    g_mutex_lock(&mutex);
    if(!read_reg(hart,priv[hart],&mode)||!read_reg(hart,tp[hart],&id)){
        if(active)missing_regs++;
        g_mutex_unlock(&mutex);return;
    }
    if((mode&3)!=0){
        if(current[hart])current[hart]->suspended=true;
        current[hart]=NULL;
        g_mutex_unlock(&mutex);return;
    }
    if(x->pc==roi_begin&&!complete)active=true;
    if(x->pc==roi_end&&active){active=false;complete=true;}
    if(!active){g_mutex_unlock(&mutex);return;}
    if(!id){missing_regs++;g_mutex_unlock(&mutex);return;}
    Thread*t=g_hash_table_lookup(threads,&id);
    if(!t){
        if(probe_only&&!probe_state_room()){current[hart]=NULL;g_mutex_unlock(&mutex);return;}
        uint64_t*k=g_new(uint64_t,1);*k=id;t=g_new0(Thread,1);t->id=id;g_hash_table_insert(threads,k,t);
    }
    for(unsigned other=0;other<HARTS;other++) {
        if(other!=hart && current[other]==t)current[other]=NULL;
    }
    current[hart]=t;
    if(probe_only){
        probe_exec(hart,t,x);
        t->pc=x->pc;t->function=x->function;t->have=true;
        g_mutex_unlock(&mutex);return;
    }
    if(rt_sites){
        rt_exec(hart,t,x);
        t->pc=x->pc;t->suspended=false;
        g_mutex_unlock(&mutex);return;
    }
    if(x->behavior||t->behavior)behavior_exec(hart,t,x);
    if(instruction_mode){
        if(lp_dcfg_observed_entry(t->have,t->kind,t->function,x->function,
                g_hash_table_contains(entry_functions,&x->function))){
            uint64_t *saved=g_new(uint64_t,1);*saved=x->pc;
            g_hash_table_add(observed_entries,saved);
            saved=g_new(uint64_t,1);*saved=x->function;g_hash_table_add(entry_functions,saved);
        }
        uint64_t *saved=g_new(uint64_t,1);*saved=x->pc;
        g_hash_table_add(observed_pcs,saved);
    }
    Visit ikey={t->id,x->block};uint64_t *icount=g_hash_table_lookup(instruction_counts,&ikey);
    if(!icount){Visit *saved=g_memdup2(&ikey,sizeof(ikey));icount=g_new0(uint64_t,1);g_hash_table_insert(instruction_counts,saved,icount);}(*icount)++;
    probe_exec(hart,t,x);
    if(t->poll&&t->poll!=x->poll){poll_event("POLL_EXIT",t,x);t->poll=0;}
    if(x->poll&&t->poll!=x->poll){t->poll=x->poll;t->episode++;poll_event("POLL_ENTER",t,x);}
    if(x->poll) {
        unsigned left,right;bool equal;int64_t offset;
        if(lp_poll_branch(x->op,x->size,&left,&right,&equal,&offset)) {
            uint64_t lv=0,rv=0;
            if((left&&!read_reg(hart,gpr[hart][left],&lv))||(right&&!read_reg(hart,gpr[hart][right],&rv)))missing_regs++;
            else {
                LoadKey key={t->id,x->pc,0,t->episode};LastTest *last=g_hash_table_lookup(last_tests,&key);
                if(!last||last->left!=lv||last->right!=rv) {
                if(!last){LoadKey *saved=g_memdup2(&key,sizeof(key));last=g_new0(LastTest,1);g_hash_table_insert(last_tests,saved,last);}
                uint64_t next=((lv==rv)==equal)?x->pc+offset:x->pc+x->size;
                bool staying=GPOINTER_TO_UINT(g_hash_table_lookup(poll_pcs,&next))==x->poll;
                fprintf(memory_log,"{\"event\":\"POLL_TEST\",\"seq\":%"PRIu64",\"thread_id\":\"0x%"PRIx64"\",\"loop_id\":%u,\"episode\":%"PRIu64",\"pc\":\"0x%"PRIx64"\",\"left_register\":%u,\"right_register\":%u,\"left_value\":\"0x%"PRIx64"\",\"right_value\":\"0x%"PRIx64"\",\"continues\":%s,\"next_pc\":\"0x%"PRIx64"\"}\n",++sequence,t->id,x->poll,t->episode,x->pc,left,right,lv,rv,staying?"true":"false",next);
                last->left=lv;last->right=rv;
                }
            }
        }
    }
    bool entering=!t->have||t->block!=x->block||x->pc==x->block;
    if(entering){
        if(t->have){
            unsigned kind=lp_dcfg_edge_kind(t->kind,t->pc,t->size,x->pc,t->suspended,t->function!=x->function);
            uint64_t context=t->context;
            if(kind==1){
                if(t->depth>=DEPTH)stack_errors++;
                else {t->frames[t->depth++]=(Frame){t->pc+t->size,t->block,t->function,t->context};t->context=(t->context*1099511628211ULL)^t->pc;}
            } else if(kind==2){
                if(t->depth){Frame*f=&t->frames[t->depth-1];
                    if(f->return_pc==x->pc){edge_add(t,f->call_block,x->block,f->caller_context,6);t->context=f->caller_context;t->depth--;}
                    else {
                        stack_errors++;
                        if(stack_errors<=20)fprintf(memory_log,
                           "{\"event\":\"CONTEXT_GAP\",\"seq\":%"PRIu64",\"thread_id\":\"0x%"PRIx64"\",\"pc\":\"0x%"PRIx64"\",\"previous_pc\":\"0x%"PRIx64"\",\"expected_return\":\"0x%"PRIx64"\",\"depth\":%u}\n",
                           ++sequence,t->id,x->pc,t->pc,f->return_pc,t->depth);
                    }
                }
            }
            edge_add(t,t->block,x->block,context,kind);
        }
        visit_add(t,x->block);
    }
    t->have=true;t->pc=x->pc;t->block=x->block;t->function=x->function;t->kind=x->kind;t->size=x->size;t->suspended=false;
    g_mutex_unlock(&mutex);
}
static void outside(unsigned hart,void *unused) {
    (void)unused;if(hart>=HARTS)return;g_mutex_lock(&mutex);if(current[hart])current[hart]->suspended=true;g_mutex_unlock(&mutex);
}
static void memory(unsigned hart,qemu_plugin_meminfo_t info,uint64_t address,void *data) {
    if(hart>=HARTS)return;
    Insn*x=data;g_mutex_lock(&mutex);
    Thread*t=current[hart];if(!active||!t||t->pc!=x->pc){g_mutex_unlock(&mutex);return;}
    if(probe_only&&probe_truncated){
        ProbeSummary *s=probe_summary(x->probe);
        if(s){if(qemu_plugin_mem_is_store(info))s->stores++;else s->reads++;}
        g_mutex_unlock(&mutex);return;
    }
    qemu_plugin_mem_value v=qemu_plugin_mem_get_value(info);uint64_t value=0;unsigned width=0;
    switch(v.type){case QEMU_PLUGIN_MEM_VALUE_U8:value=v.data.u8;width=1;break;case QEMU_PLUGIN_MEM_VALUE_U16:value=v.data.u16;width=2;break;case QEMU_PLUGIN_MEM_VALUE_U32:value=v.data.u32;width=4;break;case QEMU_PLUGIN_MEM_VALUE_U64:value=v.data.u64;width=8;break;default:if(rt_sites)behavior_dropped++;g_mutex_unlock(&mutex);return;}
    bool store=qemu_plugin_mem_is_store(info);
    if(rt_sites){
        rt_memory(t,x,address,value,width,store);
        g_mutex_unlock(&mutex);return;
    }
    Publication*publication=g_hash_table_lookup(watched,&address);
    if(!publication&&!store&&x->poll){
        uint64_t *saved=g_new(uint64_t,1);*saved=address;publication=g_new0(Publication,1);publication->address=address;g_hash_table_insert(watched,saved,publication);
    }
    if(x->behavior && ((BehaviorSite*)x->behavior)->role==B_ADDRESS)behavior_address(t,x,address);
    probe_memory(t,x,address,value,width,store,NULL);
    if(!store&&x->poll){
        if(!publication){uint64_t*k=g_new(uint64_t,1);*k=address;publication=g_new0(Publication,1);publication->address=address;g_hash_table_insert(watched,k,publication);}
        LoadKey key={t->id,x->pc,address,t->episode};LastLoad*last=g_hash_table_lookup(last_loads,&key);
        if(!last||last->value!=value){
            if(!last){LoadKey*k=g_memdup2(&key,sizeof(key));last=g_new0(LastLoad,1);g_hash_table_insert(last_loads,k,last);}last->value=value;
            bool matched=publication->seq&&publication->value==value&&publication->size==width;
            fprintf(memory_log,"{\"event\":\"POLL_READ\",\"seq\":%"PRIu64",\"thread_id\":\"0x%"PRIx64"\",\"loop_id\":%u,\"episode\":%"PRIu64",\"pc\":\"0x%"PRIx64"\",\"address\":\"0x%"PRIx64"\",\"value\":\"0x%"PRIx64"\",\"size\":%u,\"writer_thread_id\":\"0x%"PRIx64"\",\"writer_pc\":\"0x%"PRIx64"\",\"writer_seq\":%"PRIu64"}\n",++sequence,t->id,x->poll,t->episode,x->pc,address,value,width,matched?publication->thread:0,matched?publication->pc:0,matched?publication->seq:0);
        }
    } else if(store&&publication){
        publication->value=value;publication->thread=t->id;publication->pc=x->pc;publication->seq=++sequence;publication->size=width;
        fprintf(memory_log,"{\"event\":\"POLL_WRITE\",\"seq\":%"PRIu64",\"thread_id\":\"0x%"PRIx64"\",\"pc\":\"0x%"PRIx64"\",\"address\":\"0x%"PRIx64"\",\"value\":\"0x%"PRIx64"\",\"size\":%u}\n",sequence,t->id,x->pc,address,value,width);
    }
    if(store&&!probe_truncated){
        Publication *p=g_hash_table_lookup(probe_watched,&address);
        if(p){
            p->value=value;p->thread=t->id;p->pc=x->pc;p->size=width;
            probe_publication(t,x,p);
        }
    }
    g_mutex_unlock(&mutex);
}
static unsigned control_kind(uint32_t op,unsigned size) {
    if(size==4){unsigned code=op&127,rd=(op>>7)&31,rs1=(op>>15)&31;
        if(code==0x6f||code==0x67){if(rd==1||rd==5)return 1;if(code==0x67&&(rs1==1||rs1==5)&&(op>>20)==0)return 2;}
    } else {unsigned q=op&3,f=(op>>13)&7;
        if(q==2&&f==4&&(op&0x7c)==0){unsigned rs1=(op>>7)&31;if(op&0x1000)return rs1?1:0;return rs1==1||rs1==5?2:0;}
    }return 0;
}
static void translate(struct qemu_plugin_tb *tb,void *unused) {
    (void)unused;bool instrumented=false;
    for(size_t i=0;i<qemu_plugin_tb_n_insns(tb);i++){
        struct qemu_plugin_insn*q=qemu_plugin_tb_get_insn(tb,i);uint64_t pc=qemu_plugin_insn_vaddr(q);Block*b=block_at(pc);
        if(!b){
            qemu_plugin_register_vcpu_insn_exec_cb(q,outside,QEMU_PLUGIN_CB_NO_REGS,NULL);
            continue;
        }
        instrumented=true;Insn*x=g_new0(Insn,1);x->pc=pc;x->block=instruction_mode?pc:b->begin;x->function=b->function;x->size=qemu_plugin_insn_size(q);
        uint8_t bytes[4]={0};if(x->size>4||qemu_plugin_insn_data(q,bytes,x->size)!=x->size){g_free(x);continue;}
        for(unsigned j=0;j<x->size;j++)x->op|=(uint32_t)bytes[j]<<(8*j);
        x->kind=control_kind(x->op,x->size);
        x->poll=GPOINTER_TO_UINT(g_hash_table_lookup(poll_pcs,&pc));
        if(behavior_sites)x->behavior=g_hash_table_lookup(behavior_sites,&pc);
        x->probe=GPOINTER_TO_UINT(g_hash_table_lookup(probe_pcs,&pc));
        g_mutex_lock(&mutex);
        if(rt_sites)x->runtime=rt_site(pc);
        else if(instruction_mode&&!probe_only){
            Insn *prior=g_hash_table_lookup(instruction_nodes,&pc);
            if(prior&&(prior->op!=x->op||prior->size!=x->size||prior->function!=x->function))code_changes++;
            if(!prior){uint64_t *saved=g_new(uint64_t,1);*saved=pc;g_hash_table_insert(instruction_nodes,saved,x);}
        }
        g_ptr_array_add(allocated,x);g_mutex_unlock(&mutex);
        qemu_plugin_register_vcpu_insn_exec_cb(q,exec,QEMU_PLUGIN_CB_R_REGS,x);
        RtSite *site=x->runtime;
        if(!rt_sites || (site && site->load))
            qemu_plugin_register_vcpu_mem_cb(q,memory,QEMU_PLUGIN_CB_NO_REGS,QEMU_PLUGIN_MEM_RW,x);
        else if(rt_has_polls || (site && site->loop && site->loop->kind==RT_COMPUTE && site->loop->pc==pc))
            qemu_plugin_register_vcpu_mem_cb(q,memory,QEMU_PLUGIN_CB_NO_REGS,QEMU_PLUGIN_MEM_W,x);
    }
    if(!instrumented)qemu_plugin_register_vcpu_tb_exec_cb(tb,outside,QEMU_PLUGIN_CB_NO_REGS,NULL);
}
static void finish(void *unused) {
    (void)unused;g_mutex_lock(&mutex);
    if(rt_sites){rt_finish();g_mutex_unlock(&mutex);return;}
    char *path=g_build_filename(out_dir,"dcfg.json",NULL);FILE*f=fopen(path,"w");g_free(path);
    if(!f)g_error("cannot write DCFG");
    fprintf(f,"{\"schema_version\":1,\"binary_sha256\":\"%s\",\"complete\":%s,\"edge_coverage\":\"%s\",\"thread_identity\":\"guest TLS tp within single target process contract\",\"missing_registers\":%"PRIu64",\"unknown_blocks\":%"PRIu64",\"call_stack_diagnostics\":%"PRIu64",\"edges\":[",binary_hash,complete?"true":"false",probe_only?"not_collected":"all_control_flow",missing_regs,unknown_blocks,stack_errors);
    /* The header opened edges; prepend no artificial static transfers here. */
    GHashTableIter iter;gpointer key,val;bool first=true;g_hash_table_iter_init(&iter,edges);
    while(g_hash_table_iter_next(&iter,&key,&val)){
        Edge*e=key;fprintf(f,"%s{\"src\":\"0x%"PRIx64"\",\"dst\":\"0x%"PRIx64"\",\"kind\":\"%s\",\"thread_id\":\"0x%"PRIx64"\",\"context\":\"0x%"PRIx64"\",\"count\":%"PRIu64"}",first?"":",",e->src,e->dst,edge_name(e->kind),e->thread,e->context,*(uint64_t*)val);first=false;
    }
    fprintf(f,"],\"collection_mode\":\"%s\",\"code_changes\":%"PRIu64",\"nodes\":[",probe_only?"probe_only":instruction_mode?"instruction":"static",code_changes);
    first=true;g_hash_table_iter_init(&iter,instruction_nodes);
    while(g_hash_table_iter_next(&iter,&key,&val)){
        Insn*x=val;if(!g_hash_table_contains(observed_pcs,key))continue;
        fprintf(f,"%s{\"id\":\"0x%"PRIx64"\",\"begin\":\"0x%"PRIx64"\",\"end\":\"0x%"PRIx64"\",\"function\":\"0x%"PRIx64"\",\"instruction_pcs\":[\"0x%"PRIx64"\"],\"terminator_pc\":\"0x%"PRIx64"\",\"opcode\":\"0x%x\",\"size\":%u}",first?"":",",x->pc,x->pc,x->pc+x->size,x->function,x->pc,x->pc,x->op,x->size);first=false;
    }
    fprintf(f,"],\"entry_nodes\":[");first=true;g_hash_table_iter_init(&iter,observed_entries);
    while(g_hash_table_iter_next(&iter,&key,&val)){fprintf(f,"%s\"0x%"PRIx64"\"",first?"":",",*(uint64_t*)key);first=false;}
    fprintf(f,"],\"visits\":[");first=true;g_hash_table_iter_init(&iter,visits);
    while(g_hash_table_iter_next(&iter,&key,&val)){Visit*v=key;fprintf(f,"%s{\"block\":\"0x%"PRIx64"\",\"thread_id\":\"0x%"PRIx64"\",\"count\":%"PRIu64"}",first?"":",",v->block,v->thread,*(uint64_t*)val);first=false;}
    fprintf(f,"],\"instruction_count_semantics\":\"user_target_instruction_callbacks\",\"instruction_counts\":[");first=true;
    g_hash_table_iter_init(&iter,instruction_counts);
    while(g_hash_table_iter_next(&iter,&key,&val)){Visit *v=key;fprintf(f,"%s{\"block\":\"0x%"PRIx64"\",\"thread_id\":\"0x%"PRIx64"\",\"count\":%"PRIu64"}",first?"":",",v->block,v->thread,*(uint64_t*)val);first=false;}
    fprintf(f,"],\"semantic_coverage\":\"STATIC_POLL_AND_REQUESTED_PROBE_ONLY\",\"probe_dropped_events\":%"PRIu64"}\n",probe_dropped);fclose(f);
    uint64_t open_probes=0;g_hash_table_iter_init(&iter,threads);
    while(g_hash_table_iter_next(&iter,&key,&val)){Thread *t=val;if(t->probe)open_probes++;}
    if(probe_summaries)for(guint i=1;i<probe_summaries->len;i++){
        ProbeSummary *s=&g_array_index(probe_summaries,ProbeSummary,i);
        fprintf(memory_log,"{\"event\":\"PROBE_SUMMARY\",\"seq\":%"PRIu64",\"probe_id\":%u,\"instructions\":%"PRIu64",\"reads\":%"PRIu64",\"stores\":%"PRIu64",\"tests\":%"PRIu64"}\n",++sequence,i,s->instructions,s->reads,s->stores,s->tests);
    }
    probe_history_receipts();
    behavior_finish();
    fprintf(memory_log,"{\"event\":\"COMPLETE\",\"behavior_dropped\":%"PRIu64",\"roi_end_seen\":%s,\"missing_registers\":%"PRIu64",\"call_stack_diagnostics\":%"PRIu64",\"probe_dropped_events\":%"PRIu64",\"open_probe_episodes\":%"PRIu64",\"probe_truncated\":%s,\"probe_limit_reason\":\"%s\",\"probe_events\":%"PRIu64",\"probe_state_entries\":%"PRIu64"}\n",behavior_dropped,complete?"true":"false",missing_regs,stack_errors,probe_dropped,open_probes,probe_truncated?"true":"false",probe_limit_reason,probe_events,probe_state_entries);fclose(memory_log);g_mutex_unlock(&mutex);
}
QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id,const qemu_info_t *info,int argc,char **argv) {
    if(!info->system_emulation||!g_str_has_prefix(info->target_name,"riscv"))return -1;
    const char*block_path=NULL,*poll_path=NULL,*probe_path=NULL,*function_path=NULL,*probe_load_path=NULL,*probe_test_path=NULL;
    const char *runtime_path=NULL;
    for(int i=0;i<argc;i++){gchar**kv=g_strsplit(argv[i],"=",2);if(!kv[1])return -1;
        if(!strcmp(kv[0],"mode")){if(strcmp(kv[1],"instruction"))return -1;instruction_mode=true;}
        else if(!strcmp(kv[0],"functions"))function_path=g_strdup(kv[1]);
        else if(!strcmp(kv[0],"blocks"))block_path=g_strdup(kv[1]);else if(!strcmp(kv[0],"polls"))poll_path=g_strdup(kv[1]);
        else if(!strcmp(kv[0],"runtime-plan")){if(runtime_path)return -1;runtime_path=g_strdup(kv[1]);}
        else if(!strcmp(kv[0],"behavior-pcs")){if(behavior_sites||!behavior_init(kv[1]))return -1;}
        else if(!strcmp(kv[0],"probe-pcs"))probe_path=g_strdup(kv[1]);
        else if(!strcmp(kv[0],"probe-events-limit"))probe_limit=number(kv[1]);
        else if(!strcmp(kv[0],"probe-state-limit"))probe_state_limit=number(kv[1]);
        else if(!strcmp(kv[0],"probe-address-limit"))probe_address_limit=number(kv[1]);
        else if(!strcmp(kv[0],"probe-load-pcs"))probe_load_path=g_strdup(kv[1]);
        else if(!strcmp(kv[0],"probe-test-pcs"))probe_test_path=g_strdup(kv[1]);
        else if(!strcmp(kv[0],"probe-only")){if(strcmp(kv[1],"true"))return -1;probe_only=true;}
        else if(!strcmp(kv[0],"out"))out_dir=g_strdup(kv[1]);else if(!strcmp(kv[0],"binary-hash"))binary_hash=g_strdup(kv[1]);
        else if(!strcmp(kv[0],"roi-begin"))roi_begin=number(kv[1]);else if(!strcmp(kv[0],"roi-end"))roi_end=number(kv[1]);else return -1;
        g_strfreev(kv);
    }
    if(!probe_limit||!probe_state_limit||!probe_address_limit||(probe_only&&(!probe_path||poll_path)))return -1;
    if(instruction_mode){if(block_path||!function_path)return -1;block_path=function_path;}
    else if(function_path)return -1;
    if(!block_path||!out_dir||!binary_hash||strlen(binary_hash)!=64||!roi_begin||!roi_end)return -1;
    entry_functions=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,NULL);
    instruction_nodes=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,NULL);
    observed_pcs=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,NULL);
    observed_entries=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,NULL);
    g_mkdir_with_parents(out_dir,0755);blocks=g_array_new(false,false,sizeof(Block));FILE*f=fopen(block_path,"r");if(!f)return -1;
    Block b;while(fscanf(f,"%"SCNx64" %"SCNx64" %"SCNx64,&b.begin,&b.end,&b.function)==3){if(b.end<=b.begin||(blocks->len&&g_array_index(blocks,Block,blocks->len-1).end>b.begin))return -1;g_array_append_val(blocks,b);}fclose(f);
    threads=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,g_free);edges=g_hash_table_new_full(edge_hash,edge_equal,g_free,g_free);visits=g_hash_table_new_full(visit_hash,visit_equal,g_free,g_free);
    poll_pcs=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,NULL);watched=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,g_free);last_loads=g_hash_table_new_full(load_hash,load_equal,g_free,g_free);last_tests=g_hash_table_new_full(load_hash,load_equal,g_free,g_free);allocated=g_ptr_array_new_with_free_func(g_free);
    instruction_counts=g_hash_table_new_full(visit_hash,visit_equal,g_free,g_free);
    probe_pcs=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,NULL);
    probe_reads=g_hash_table_new_full(load_hash,load_equal,g_free,g_free);probe_stores=g_hash_table_new_full(load_hash,load_equal,g_free,g_free);probe_tests=g_hash_table_new_full(load_hash,load_equal,g_free,g_free);
    probe_histories=g_hash_table_new_full(load_hash,load_equal,g_free,g_free);
    probe_watched=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,g_free);
    probe_load_pcs=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,NULL);
    probe_test_pcs=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,NULL);
    probe_summaries=g_array_new(false,true,sizeof(ProbeSummary));g_array_set_size(probe_summaries,1);
    if(probe_path){f=fopen(probe_path,"r");if(!f)return -1;uint64_t pc;unsigned loop;while(fscanf(f,"%"SCNx64" %u",&pc,&loop)==2){if(!loop||loop>65535)return -1;if(loop>=probe_summaries->len)g_array_set_size(probe_summaries,loop+1);uint64_t *saved=g_new(uint64_t,1);*saved=pc;g_hash_table_insert(probe_pcs,saved,GUINT_TO_POINTER(loop));}fclose(f);}
    const char *paths[2]={probe_load_path,probe_test_path};
    GHashTable *tables[2]={probe_load_pcs,probe_test_pcs};
    for(unsigned i=0;i<2;i++)if(paths[i]){
        f=fopen(paths[i],"r");if(!f)return -1;uint64_t pc;unsigned loop;
        while(fscanf(f,"%"SCNx64" %u",&pc,&loop)==2){
            if(!loop||GPOINTER_TO_UINT(g_hash_table_lookup(probe_pcs,&pc))!=loop)return -1;
            uint64_t *saved=g_new(uint64_t,1);*saved=pc;g_hash_table_insert(tables[i],saved,GUINT_TO_POINTER(loop));
        }fclose(f);
    }
    probe_load_filter=probe_load_path!=NULL;probe_test_filter=probe_test_path!=NULL;
    if(poll_path){f=fopen(poll_path,"r");if(!f)return -1;uint64_t pc;unsigned loop;while(fscanf(f,"%"SCNx64" %u",&pc,&loop)==2){uint64_t*k=g_new(uint64_t,1);*k=pc;g_hash_table_insert(poll_pcs,k,GUINT_TO_POINTER(loop));}fclose(f);}
    if(runtime_path){
        if(!instruction_mode || probe_path || poll_path || behavior_sites || !rt_init(runtime_path))return -1;
    }else{
        char *path=g_build_filename(out_dir,"poll-events.jsonl",NULL);
        memory_log=fopen(path,"w");g_free(path);if(!memory_log)return -1;
    }
    g_mutex_init(&mutex);qemu_plugin_register_vcpu_init_cb(id,init,NULL);qemu_plugin_register_vcpu_tb_trans_cb(id,translate,NULL);qemu_plugin_register_atexit_cb(id,finish,NULL);return 0;
}
