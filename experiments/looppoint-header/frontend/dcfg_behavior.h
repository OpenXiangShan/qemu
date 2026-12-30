/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Optional thread-local observations for validation only. No map decisions here. */
typedef struct {
    unsigned role;
    uint64_t failures, successes, gaps;
} BehaviorSite;
typedef struct {
    uint64_t pc, next, sp, object;
    BehaviorSite *site;
} Pending;
typedef struct {
    Pending cond, syscall, sc;
    GHashTable *addresses;
} BehaviorThread;
typedef struct { uint64_t last, samples, changes; } AddressStats;
enum { B_COND=1, B_SIGNAL, B_SYSCALL, B_TEST, B_SC, B_ADDRESS };
static GHashTable *behavior_sites, *behavior_threads;
static uint64_t behavior_events, behavior_dropped;

static bool behavior_init(const char *path)
{
    FILE *f=fopen(path,"r");
    if (!f) return false;
    behavior_sites=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,g_free);
    behavior_threads=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,g_free);
    uint64_t pc;
    unsigned role;
    int n;
    while ((n=fscanf(f,"%"SCNx64" %u",&pc,&role))==2) {
        if (role<B_COND || role>B_ADDRESS || g_hash_table_contains(behavior_sites,&pc)) {
            fclose(f); return false;
        }
        BehaviorSite *s=g_new0(BehaviorSite,1);
        s->role=role;
        g_hash_table_insert(behavior_sites,g_memdup2(&pc,sizeof(pc)),s);
    }
    fclose(f);
    return n==EOF;
}
static void behavior_emit(const char *kind,uint64_t tid,uint64_t pc,uint64_t a,uint64_t b,uint64_t c)
{
    if (behavior_events>=100000) {behavior_dropped++;return;}
    behavior_events++;
    fprintf(memory_log,"{\"event\":\"BEHAVIOR\",\"seq\":%"PRIu64",\"kind\":\"%s\",\"thread_id\":\"0x%"PRIx64
            "\",\"pc\":\"0x%"PRIx64"\",\"a\":%"PRIu64",\"b\":%"PRIu64",\"c\":%"PRIu64"}\n",
            ++sequence,kind,tid,pc,a,b,c);
}
static uint64_t behavior_reg(unsigned hart,unsigned reg)
{
    uint64_t v=0;
    if (reg && !read_reg(hart,gpr[hart][reg],&v)) behavior_dropped++;
    return v;
}
static void behavior_exec(unsigned h,Thread *t,Insn *x)
{
    BehaviorThread *bt=t->behavior;
    BehaviorSite *s=x->behavior;
    if (!bt) {
        if (!s) return;
        bt=g_new0(BehaviorThread,1);
        g_hash_table_insert(behavior_threads,g_memdup2(&t->id,sizeof(t->id)),bt);
        t->behavior=bt;
    }
    if (bt->sc.site) {
        Pending *p=&bt->sc;
        if (x->pc!=p->next) p->site->gaps++;
        else if (behavior_reg(h,p->object)) p->site->failures++;
        else p->site->successes++;
        p->site=NULL;
    }
    Pending *pending[]={&bt->syscall,&bt->cond};
    for (unsigned i=0;i<2;i++) {
        Pending *p=pending[i];
        if (p->site && x->pc==p->next && behavior_reg(h,2)==p->sp) {
            behavior_emit("RETURN",t->id,p->pc,behavior_reg(h,10),p->object,0);
            p->site=NULL;
        }
    }
    if (!s) return;
    if (s->role==B_TEST) {
        unsigned l,r; bool eq; int64_t off;
        if (!lp_poll_branch(x->op,x->size,&l,&r,&eq,&off)) {behavior_dropped++;return;}
        behavior_emit("TEST",t->id,x->pc,behavior_reg(h,l),behavior_reg(h,r),0);
    } else if (s->role==B_SC) {
        bt->sc=(Pending){x->pc,x->pc+x->size,0,(x->op>>7)&31,s};
    } else if (s->role==B_SIGNAL) {
        behavior_emit("SIGNAL",t->id,x->pc,behavior_reg(h,10),0,0);
    } else if (s->role==B_COND || s->role==B_SYSCALL) {
        Pending *p=s->role==B_COND?&bt->cond:&bt->syscall;
        if (p->site) behavior_dropped++;
        uint64_t obj=behavior_reg(h,10);
        *p=(Pending){x->pc,x->pc+x->size,behavior_reg(h,2),obj,s};
        if (s->role==B_COND) behavior_emit("COND",t->id,x->pc,obj,behavior_reg(h,11),0);
        else behavior_emit("SYSCALL",t->id,x->pc,behavior_reg(h,17),behavior_reg(h,11),obj);
    }
}
static void behavior_address(Thread *t,Insn *x,uint64_t address)
{
    BehaviorThread *bt=t->behavior;
    if (!bt) return;
    if (!bt->addresses) bt->addresses=g_hash_table_new_full(g_int64_hash,g_int64_equal,g_free,g_free);
    AddressStats *a=g_hash_table_lookup(bt->addresses,&x->pc);
    if (!a) {
        a=g_new0(AddressStats,1);
        g_hash_table_insert(bt->addresses,g_memdup2(&x->pc,sizeof(x->pc)),a);
    }
    if (a->samples && a->last!=address) a->changes++;
    a->samples++;a->last=address;
}
static void behavior_finish(void)
{
    if (!behavior_sites) return;
    GHashTableIter iter;gpointer k,v;
    g_hash_table_iter_init(&iter,behavior_threads);
    while (g_hash_table_iter_next(&iter,&k,&v)) {
        BehaviorThread *bt=v;
        if (bt->sc.site) bt->sc.site->gaps++;
        if (bt->addresses) {
            GHashTableIter it; gpointer pc,stats;
            g_hash_table_iter_init(&it,bt->addresses);
            while (g_hash_table_iter_next(&it,&pc,&stats)) {
                AddressStats *a=stats;
                behavior_emit("ADDRESS",*(uint64_t*)k,*(uint64_t*)pc,a->samples,a->changes,0);
            }
            g_hash_table_destroy(bt->addresses);
        }
    }
    g_hash_table_iter_init(&iter,behavior_sites);
    while (g_hash_table_iter_next(&iter,&k,&v)) {
        BehaviorSite *s=v;
        if (s->role==B_SC) behavior_emit("SC",0,*(uint64_t*)k,s->failures,s->successes,s->gaps);
    }
    g_hash_table_destroy(behavior_threads);g_hash_table_destroy(behavior_sites);
}
