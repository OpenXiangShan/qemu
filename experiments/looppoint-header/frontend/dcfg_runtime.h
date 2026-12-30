/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Validation-only collector. All mutable state is under the collector mutex.
 * No per-visit graph, event stream or history of previously watched addresses. */
#define RT_LIMIT 1024
#define RT_TESTS 16 /* pure poll body <=32 instructions, distinct load/test pairs */
typedef enum { RT_POLL, RT_COND, RT_FUTEX, RT_RETRY, RT_COMPUTE, RT_RMW } RtKind;
typedef struct {
    uint64_t exit;
    unsigned rd, target, equal;
} RtPredicate;
typedef struct {
    uint64_t address, value, target, writer, writer_pc, published;
    uint64_t read_writer, read_writer_pc;
    unsigned size, published_size;
    bool loaded, fresh, tested, continued, peer;
} RtRead;
typedef struct {
    RtKind kind;
    unsigned index, load_index, equal, tests;
    uint64_t header, pc, branch, taken, fall;
    RtPredicate predicates[RT_TESTS];
    GHashTable *states;
    uint64_t gaps, total, proven, ready, calls, matches, unresolved, returns, retries;
    uint64_t failures, successes, failed_edges, success_edges, changes, backedges;
    uint64_t example_reader, example_writer, example_address, example_pc;
} RtLoop;
typedef struct {
    uint64_t pc;
    unsigned op, size, transfer, load, test;
    bool signal;
    RtLoop *loop;
    GArray *known;
} RtSite;
typedef struct {
    RtRead reads[RT_TESTS];
    bool bad, exiting, proof, ready;
    unsigned final;
} RtEpisode;
typedef struct {
    RtEpisode *poll;
    uint64_t expected, sp, object, target, last, resume;
    bool waiting, pending, peer, returned, valid_address, sc, failed, need_retry;
} RtState;
static GHashTable *rt_sites;
static GPtrArray *rt_loops, *rt_readers;
static char *rt_digest;
static bool rt_compare, rt_has_polls;
static GHashTable *rt_delta;
static uint64_t rt_dropped;

static RtSite *rt_site(uint64_t pc)
{
    return g_hash_table_lookup(rt_sites,&pc);
}

/* The TSV is compiled once by Python. Each record belongs to the preceding
 * L record until the next L. Validate references before registering callbacks. */
static bool rt_init(const char *path)
{
    gchar *text;
    gsize len;
    if (!g_file_get_contents(path,&text,&len,NULL)) return false;
    rt_digest=g_compute_checksum_for_data(G_CHECKSUM_SHA256,(guchar *)text,len);
    rt_sites=g_hash_table_new(g_int64_hash,g_int64_equal);
    rt_loops=g_ptr_array_new();
    rt_readers=g_ptr_array_new();
    rt_delta=g_hash_table_new_full(visit_hash,visit_equal,g_free,g_free);
    RtLoop *loop=NULL;
    bool header=false;
    for (char *line=text;line && *line;) {
        char *end=strchr(line,'\n');
        if (end) *end++=0;
        char **v=g_strsplit(line,"\t",-1);
        unsigned n=g_strv_length(v);
        if (!header) {
            if (n!=3 || strcmp(v[0],"H") || strcmp(v[1],binary_hash)) return false;
            rt_compare=number(v[2])!=0;
            header=true;
        } else if (n==5 && !strcmp(v[0],"I")) {
            RtSite *s=g_new0(RtSite,1);
            s->pc=number(v[1]); s->op=number(v[2]); s->size=number(v[3]); s->transfer=number(v[4]);
            if (rt_site(s->pc)) return false;
            g_hash_table_insert(rt_sites,&s->pc,s);
        } else if (n==3 && !strcmp(v[0],"D")) {
            RtSite *s=rt_site(number(v[1]));
            if (!s || !s->transfer) return false;
            uint64_t dst=number(v[2]);
            if (!s->known) s->known=g_array_new(false,false,sizeof(uint64_t));
            g_array_append_val(s->known,dst);
        } else if (n==10 && !strcmp(v[0],"L")) {
            const char *names[]={"POLL","COND_WAIT","FUTEX_WAIT","ATOMIC_RETRY","COMPUTE","ATOMIC_POLL_WAIT"};
            loop=g_new0(RtLoop,1);
            unsigned k=0;
            while (k<G_N_ELEMENTS(names) && strcmp(names[k],v[2])) k++;
            if (k==G_N_ELEMENTS(names) || number(v[1])!=rt_loops->len+1) return false;
            loop->kind=k; loop->index=number(v[1]); loop->header=number(v[3]);
            loop->pc=number(v[4]); loop->branch=number(v[5]); loop->taken=number(v[6]);
            loop->fall=number(v[7]); loop->load_index=number(v[8]); loop->equal=number(v[9]);
            loop->states=g_hash_table_new(g_direct_hash,g_direct_equal);
            g_ptr_array_add(rt_loops,loop);
            rt_has_polls |= k==RT_POLL;
        } else if (n==2 && !strcmp(v[0],"B") && loop) {
            RtSite *s=rt_site(number(v[1]));
            if (!s || s->loop) return false;
            s->loop=loop;
        } else if (n==7 && !strcmp(v[0],"P") && loop && loop->kind==RT_POLL) {
            RtSite *a=rt_site(number(v[1])), *b=rt_site(number(v[2]));
            if (!a || !b || a->loop!=loop || b->loop!=loop || a->load || b->test ||
                loop->tests>=RT_TESTS || number(v[4])>31 || number(v[5])>31) return false;
            loop->predicates[loop->tests]=(RtPredicate){number(v[3]),number(v[4]),number(v[5]),number(v[6])};
            a->load=b->test=++loop->tests;
        } else if (n==2 && !strcmp(v[0],"S")) {
            RtSite *s=rt_site(number(v[1]));
            if (!s) return false;
            s->signal=true;
        } else return false;
        g_strfreev(v);
        line=end;
    }
    g_free(text);
    return header && g_hash_table_size(rt_sites)>0;
}

static RtState *rt_state(RtLoop *l, Thread *t)
{
    RtState *s=g_hash_table_lookup(l->states,t);
    if (!s) {
        s=g_new0(RtState,1);
        g_hash_table_insert(l->states,t,s);
    }
    return s;
}

static void rt_memory(Thread *t, Insn *x, uint64_t addr, uint64_t value, unsigned size, bool store)
{
    RtSite *site=x->runtime;
    if (store) {
        /* Only currently active reads are watched, never another thread's history. */
        for (unsigned i=0;i<rt_readers->len;i++) {
            RtRead *r=g_ptr_array_index(rt_readers,i);
            if (r->address!=addr) continue;
            r->writer=t->id; r->writer_pc=x->pc; r->published=value; r->published_size=size;
        }
    }
    if (!site || !site->loop) return;
    RtLoop *l=site->loop;
    if (store && l->kind==RT_COMPUTE && x->pc==l->pc) {
        RtState *s=rt_state(l,t);
        if (s->valid_address && s->last!=addr) l->changes++;
        s->valid_address=true; s->last=addr;
    } else if (site->load && l->kind==RT_POLL) {
        RtEpisode *ep=rt_state(l,t)->poll;
        if (!ep || store) {l->gaps++;return;}
        RtRead *r=&ep->reads[site->load-1];
        if (!r->loaded) {
            r->address=addr; r->size=size; r->loaded=true;
            g_ptr_array_add(rt_readers,r);
        }
        if (addr!=r->address || r->size!=size || r->fresh) ep->bad=true;
        r->value=value; r->fresh=true;
        /* Freeze the writer at the read, not at the later branch/exit. */
        r->read_writer=r->writer; r->read_writer_pc=r->writer_pc;
        r->peer=r->writer && r->writer!=t->id && r->published_size==size && r->published==value;
    }
}

/* Check real operands before execution; check the actual successor at the
 * next user instruction of this same software thread, not the next hart. */
static void rt_test(unsigned h, Insn *x, RtState *s)
{
    RtSite *site=x->runtime;
    RtLoop *l=site->loop;
    unsigned left,right;
    bool eq;
    int64_t offset;
    if (!lp_poll_branch(x->op,x->size,&left,&right,&eq,&offset)) {l->gaps++;return;}
    uint64_t a=behavior_reg(h,left), b=behavior_reg(h,right);
    s->expected=x->pc+(((a==b)==eq)?(uint64_t)offset:x->size);
    if (l->kind==RT_COND) {
        bool wait=((a==b)==l->equal);
        uint64_t target=l->load_index?a:b;
        if (s->pending) {
            if (s->returned && s->peer && target==s->target && !wait) l->matches++;
            else l->unresolved++;
            s->pending=false;
        }
        s->waiting=wait; s->target=target;
        return;
    }
    RtEpisode *ep=s->poll;
    unsigned i=site->test-1;
    RtPredicate p=l->predicates[i];
    RtRead *r=&ep->reads[i];
    uint64_t observed=left==p.rd?a:b, target=left==p.rd?b:a;
    uint64_t mask=r->size==8?UINT64_MAX:((UINT64_C(1)<<(r->size*8))-1);
    if (!((left==p.rd && right==p.target)||(right==p.rd && left==p.target)) ||
        !r->fresh || (observed&mask)!=r->value || (r->tested && r->target!=target)) ep->bad=true;
    r->fresh=false; r->tested=true; r->target=target;
    ep->exiting=(observed==target)!=p.equal;
    if (ep->exiting) {
        if (s->expected!=p.exit) ep->bad=true;
        ep->ready=!r->continued; ep->proof=r->continued && r->peer; ep->final=i;
    } else r->continued=true;
}

static void rt_poll_exit(RtLoop *l, RtState *s, Thread *t)
{
    RtEpisode *ep=s->poll;
    for (unsigned i=0;i<l->tests;i++) {
        RtRead *r=&ep->reads[i];
        if (r->loaded) g_ptr_array_remove_fast(rt_readers,r);
        if (r->fresh) ep->bad=true;
    }
    if (!ep->bad && ep->exiting && ep->proof) {
        RtRead *r=&ep->reads[ep->final];
        l->proven++;
        if (!l->example_reader) {
            l->example_reader=t->id; l->example_writer=r->read_writer;
            l->example_address=r->address; l->example_pc=r->read_writer_pc;
        }
    } else if (!ep->bad && ep->exiting && ep->ready) l->ready++;
    g_free(ep); s->poll=NULL;
}

static void rt_signal(Thread *t, uint64_t object)
{
    for (unsigned i=0;i<rt_loops->len;i++) {
        RtLoop *l=g_ptr_array_index(rt_loops,i);
        if (l->kind!=RT_COND) continue;
        GHashTableIter it; gpointer owner,v;
        g_hash_table_iter_init(&it,l->states);
        while (g_hash_table_iter_next(&it,&owner,&v)) {
            RtState *s=v;
            if (owner!=t && s->pending && !s->returned && s->object==object) s->peer=true;
        }
    }
}

static void rt_delta_edge(RtSite *src, uint64_t dst)
{
    if (!rt_compare || !src->transfer) return;
    if (src->known) {
        for (unsigned i=0;i<src->known->len;i++)
            if (g_array_index(src->known,uint64_t,i)==dst) return;
    }
    Visit key={src->pc,dst};
    uint64_t *n=g_hash_table_lookup(rt_delta,&key);
    if (!n) {
        if (g_hash_table_size(rt_delta)>=RT_LIMIT) {rt_dropped++;return;}
        n=g_new0(uint64_t,1);
        g_hash_table_insert(rt_delta,g_memdup2(&key,sizeof(key)),n);
    }
    (*n)++;
}

static void rt_transition(Thread *t, RtSite *prev, RtSite *site)
{
    RtLoop *l=prev->loop;
    uint64_t dst=site->pc;
    if (!t->suspended) rt_delta_edge(prev,dst);
    if (!l) return;
    RtState *s=rt_state(l,t);
    if (l->kind==RT_RETRY && prev->pc==l->pc && dst!=l->branch) {
        l->gaps++; s->resume=0;
    }
    if (l->kind==RT_FUTEX && s->need_retry && site->loop!=l) {
        l->unresolved++; s->need_retry=false;
    }
    bool inside=site->loop==l;
    if (s->expected && s->expected!=dst) l->gaps++;
    s->expected=0;
    if (l->kind==RT_POLL) {
        if (!s->poll) {l->gaps++;return;}
        if (inside==s->poll->exiting) s->poll->bad=true;
        if (!inside) rt_poll_exit(l,s,t);
    } else if (l->kind==RT_RETRY && prev->pc==l->branch) {
        if (!s->sc || dst!=(s->failed?l->taken:l->fall)) l->gaps++;
        if (dst==l->taken) l->failed_edges++;
        if (dst==l->fall) l->success_edges++;
        s->sc=false;
    } else if (l->kind==RT_COMPUTE) {
        if (prev->pc==l->branch && dst==l->taken) l->backedges++;
        if (!inside) s->valid_address=false;
    } else if (l->kind==RT_FUTEX && s->need_retry && inside && prev->transfer &&
               prev->pc>l->pc && dst<=l->pc) {
        l->retries++; s->need_retry=false;
    } else if (l->kind==RT_COND && !inside && prev->pc!=l->pc) {
        s->waiting=false;
        if (s->pending) {l->unresolved++;s->pending=false;}
    }
}

static void rt_exec(unsigned h, Thread *t, Insn *x)
{
    RtSite *site=x->runtime;
    if (!site || x->op!=site->op || x->size!=site->size) {code_changes++;return;}
    if (t->runtime) rt_transition(t,t->runtime,site);
    t->runtime=site;
    if (site->signal) rt_signal(t,behavior_reg(h,10));
    RtLoop *l=site->loop;
    if (!l) return;
    RtState *s=rt_state(l,t);
    if (l->kind==RT_POLL) {
        if (!s->poll) {
            l->total++; s->poll=g_new0(RtEpisode,1);
            s->poll->bad=x->pc!=l->header;
        }
        if (site->test) rt_test(h,x,s);
    } else if (l->kind==RT_RETRY) {
        if (x->pc==l->pc) {
            s->resume=x->pc+x->size; s->object=(x->op>>7)&31;
        } else if (x->pc==l->branch) {
            if (s->resume!=x->pc) l->gaps++;
            else {
                s->sc=true; s->failed=behavior_reg(h,s->object)!=0;
                if (s->failed) l->failures++; else l->successes++;
            }
            s->resume=0;
        }
    } else if (l->kind==RT_COND || l->kind==RT_FUTEX) {
        if (s->pending && s->resume && s->resume!=x->pc) {
            l->unresolved++; s->pending=false;
        }
        if (s->pending && s->resume==x->pc && s->sp==behavior_reg(h,2)) {
            s->resume=0; s->returned=behavior_reg(h,10)==0;
            if (l->kind==RT_FUTEX) {
                s->pending=false;
                if (s->returned) {l->returns++;s->need_retry=true;}
                else l->unresolved++;
            }
        }
        if (l->kind==RT_COND && x->pc==l->branch) rt_test(h,x,s);
        if (x->pc!=l->pc) return;
        l->calls++;
        if (s->pending || s->need_retry) l->unresolved++;
        s->pending=true; s->returned=false; s->peer=false;
        s->resume=x->pc+x->size; s->sp=behavior_reg(h,2); s->object=behavior_reg(h,10);
        uint64_t arg=behavior_reg(h,11);
        if (!s->object) l->unresolved++;
        if (l->kind==RT_COND) {
            if (!arg || !s->waiting) l->unresolved++;
            s->waiting=false;
        } else {
            uint64_t op=arg & ~UINT64_C(384);
            if (behavior_reg(h,17)!=98 || (op!=0 && op!=9) || s->object%4) l->unresolved++;
        }
    }
}

static void rt_finish(void)
{
    char *path=g_build_filename(out_dir,"loop-runtime-summary.json",NULL);
    FILE *f=fopen(path,"w");
    g_free(path);
    if (!f) g_error("cannot write runtime summary");
    fprintf(f,"{\"schema_version\":1,\"complete\":%s,\"binary_sha256\":\"%s\",\"plan_sha256\":\"%s\","
            "\"missing_registers\":%"PRIu64",\"code_changes\":%"PRIu64",\"dropped\":%"PRIu64","
            "\"new_edges_dropped\":%"PRIu64",\"reports\":[",complete?"true":"false",binary_hash,
            rt_digest,missing_regs,code_changes,behavior_dropped,rt_dropped);
    GHashTableIter it; gpointer k,v;
    for (unsigned i=0;i<rt_loops->len;i++) {
        RtLoop *l=g_ptr_array_index(rt_loops,i);
        g_hash_table_iter_init(&it,l->states);
        while (g_hash_table_iter_next(&it,&k,&v)) {
            RtState *s=v;
            if (s->pending || s->need_retry) l->unresolved++;
            if (s->expected || s->poll || s->sc || (l->kind==RT_RETRY && s->resume)) l->gaps++;
        }
        fprintf(f,"%s{\"index\":%u,\"gaps\":%"PRIu64,i?",":"",l->index,l->gaps);
        if (l->kind==RT_POLL) {
            fprintf(f,",\"observed_episodes\":%"PRIu64",\"proven_episodes\":%"PRIu64
                    ",\"ready_on_entry_episodes\":%"PRIu64",\"unproven_episodes\":%"PRIu64,
                    l->total,l->proven,l->ready,l->total-l->proven-l->ready);
            if (l->proven) fprintf(f,",\"example\":{\"thread_id\":\"0x%"PRIx64"\",\"writer_thread_id\":\"0x%"PRIx64
                    "\",\"address\":\"0x%"PRIx64"\",\"writer_pc\":\"0x%"PRIx64"\"}",
                    l->example_reader,l->example_writer,l->example_address,l->example_pc);
        } else if (l->kind==RT_COND || l->kind==RT_FUTEX) {
            fprintf(f,",\"calls\":%"PRIu64",\"unresolved\":%"PRIu64",\"matched_peer_rechecks\":%"PRIu64
                    ",\"zero_returns\":%"PRIu64",\"retry_edges\":%"PRIu64,
                    l->calls,l->unresolved,l->matches,l->returns,l->retries);
        } else if (l->kind==RT_RETRY) {
            fprintf(f,",\"failures\":%"PRIu64",\"successes\":%"PRIu64",\"failure_edges\":%"PRIu64
                    ",\"success_edges\":%"PRIu64,l->failures,l->successes,l->failed_edges,l->success_edges);
        } else if (l->kind==RT_COMPUTE) {
            fprintf(f,",\"output_address_changes\":%"PRIu64",\"backedges\":%"PRIu64,l->changes,l->backedges);
        }
        fputc('}',f);
    }
    fprintf(f,"],\"edge_scope\":\"%s\",\"new_edges\":[",rt_compare?"unseen_user_transfers_review_only":"no_dynamic_baseline");
    bool comma=false;
    g_hash_table_iter_init(&it,rt_delta);
    while (g_hash_table_iter_next(&it,&k,&v)) {
        Visit *key=k;
        fprintf(f,"%s{\"src\":\"0x%"PRIx64"\",\"dst\":\"0x%"PRIx64"\",\"count\":%"PRIu64"}",
                comma?",":"",key->thread,key->block,*(uint64_t *)v);
        comma=true;
    }
    fputs("]}\n",f);
    if (fclose(f)) g_error("failed writing runtime summary");
}
