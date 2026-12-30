/* Passive QEMU W/S/E replay observer; no guest writes or forced synchronization. */
#include <glib.h>
#include <stdbool.h>
#include <stdint.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#ifndef VALIDATION_TEST
#include <qemu-plugin.h>
QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;
#include "tcg_tb.h"
static bool tcg_tb_bbv;
static GHashTable *tb_features;
static char *tb_feature_path;
#endif

typedef struct {uint64_t begin, end;} Range;
typedef struct {uint64_t pc, bb; bool excluded;} Instruction;
typedef struct {char kind; unsigned hart; uint64_t count;} Event;
static GMutex mutex;
static GArray *blocks, *excluded;
static GPtrArray *instructions;
static GHashTable *bbv, *raw_bbv;
static uint64_t spc, epc, scount, ecount, starget, etarget, app_begin, app_end, roi_end;
static uint64_t work[2], raw_work[2], warmup_work[2], warmup_raw[2], unmapped;
static bool seen_s, seen_e, order_error, measuring, roi_finished, privilege_ok[2];
static Event events[2];
static unsigned n_events;
static uint64_t boot_roi_begin;
static bool boot_roi_started = true, host_timing, host_time_ok = true;
static uint64_t host_wall_start_ns, host_wall_end_ns, host_cpu_start_ns, host_cpu_end_ns;

static uint64_t host_now_ns(clockid_t clock) {
    struct timespec value;
    if (clock_gettime(clock, &value)) { host_time_ok=false; return 0; }
    return (uint64_t)value.tv_sec*UINT64_C(1000000000)+(uint64_t)value.tv_nsec;
}

static void add(GHashTable *table,unsigned hart,uint64_t pc) {
    char key[64];g_snprintf(key,sizeof(key),"hart%u:0x%"PRIx64,hart,pc);
    uint64_t *v=g_hash_table_lookup(table,key);
    if(v)(*v)++;else {v=g_new(uint64_t,1);*v=1;g_hash_table_insert(table,g_strdup(key),v);}
}
static void record(char kind,unsigned hart,uint64_t count) {
    if(n_events<2)events[n_events++]=(Event){kind,hart,count};
    if (host_timing) {
        uint64_t wall=host_now_ns(CLOCK_MONOTONIC), cpu=host_now_ns(CLOCK_PROCESS_CPUTIME_ID);
        if(kind=='S'){host_wall_start_ns=wall;host_cpu_start_ns=cpu;}
        else {host_wall_end_ns=wall;host_cpu_end_ns=cpu;}
    }
}
static void log_phase(const char *phase,const uint64_t *effective,const uint64_t *raw) {
#ifndef VALIDATION_TEST
    fprintf(stderr,"EFFECTIVE_WORK_%s hart0=%"PRIu64" hart1=%"PRIu64" total=%"PRIu64" excluded=%"PRIu64" action=WARN_ONLY\n",phase,effective[0],effective[1],effective[0]+effective[1],raw[0]+raw[1]-effective[0]-effective[1]);
    fflush(stderr);
#else
    (void)phase;(void)effective;(void)raw;
#endif
}
static void observe(unsigned hart,Instruction *insn,bool user) {
    if(hart>=2||!user)return;
    uint64_t pc=insn->pc;
    if(roi_finished||pc<app_begin||pc>=app_end)return;
    if (!boot_roi_started) {
        if(pc!=boot_roi_begin)return;
        boot_roi_started=true;
    }
    if(pc==spc)scount++;
    if(pc==epc)ecount++;
    if(!seen_s&&pc==spc&&scount==starget) {
        seen_s=true;record('S',hart,scount);
        if(!seen_e)log_phase("WARMUP",warmup_work,warmup_raw);
        if(!seen_e)measuring=true;
    }
    if(!seen_e&&pc==epc&&ecount==etarget) {
        seen_e=true;record('E',hart,ecount);
        if(!seen_s)order_error=true;
        else log_phase("MEASUREMENT",work,raw_work);
        measuring=false;
    }
    if(pc==roi_end){roi_finished=true;measuring=false;return;}
    /* Same before-instruction interval as profiling: include S, exclude E. */
    if(!seen_s&&!seen_e) {
        warmup_raw[hart]++;
        if(!insn->excluded)warmup_work[hart]++;
        if(!insn->bb)unmapped++;
    }
    if(measuring) {
        raw_work[hart]++;add(raw_bbv,hart,insn->bb);
        if(!insn->bb)unmapped++;
        if(!insn->excluded){work[hart]++;add(bbv,hart,insn->bb);}
    }
}
static void init_vectors(void) {
    bbv=g_hash_table_new_full(g_str_hash,g_str_equal,g_free,g_free);
    raw_bbv=g_hash_table_new_full(g_str_hash,g_str_equal,g_free,g_free);
}

#ifndef VALIDATION_TEST
static FILE *output;
static char *validation_scope_dir;
#define LP_MAX_HARTS 2
#define LP_SCOPE_WORK() (work[0]+work[1]+warmup_work[0]+warmup_work[1])
#define LP_SCOPE_BARRIER(pc, generation, hart) ((void)(pc),(void)(generation),(void)(hart))
#define LP_SCOPE_ROI_ACTIVE (!roi_finished)
#define LP_SCOPE_ROI_DONE roi_finished
#define LP_SCOPE_TARGET_DIR validation_scope_dir
#include "sync_context.h"
static struct qemu_plugin_register *priv[2];
static GByteArray *privbuf[2];
static uint64_t number(const char *text) {
    char *end;uint64_t n=g_ascii_strtoull(text,&end,0);
    if(!*text||*end||*text=='-')g_error("invalid validator integer");
    return n;
}
static void read_ranges(const char *path,GArray *array,bool basic) {
    gchar *text=NULL;
    if(!g_file_get_contents(path,&text,NULL,NULL))g_error("cannot read validator map");
    gchar **lines=g_strsplit(text,"\n",-1);
    for(unsigned i=0;lines[i];i++) {
        char *line=g_strstrip(lines[i]);if(!*line||*line=='#')continue;
        gchar **a=g_strsplit_set(line,"\t ",-1);GPtrArray *v=g_ptr_array_new();
        for(unsigned j=0;a[j];j++)if(*a[j])g_ptr_array_add(v,a[j]);
        if(v->len<(basic?3U:2U))g_error("malformed validator map");
        Range r={number(g_ptr_array_index(v,0)),number(g_ptr_array_index(v,1))};
        if(r.begin>=r.end||(array->len&&g_array_index(array,Range,array->len-1).end>r.begin))g_error("overlapping/unsorted validator map");
        g_array_append_val(array,r);g_ptr_array_free(v,TRUE);g_strfreev(a);
    }
    g_strfreev(lines);g_free(text);
}
static uint64_t lookup(GArray *array,uint64_t pc) {
    size_t lo=0,hi=array->len;
    while(lo<hi) {
        size_t m=(lo+hi)/2;Range r=g_array_index(array,Range,m);
        if(pc<r.begin)hi=m;else if(pc>=r.end)lo=m+1;else return r.begin;
    }
    return 0;
}
static void vcpu_init(unsigned hart,void *unused) {
    (void)unused;if(hart>=2)return;
    GArray *regs=qemu_plugin_get_registers();
    for(guint i=0;i<regs->len;i++) {
        qemu_plugin_reg_descriptor *r=&g_array_index(regs,qemu_plugin_reg_descriptor,i);
        if(!strcmp(r->name,"priv")){priv[hart]=r->handle;break;}
    }
    scope_register_init(hart,regs);
    g_array_free(regs,TRUE);privbuf[hart]=g_byte_array_new();privilege_ok[hart]=priv[hart]!=NULL;
}
static void exec(unsigned hart,void *data) {
    if(hart>=2||!priv[hart])return;
    GByteArray *b=privbuf[hart];g_byte_array_set_size(b,0);
    if(!qemu_plugin_read_register(priv[hart],b)||!b->len) {
        g_mutex_lock(&mutex);privilege_ok[hart]=false;g_mutex_unlock(&mutex);return;
    }
    bool user=(b->data[0]&3)==0;
    g_mutex_lock(&mutex);
    Instruction observed=*(Instruction *)data;
    current_sync_context=user ? scope_observe(hart,observed.pc) : false;
    observed.excluded |= sync_context_apply && current_sync_context;
    observe(hart,&observed,user);g_mutex_unlock(&mutex);
}
static void translate(struct qemu_plugin_tb *tb,void *unused) {
    (void)unused;
    uint64_t tb_feature=0;
    if(tcg_tb_bbv){
        for(size_t i=0;i<qemu_plugin_tb_n_insns(tb);i++){
            uint64_t pc=qemu_plugin_insn_vaddr(qemu_plugin_tb_get_insn(tb,i));
            if(pc>=app_begin && pc<app_end){
                g_mutex_lock(&mutex);tb_feature=lp_tb_from_translation(tb_features,tb);g_mutex_unlock(&mutex);break;
            }
        }
    }
    for(size_t i=0;i<qemu_plugin_tb_n_insns(tb);i++) {
        struct qemu_plugin_insn *q=qemu_plugin_tb_get_insn(tb,i);uint64_t pc=qemu_plugin_insn_vaddr(q);
        if((pc<app_begin||pc>=app_end)&&pc!=roi_end)continue;
        Instruction *x=g_new0(Instruction,1);x->pc=pc;x->bb=tcg_tb_bbv?tb_feature:lookup(blocks,pc);x->excluded=lookup(excluded,pc)!=0;
        g_mutex_lock(&mutex);g_ptr_array_add(instructions,x);g_mutex_unlock(&mutex);
        qemu_plugin_register_vcpu_insn_exec_cb(q,exec,QEMU_PLUGIN_CB_R_REGS,x);
    }
}
static void print_vector(const char *name,GHashTable *table) {
    fprintf(output,"\"%s\":{",name);GHashTableIter it;gpointer key,value;bool first=true;
    g_hash_table_iter_init(&it,table);
    while(g_hash_table_iter_next(&it,&key,&value)) {
        fprintf(output,"%s\"%s\":%"PRIu64,first?"":",",(char *)key,*(uint64_t *)value);first=false;
    }
    fprintf(output,"}");
}
static void finish(void *unused) {
    (void)unused;g_mutex_lock(&mutex);
    scope_close();
    if(tb_features){lp_tb_export(tb_features,tb_feature_path);g_hash_table_destroy(tb_features);tb_features=NULL;}
    fprintf(output,"{\"bbv_source\":\"%s\",\"bbv_identity\":\"%s\",",tcg_tb_bbv?"tcg-tb":"static",tcg_tb_bbv?"riscv-tcg-tb-v1-content-sha256-64":"static-block-start-pc");
    bool time_valid=host_timing&&host_time_ok&&seen_s&&seen_e&&!order_error&&host_wall_end_ns>=host_wall_start_ns&&host_cpu_end_ns>=host_cpu_start_ns;
    fprintf(output,"\"host_timing\":{\"available\":%s,\"scope\":\"S-to-E host elapsed and process CPU nanoseconds; not target cycles\",\"wall_ns\":",time_valid?"true":"false");
    if(time_valid)fprintf(output,"%"PRIu64,host_wall_end_ns-host_wall_start_ns);else fprintf(output,"null");
    fprintf(output,",\"process_cpu_ns\":");
    if(time_valid)fprintf(output,"%"PRIu64,host_cpu_end_ns-host_cpu_start_ns);else fprintf(output,"null");
    fprintf(output,"},");
    fprintf(output,"\"schema_version\":1,\"start_pc\":%"PRIu64",\"end_pc\":%"PRIu64",\"start_target\":%"PRIu64",\"end_target\":%"PRIu64",",spc,epc,starget,etarget);
    fprintf(output,"\"start_hits\":%u,\"end_hits\":%u,\"order_error\":%s,\"counts_valid\":true,",seen_s?1:0,seen_e?1:0,order_error?"true":"false");
    fprintf(output,"\"user_privilege_available\":[%s,%s],\"unmapped_instructions\":%"PRIu64",",privilege_ok[0]?"true":"false",privilege_ok[1]?"true":"false",unmapped);
    fprintf(output,"\"effective_work_diagnostics\":{\"action\":\"WARN_ONLY\",\"population\":\"user-mode application PC range minus explicit ranges and operation-context exclusion\",\"interval\":\"warmup [W,S), measurement [S,E); before-instruction callbacks\",\"warmup_complete\":%s,\"measurement_complete\":%s,",seen_s&&!order_error?"true":"false",seen_s&&seen_e&&!order_error?"true":"false");
    fprintf(output,"\"warmup\":{\"effective_by_hart\":[%"PRIu64",%"PRIu64"],\"effective_total\":%"PRIu64",\"raw_user_app_by_hart\":[%"PRIu64",%"PRIu64"],\"excluded_total\":%"PRIu64"},",warmup_work[0],warmup_work[1],warmup_work[0]+warmup_work[1],warmup_raw[0],warmup_raw[1],warmup_raw[0]+warmup_raw[1]-warmup_work[0]-warmup_work[1]);
    fprintf(output,"\"measurement\":{\"effective_by_hart\":[%"PRIu64",%"PRIu64"],\"effective_total\":%"PRIu64",\"raw_user_app_by_hart\":[%"PRIu64",%"PRIu64"],\"excluded_total\":%"PRIu64"}},",work[0],work[1],work[0]+work[1],raw_work[0],raw_work[1],raw_work[0]+raw_work[1]-work[0]-work[1]);
    fprintf(output,"\"work\":[%"PRIu64",%"PRIu64"],\"raw_work\":[%"PRIu64",%"PRIu64"],\"events\":[",work[0],work[1],raw_work[0],raw_work[1]);
    for(unsigned i=0;i<n_events;i++)fprintf(output,"%s{\"kind\":\"%c\",\"hart\":%u,\"count\":%"PRIu64"}",i?",":"",events[i].kind,events[i].hart,events[i].count);
    fprintf(output,"],");print_vector("bbv",bbv);fprintf(output,",");print_vector("raw_bbv",raw_bbv);fprintf(output,"}\n");
    fclose(output);g_mutex_unlock(&mutex);
}
QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id,const qemu_info_t *info,int argc,char **argv) {
    (void)info;
    GHashTable *opts=g_hash_table_new_full(g_str_hash,g_str_equal,g_free,g_free);
    for(int i=0;i<argc;i++) {
        gchar **kv=g_strsplit(argv[i],"=",2);
        if(!kv[1])return -1;
        g_hash_table_insert(opts,g_strdup(kv[0]),g_strdup(kv[1]));g_strfreev(kv);
    }
    const char *source=g_hash_table_lookup(opts,"bbv-source");
    if(source && strcmp(source,"static") && strcmp(source,"tcg-tb"))return -1;
    tcg_tb_bbv=source && !strcmp(source,"tcg-tb");
    if((tcg_tb_bbv && g_hash_table_contains(opts,"blocks")) || (!tcg_tb_bbv && !g_hash_table_contains(opts,"blocks")))return -1;
    const char *required[]={"config","exclude","roi-end","out"};
    for(unsigned i=0;i<G_N_ELEMENTS(required);i++)if(!g_hash_table_contains(opts,required[i]))return -1;
    FILE *cfg=fopen(g_hash_table_lookup(opts,"config"),"r");if(!cfg)return -1;
    GHashTable *values=g_hash_table_new_full(g_str_hash,g_str_equal,g_free,g_free);char key[128],value[4096];
    while(fscanf(cfg,"%127s %4095s",key,value)==2) {
        if(g_hash_table_contains(values,key))return -1;
        g_hash_table_insert(values,g_strdup(key),g_strdup(value));
    }
    fclose(cfg);
    const char *keys[]={"app_begin","app_end","start_pc","end_pc","start_count","end_count","start_baseline","end_baseline","start_kind","end_kind"};
    for(unsigned i=0;i<G_N_ELEMENTS(keys);i++)if(!g_hash_table_contains(values,keys[i]))return -1;
    if(strcmp(g_hash_table_lookup(values,"start_kind"),"pc")||strcmp(g_hash_table_lookup(values,"end_kind"),"pc"))return -1;
    app_begin=number(g_hash_table_lookup(values,"app_begin"));app_end=number(g_hash_table_lookup(values,"app_end"));
    spc=number(g_hash_table_lookup(values,"start_pc"));epc=number(g_hash_table_lookup(values,"end_pc"));
    starget=number(g_hash_table_lookup(values,"start_count"));etarget=number(g_hash_table_lookup(values,"end_count"));
    scount=number(g_hash_table_lookup(values,"start_baseline"));ecount=number(g_hash_table_lookup(values,"end_baseline"));
    roi_end=number(g_hash_table_lookup(opts,"roi-end"));
    if(g_hash_table_contains(opts,"boot-roi-begin")) {
        boot_roi_begin=number(g_hash_table_lookup(opts,"boot-roi-begin"));boot_roi_started=false;
    }
    host_timing=g_strcmp0(g_hash_table_lookup(opts,"host-timing"),"true")==0;
    if(app_begin>=app_end||spc<app_begin||spc>=app_end||epc<app_begin||epc>=app_end||scount>=starget||ecount>=etarget)return -1;
    if(spc==epc&&(scount!=ecount||starget>=etarget))return -1;
    blocks=g_array_new(false,false,sizeof(Range));excluded=g_array_new(false,false,sizeof(Range));
    if(!tcg_tb_bbv)read_ranges(g_hash_table_lookup(opts,"blocks"),blocks,true);
    read_ranges(g_hash_table_lookup(opts,"exclude"),excluded,false);
    output=fopen(g_hash_table_lookup(opts,"out"),"wx");if(!output)return -1;
    if(g_hash_table_contains(opts,"sync-operations")) {
        sync_operations_path=g_strdup(g_hash_table_lookup(opts,"sync-operations"));
        sync_context_apply=true;
        validation_scope_dir=g_path_get_dirname(g_hash_table_lookup(opts,"out"));
        if(!scope_load())return -1;
    }
    if(tcg_tb_bbv){tb_features=lp_tb_registry_new();tb_feature_path=g_strconcat(g_hash_table_lookup(opts,"out"),".tb-features.jsonl",NULL);}
    init_vectors();instructions=g_ptr_array_new_with_free_func(g_free);
    qemu_plugin_register_vcpu_init_cb(id,vcpu_init,NULL);
    qemu_plugin_register_vcpu_tb_trans_cb(id,translate,NULL);
    qemu_plugin_register_atexit_cb(id,finish,NULL);
    g_hash_table_destroy(values);g_hash_table_destroy(opts);return 0;
}
#endif
