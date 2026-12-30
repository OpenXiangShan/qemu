/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Observational GCC GIMPLE exporter. Never parses C source or transforms CFG. */
#include "gcc-plugin.h"
#include "plugin-version.h"
#include "tree.h"
#include "tree-pass.h"
#include "context.h"
#include "function.h"
#include "basic-block.h"
#include "gimple.h"
#include "gimple-iterator.h"
#include "tree-ssa.h"
#include "tree-pretty-print.h"
#include "gimple-pretty-print.h"
#include "dominance.h"
#include <set>
#include <vector>
#include <string>

int plugin_is_GPL_compatible;
static FILE *output;

static void quoted(const char *s) {
    fputc('"', output);
    if (s) for (const unsigned char *p=(const unsigned char *)s;*p;++p) {
        if (*p=='"'||*p=='\\') fprintf(output,"\\%c",*p);
        else if (*p<32) fprintf(output,"\\u%04x",*p);
        else fputc(*p,output);
    }
    fputc('"',output);
}
static std::string expr(tree t) {
    char *buffer=nullptr;size_t size=0;FILE *stream=open_memstream(&buffer,&size);
    print_generic_expr(stream,t,TDF_NONE);fclose(stream);
    std::string text(buffer?buffer:"");free(buffer);return text;
}
static std::string statement(gimple *s) {
    char *buffer=nullptr;size_t size=0;FILE *stream=open_memstream(&buffer,&size);
    print_gimple_stmt(stream,s,0,TDF_NONE);fclose(stream);
    std::string text(buffer?buffer:"");free(buffer);return text;
}
static void location(location_t loc) {
    expanded_location x=expand_location(loc);
    fprintf(output,"{\"file\":");quoted(x.file);
    fprintf(output,",\"line\":%d,\"column\":%d}",x.line,x.column);
}
static void operand(tree t,const std::set<int> &body) {
    fprintf(output,"{\"expression\":");quoted(expr(t).c_str());
    if (TREE_CODE(t)==INTEGER_CST) {
        fprintf(output,",\"kind\":\"constant\",\"value\":");{
            char value[64];
            if(tree_fits_shwi_p(t))snprintf(value,sizeof(value),"%lld",(long long)tree_to_shwi(t));
            else if(tree_fits_uhwi_p(t))snprintf(value,sizeof(value),"%llu",(unsigned long long)tree_to_uhwi(t));
            else snprintf(value,sizeof(value),"unsupported_wide_integer");
            quoted(value);
        }
    } else if (TREE_CODE(t)==SSA_NAME) {
        gimple *def=SSA_NAME_DEF_STMT(t);basic_block bb=def?gimple_bb(def):nullptr;
        fprintf(output,",\"kind\":\"ssa\",\"defined_in_loop\":%s,\"definition\":",bb&&body.count(bb->index)?"true":"false");
        quoted(def?statement(def).c_str():"");
        fprintf(output,",\"definition_kind\":");
        quoted(def&&is_gimple_assign(def)&&gimple_assign_load_p(def)?"load":def?gimple_code_name[gimple_code(def)]:"none");
        if (def) {fprintf(output,",\"definition_location\":");location(gimple_location(def));}
    } else {fprintf(output,",\"kind\":");quoted(get_tree_code_name(TREE_CODE(t)));}
    fputc('}',output);
}
static bool load_statement(gimple *s) {
    return is_gimple_assign(s)&&gimple_assign_load_p(s)&&TREE_CODE(gimple_assign_lhs(s))==SSA_NAME;
}
static bool invariant_reference(tree t,const std::set<int> &body) {
    if (!t) return true;
    if (TREE_CODE(t)==SSA_NAME) {
        gimple *def=SSA_NAME_DEF_STMT(t);basic_block bb=def?gimple_bb(def):nullptr;
        return !bb||!body.count(bb->index);
    }
    if (CONSTANT_CLASS_P(t)||DECL_P(t)||TYPE_P(t))return true;
    for(int i=0;i<TREE_OPERAND_LENGTH(t);++i)
        if(!invariant_reference(TREE_OPERAND(t,i),body))return false;
    return true;
}
static const pass_data data={GIMPLE_PASS,"looppoint_ir",OPTGROUP_NONE,TV_NONE,PROP_cfg|PROP_ssa,0,0,0,0};
class poll_pass:public gimple_opt_pass {
public:
    explicit poll_pass(gcc::context *ctx):gimple_opt_pass(data,ctx){}
    opt_pass *clone() override{return new poll_pass(g);}
    unsigned int execute(function *fn) override {
        bool owned=dom_info_state(fn,CDI_DOMINATORS)==DOM_NONE;
        if(owned)calculate_dominance_info(CDI_DOMINATORS);
        basic_block latch;
        FOR_EACH_BB_FN(latch,fn) {
            edge e;edge_iterator ei;
            FOR_EACH_EDGE(e,ei,latch->succs) {
                basic_block head=e->dest;
                if(head==EXIT_BLOCK_PTR_FOR_FN(fn)||!dominated_by_p(CDI_DOMINATORS,latch,head))continue;
                std::set<int> body{head->index};std::vector<basic_block> stack;
                if(latch!=head)stack.push_back(latch);
                while(!stack.empty()) {
                    basic_block bb=stack.back();stack.pop_back();
                    if(!body.insert(bb->index).second)continue;
                    edge p;edge_iterator pi;
                    FOR_EACH_EDGE(p,pi,bb->preds)if(p->src!=ENTRY_BLOCK_PTR_FOR_FN(fn)&&!body.count(p->src->index))stack.push_back(p->src);
                }
                std::vector<gimple *> loads,conditions;std::vector<std::string> rejected;
                for(int index:body) {
                    basic_block bb=BASIC_BLOCK_FOR_FN(fn,index);
                    for(gphi_iterator it=gsi_start_phis(bb);!gsi_end_p(it);gsi_next(&it))
                        if(!virtual_operand_p(gimple_phi_result(it.phi())))rejected.push_back("loop_carried_phi");
                    for(gimple_stmt_iterator it=gsi_start_bb(bb);!gsi_end_p(it);gsi_next(&it)) {
                        gimple *s=gsi_stmt(it);
                        if(is_gimple_debug(s)||gimple_code(s)==GIMPLE_LABEL||gimple_code(s)==GIMPLE_NOP||gimple_code(s)==GIMPLE_PREDICT)continue;
                        if(load_statement(s)) {
                            loads.push_back(s);
                            if(!invariant_reference(gimple_assign_rhs1(s),body))rejected.push_back("changing_load_address");
                        } else if(gimple_code(s)==GIMPLE_COND)conditions.push_back(s);
                        else rejected.push_back(gimple_code_name[gimple_code(s)]);
                    }
                }
                if(loads.empty())rejected.push_back("no_repeated_load");
                if(conditions.empty())rejected.push_back("no_condition");
                for(gimple *s:conditions) {
                    gcond *c=as_a<gcond *>(s);bool repeated=false;
                    for(tree value:{gimple_cond_lhs(c),gimple_cond_rhs(c)})
                        if(TREE_CODE(value)==SSA_NAME) {
                            gimple *def=SSA_NAME_DEF_STMT(value);basic_block bb=def?gimple_bb(def):nullptr;
                            if(bb&&body.count(bb->index)&&load_statement(def))repeated=true;
                        }
                    if(!repeated)rejected.push_back("condition_not_repeated_load");
                    if(gimple_cond_code(c)!=EQ_EXPR&&gimple_cond_code(c)!=NE_EXPR)rejected.push_back("unsupported_relation");
                }
                fprintf(output,"{\"schema_version\":1,\"producer\":\"gcc_gimple_api\",\"function\":");
                quoted(IDENTIFIER_POINTER(DECL_NAME(fn->decl)));
                fprintf(output,",\"translation_unit\":");quoted(main_input_filename);
                fprintf(output,",\"header_bb\":%d,\"latch_bb\":%d,\"candidate\":%s,\"blocks\":[",head->index,latch->index,rejected.empty()?"true":"false");
                bool first=true;for(int index:body){fprintf(output,"%s%d",first?"":",",index);first=false;}
                fprintf(output,"],\"rejections\":[");first=true;
                for(const std::string &r:rejected){if(!first)fputc(',',output);quoted(r.c_str());first=false;}
                fprintf(output,"],\"loads\":[");first=true;
                for(gimple *s:loads) {
                    if(!first)fputc(',',output);
                    first=false;
                    fprintf(output,"{\"result\":");quoted(expr(gimple_assign_lhs(s)).c_str());
                    fprintf(output,",\"reference\":");quoted(expr(gimple_assign_rhs1(s)).c_str());
                    fprintf(output,",\"volatile\":%s,\"location\":",gimple_has_volatile_ops(s)?"true":"false");location(gimple_location(s));fputc('}',output);
                }
                fprintf(output,"],\"predicates\":[");first=true;
                for(gimple *s:conditions) {
                    if(!first)fputc(',',output);
                    first=false;gcond *c=as_a<gcond *>(s);
                    edge yes=nullptr,no=nullptr;edge x;edge_iterator xi;
                    FOR_EACH_EDGE(x,xi,gimple_bb(s)->succs){if(x->flags&EDGE_TRUE_VALUE)yes=x;if(x->flags&EDGE_FALSE_VALUE)no=x;}
                    fprintf(output,"{\"comparison\":");quoted(get_tree_code_name(gimple_cond_code(c)));
                    fprintf(output,",\"lhs\":");operand(gimple_cond_lhs(c),body);
                    fprintf(output,",\"rhs\":");operand(gimple_cond_rhs(c),body);
                    fprintf(output,",\"true_stays_in_loop\":%s,\"false_stays_in_loop\":%s,\"location\":",yes&&body.count(yes->dest->index)?"true":"false",no&&body.count(no->dest->index)?"true":"false");
                    location(gimple_location(s));fputc('}',output);
                }
                fprintf(output,"]}\n");
            }
        }
        fflush(output);if(owned)free_dominance_info(CDI_DOMINATORS);return 0;
    }
};
static void finish(void *,void *) {if(output)fclose(output);output=nullptr;}
int plugin_init(plugin_name_args *args,plugin_gcc_version *version) {
    if(!plugin_default_version_check(version,&gcc_version))return 1;
    const char *path=nullptr;
    for(int i=0;i<args->argc;++i)if(!strcmp(args->argv[i].key,"output"))path=args->argv[i].value;
    if(!path||(output=fopen(path,"w"))==nullptr)return 1;
    register_pass_info info{new poll_pass(g),"optimized",1,PASS_POS_INSERT_BEFORE};
    register_callback(args->base_name,PLUGIN_PASS_MANAGER_SETUP,nullptr,&info);
    register_callback(args->base_name,PLUGIN_FINISH,finish,nullptr);return 0;
}
