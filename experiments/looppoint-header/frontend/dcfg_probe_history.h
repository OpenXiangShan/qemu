/* SPDX-License-Identifier: GPL-2.0-or-later */
/* LRU capacity belongs to (guest thread, loop), never the physical hart. */
#define LP_THREAD_LOOP_LRU 1
typedef struct {
    uint64_t address;
    Publication *publication;
    GList *lru_link;
    GPtrArray *read_keys,*store_keys;
} ProbeAddress;
typedef struct {
    uint64_t thread;
    unsigned probe;
    GHashTable *addresses;
    GQueue lru;
    uint64_t peak_addresses,admissions,evictions;
} ProbeHistory;
static GHashTable *probe_histories;

static void probe_release_states(uint64_t count) {
    g_assert(probe_state_entries>=count);
    probe_state_entries-=count;
}
static ProbeHistory *probe_get_history(Thread *t,unsigned id,bool create) {
    LoadKey key={t->id,0,0,id};
    ProbeHistory *h=g_hash_table_lookup(probe_histories,&key);
    if(h||!create)return h;
    if(!probe_state_room())return NULL;
    h=g_new0(ProbeHistory,1);h->thread=t->id;h->probe=id;
    h->addresses=g_hash_table_new(g_int64_hash,g_int64_equal);
    g_queue_init(&h->lru);
    LoadKey *saved=g_memdup2(&key,sizeof(key));g_hash_table_insert(probe_histories,saved,h);
    return h;
}
static void probe_remove_keys(GHashTable *table,GPtrArray *keys) {
    for(guint i=0;i<keys->len;i++){
        bool removed=g_hash_table_remove(table,g_ptr_array_index(keys,i));
        g_assert(removed);probe_release_states(1);
    }
    g_ptr_array_free(keys,true);
}
static void probe_evict_address(ProbeHistory *h,ProbeAddress *slot) {
    probe_remove_keys(probe_reads,slot->read_keys);
    probe_remove_keys(probe_stores,slot->store_keys);
    Publication *p=slot->publication;
    g_assert(p->probe_watchers>0);
    if(--p->probe_watchers==0){
        /* Other histories may still subscribe to this exact address. */
        bool removed=g_hash_table_remove(probe_watched,&slot->address);
        g_assert(removed);probe_release_states(1);
    }
    g_hash_table_remove(h->addresses,&slot->address);
    g_queue_unlink(&h->lru,slot->lru_link);g_list_free_1(slot->lru_link);
    g_free(slot);probe_release_states(1);h->evictions++;
}
static ProbeAddress *probe_admit_address(Thread *t,unsigned id,uint64_t address) {
    if(!probe_room())return NULL;
    ProbeHistory *h=probe_get_history(t,id,true);
    if(!h)return NULL;
    ProbeAddress *slot=g_hash_table_lookup(h->addresses,&address);
    if(slot){
        g_queue_unlink(&h->lru,slot->lru_link);
        g_queue_push_tail_link(&h->lru,slot->lru_link);
        return slot;
    }
    if(g_hash_table_size(h->addresses)>=probe_address_limit){
        ProbeAddress *old=g_queue_peek_head(&h->lru);
        g_assert(old);probe_evict_address(h,old);
    }
    Publication *p=g_hash_table_lookup(probe_watched,&address);
    if(!probe_acquire_states(p?1:2))return NULL;
    if(!p){
        uint64_t *saved=g_new(uint64_t,1);*saved=address;
        p=g_new0(Publication,1);p->address=address;p->probe_watch=true;
        g_hash_table_insert(probe_watched,saved,p);
    }
    p->probe_watchers++;
    slot=g_new0(ProbeAddress,1);slot->address=address;slot->publication=p;
    slot->read_keys=g_ptr_array_new();slot->store_keys=g_ptr_array_new();
    slot->lru_link=g_list_alloc();slot->lru_link->data=slot;
    g_hash_table_insert(h->addresses,&slot->address,slot);
    g_queue_push_tail_link(&h->lru,slot->lru_link);
    h->admissions++;h->peak_addresses=MAX(h->peak_addresses,g_hash_table_size(h->addresses));
    return slot;
}
static void probe_history_receipts(void) {
    GHashTableIter iter;gpointer key,val;
    g_hash_table_iter_init(&iter,probe_histories);
    while(g_hash_table_iter_next(&iter,&key,&val)){
        ProbeHistory *h=val;
        fprintf(memory_log,"{\"event\":\"PROBE_HISTORY\",\"seq\":%"PRIu64",\"thread_id\":\"0x%"PRIx64"\",\"probe_id\":%u,\"address_limit\":%"PRIu64",\"tracked_addresses\":%u,\"peak_addresses\":%"PRIu64",\"admissions\":%"PRIu64",\"evictions\":%"PRIu64",\"history_policy\":\"lru_per_thread_loop\",\"publication_history_start\":\"while_any_subscriber_monitors\"}\n",++sequence,h->thread,h->probe,probe_address_limit,g_hash_table_size(h->addresses),h->peak_addresses,h->admissions,h->evictions);
    }
}
