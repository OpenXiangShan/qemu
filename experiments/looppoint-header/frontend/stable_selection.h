/* Bounded lookahead selection; included after frontend globals. */
typedef struct { uint64_t bb, repeats; unsigned hart; unsigned privilege; bool effective, in_app, user, excluded; } WindowInstruction;
typedef struct {
    LPMarker marker;
    uint64_t work, event_order, generation;
    guint prefix_length;
    unsigned priority;
} BoundaryChoice;
static bool canonical_mode, selection_failed;
static char *stable_map_path;
static uint64_t selection_start_work, selection_low, selection_high;
static uint64_t selection_order;
static GArray *selection_window;
static GHashTable *stable_contexts;
static FILE *selections_file;
static BoundaryChoice best_choice;
static bool have_choice;

static void selection_bounds(void)
{
    selection_low = selection_start_work + (interval * (100 - region_tolerance_pct) + 99) / 100;
    selection_high = selection_start_work + interval * (100 + region_tolerance_pct) / 100;
}
static const char *selection_source(unsigned priority)
{
    switch (priority) {
    case 0: return "GLOBAL_BARRIER";
    case 1: return "TEAM_FORK_JOIN";
    case 2: return "STABLE_LOOPHEAD";
    case 3: return "UNKNOWN_LOOPHEAD";
    case 4: return "UNSTABLE_LOOPHEAD";
    default: return "UNVALIDATED_FALLBACK";
    }
}
static unsigned edge_priority(uint64_t branch, uint64_t target, uint64_t work)
{
    char key[128];
    uint64_t tile = work ? (work - 1) / tile_work_interval : 0;
    g_snprintf(key, sizeof(key), "0x%" PRIx64 "->0x%" PRIx64 ":%" PRIu64,
               branch, target, tile);
    const char *status = stable_contexts ? g_hash_table_lookup(stable_contexts, key) : NULL;
    if (!status) return 5;
    if (!strcmp(status, "STABLE_LOOPHEAD")) return 2;
    if (!strcmp(status, "UNKNOWN_LOOPHEAD")) return 3;
    if (!strcmp(status, "UNSTABLE_LOOPHEAD")) return 4;
    return 5;
}
static void selection_consider(LPState *s, LPMarker marker, uint64_t work,
                                unsigned priority, uint64_t generation)
{
    if (!canonical_mode || selection_failed || work < selection_low || work > selection_high) return;
    BoundaryChoice candidate = {.marker=marker, .work=work,
        .event_order=selection_order++, .generation=generation,
        .prefix_length=selection_window->len, .priority=priority};
    uint64_t target = selection_start_work + interval;
    uint64_t distance = work > target ? work-target : target-work;
    uint64_t old_distance = best_choice.work > target ? best_choice.work-target : target-best_choice.work;
    if (!have_choice || priority < best_choice.priority ||
        (priority == best_choice.priority && distance < old_distance)) {
        best_choice = candidate;
        have_choice = true;
    }
    (void)s;
}
static void selection_add_instruction(LPState *s, const WindowInstruction *ins, int sign)
{
    char local[64], global[32];
    g_snprintf(local, sizeof(local), "hart%u:0x%" PRIx64, ins->hart, ins->bb);
    g_snprintf(global, sizeof(global), "0x%" PRIx64, ins->bb);
    GHashTable *tables[] = {s->raw_bbv,s->raw_global_bbv,s->bbv,s->global_bbv};
    const char *keys[] = {local,global,local,global};
    for (unsigned i=0;i<(ins->effective ? 4U : 2U);i++) {
        if (sign > 0) lp_add(tables[i], keys[i], 1);
        else {
            uint64_t *value=g_hash_table_lookup(tables[i],keys[i]);
            g_assert(value && *value > 0);
            (*value)--;
            if (!*value) g_hash_table_remove(tables[i],keys[i]);
        }
    }
    if (sign>0) { s->raw_region_work[ins->hart]++; if(ins->effective)s->region_work[ins->hart]++; }
    else { s->raw_region_work[ins->hart]--; if(ins->effective)s->region_work[ins->hart]--; }
}
static void selection_adjust_distribution(const WindowInstruction *ins, int sign)
{
    uint64_t amount = ins->repeats ? ins->repeats : 1;
    unsigned scope = ins->in_app ? 0U : 1U;
    if (sign > 0) {
        region_privilege_instructions[scope][ins->privilege] += amount;
        region_guest_instruction_callbacks += amount;
        if (ins->user) {
            if (!ins->in_app) region_user_outside_app += amount;
            else if (ins->excluded) region_user_filtered += amount;
            else region_user_kept += amount;
        }
    } else {
        g_assert(region_privilege_instructions[scope][ins->privilege] >= amount);
        g_assert(region_guest_instruction_callbacks >= amount);
        region_privilege_instructions[scope][ins->privilege] -= amount;
        region_guest_instruction_callbacks -= amount;
        if (ins->user) {
            uint64_t *counter = !ins->in_app ? &region_user_outside_app :
                               ins->excluded ? &region_user_filtered : &region_user_kept;
            g_assert(*counter >= amount);
            (*counter) -= amount;
        }
    }
}
static void selection_apply_window_instruction(LPState *s, const WindowInstruction *ins, int sign)
{
    selection_adjust_distribution(ins, sign);
    if (ins->in_app) selection_add_instruction(s, ins, sign);
}
static void selection_fail(const char *reason, uint64_t work)
{
    if (selection_failed) return;
    selection_failed=true;
    fprintf(selections_file,"{\"status\":\"FAIL\",\"reason\":\"%s\",\"start_work\":%"PRIu64
            ",\"observed_work\":%"PRIu64",\"window\":[%"PRIu64",%"PRIu64"]}\n",
            reason,selection_start_work,work,selection_low,selection_high);
    fflush(selections_file);
}
static void selection_finalize(LPState *s, uint64_t current_work)
{
    if (!canonical_mode || selection_failed || current_work < selection_high) return;
    if (!have_choice) {selection_fail("NO_CANDIDATE_WITHIN_TOLERANCE",current_work);return;}
    for(unsigned h=0;h<s->harts;h++)lp_weighted_flush(s,h);
    for(guint i=best_choice.prefix_length;i<selection_window->len;i++) {
        WindowInstruction *ins=&g_array_index(selection_window,WindowInstruction,i);
        selection_apply_window_instruction(s,ins,-1);
    }
    fprintf(selections_file,"{\"status\":\"SELECTED\",\"region\":%"PRIu64
            ",\"source\":\"%s\",\"start_work\":%"PRIu64",\"end_work\":%"PRIu64
            ",\"actual_length\":%"PRIu64",\"error_percent\":%.9f,\"pc\":\"0x%"PRIx64
            "\",\"count\":%"PRIu64",\"branch_pc\":\"0x%"PRIx64"\",\"target_pc\":\"0x%"PRIx64"\"}\n",
            s->region_index,selection_source(best_choice.priority),selection_start_work,best_choice.work,
            best_choice.work-selection_start_work,
            ((double)(best_choice.work-selection_start_work)/(double)interval-1.)*100.,
            best_choice.marker.pc,best_choice.marker.count,best_choice.marker.branch_pc,best_choice.marker.target_pc);
    fflush(selections_file);
    lp_close(s,best_choice.marker);
    for(guint i=best_choice.prefix_length;i<selection_window->len;i++) {
        WindowInstruction *ins=&g_array_index(selection_window,WindowInstruction,i);
        selection_apply_window_instruction(s,ins,1);
    }
    selection_start_work=best_choice.work;
    g_array_set_size(selection_window,0);
    have_choice=false;
    selection_bounds();
}
