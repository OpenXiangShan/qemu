/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Read-only GIMPLE facts, observed before the same optimized pass as poll_ir. */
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
#include "internal-fn.h"
#include <set>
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
    if (!t) return "";
    char *buffer=nullptr;size_t size=0;FILE *stream=open_memstream(&buffer,&size);
    print_generic_expr(stream,t,TDF_NONE);fclose(stream);
    std::string text(buffer?buffer:"");free(buffer);return text;
}
static std::string text(gimple *s) {
    char *buffer=nullptr;size_t size=0;FILE *stream=open_memstream(&buffer,&size);
    print_gimple_stmt(stream,s,0,TDF_NONE);fclose(stream);
    std::string result(buffer?buffer:"");free(buffer);return result;
}
static void location(location_t loc) {
    expanded_location x=expand_location(loc);
    fprintf(output,"{\"file\":");quoted(x.file);
    fprintf(output,",\"line\":%d,\"column\":%d}",x.line,x.column);
}
static void values(tree t, std::set<unsigned> &ssa, std::set<tree> &decls) {
    if (!t) return;
    if (TREE_CODE(t)==SSA_NAME) {
        if (!virtual_operand_p(t)) ssa.insert(SSA_NAME_VERSION(t));
        return;
    }
    if (DECL_P(t)) {if(TREE_CODE(t)==VAR_DECL||TREE_CODE(t)==PARM_DECL)decls.insert(t);return;}
    if (TYPE_P(t)||CONSTANT_CLASS_P(t)) return;
    if (TREE_CODE(t)==TREE_LIST) {
        values(TREE_VALUE(t),ssa,decls);values(TREE_CHAIN(t),ssa,decls);return;
    }
    if (TREE_CODE(t)==CONSTRUCTOR) {
        unsigned index;tree value;
        FOR_EACH_CONSTRUCTOR_VALUE(CONSTRUCTOR_ELTS(t),index,value) values(value,ssa,decls);
        return;
    }
    if (!EXPR_P(t)) return;
    for(int i=0;i<TREE_OPERAND_LENGTH(t);++i) values(TREE_OPERAND(t,i),ssa,decls);
}
static void stmt(gimple *s, unsigned index, function *fn) {
    tree lhs=gimple_get_lhs(s);std::set<unsigned> uses;std::set<tree> decls;
    fprintf(output,"{\"id\":%u,\"kind\":",index);quoted(gimple_code_name[gimple_code(s)]);
    fprintf(output,",\"text\":");quoted(text(s).c_str());
    fprintf(output,",\"location\":");location(gimple_location(s));
    fprintf(output,",\"volatile\":%s,\"memory_vdef\":%s,\"memory_vuse\":%s",
            gimple_has_volatile_ops(s)?"true":"false",gimple_vdef(s)?"true":"false",gimple_vuse(s)?"true":"false");
    fprintf(output,",\"def\":");
    if (lhs&&TREE_CODE(lhs)==SSA_NAME)fprintf(output,"%u",SSA_NAME_VERSION(lhs));else fprintf(output,"null");
    fprintf(output,",\"lhs\":");quoted(expr(lhs).c_str());
    fprintf(output,",\"lhs_kind\":");quoted(lhs?get_tree_code_name(TREE_CODE(lhs)):"none");
    fprintf(output,",\"lhs_type\":");quoted(lhs&&TREE_TYPE(lhs)?get_tree_code_name(TREE_CODE(TREE_TYPE(lhs))):"none");
    if (gimple_code(s)==GIMPLE_PHI) {
        gphi *p=as_a<gphi *>(s);
        for(unsigned j=0;j<gimple_phi_num_args(p);++j) values(gimple_phi_arg_def(p,j),uses,decls);
    } else {
        for(unsigned j=0;j<gimple_num_ops(s);++j) {
            tree op=gimple_op(s,j);
            if (op==lhs&&lhs&&TREE_CODE(lhs)==SSA_NAME) continue;
            values(op,uses,decls);
        }
    }
    fprintf(output,",\"uses\":[");bool first=true;
    for(unsigned u:uses){fprintf(output,"%s%u",first?"":",",u);first=false;}
    fprintf(output,"],\"declarations\":[");first=true;
    for(tree d:decls) {
        if(!first)fputc(',',output);
        first=false;
        fprintf(output,"{\"name\":");quoted(DECL_NAME(d)?IDENTIFIER_POINTER(DECL_NAME(d)):"");
        fprintf(output,",\"uid\":%u,\"local\":%s,\"parameter\":%s,\"volatile\":%s}",
          DECL_UID(d),DECL_CONTEXT(d)==fn->decl?"true":"false",TREE_CODE(d)==PARM_DECL?"true":"false",TREE_THIS_VOLATILE(d)?"true":"false");
    }
    fprintf(output,"]");
    if (is_gimple_assign(s)) {
        fprintf(output,",\"operation\":");quoted(get_tree_code_name(gimple_assign_rhs_code(s)));
        fprintf(output,",\"is_load\":%s,\"is_store\":%s,\"rhs\":",
            gimple_assign_load_p(s)?"true":"false",gimple_store_p(s)?"true":"false");
        quoted(expr(gimple_assign_rhs1(s)).c_str());
        std::set<unsigned> data_uses, address_uses;std::set<tree> ignored;
        for(unsigned j=1;j<gimple_num_ops(s);++j) values(gimple_op(s,j),data_uses,ignored);
        if(lhs&&TREE_CODE(lhs)!=SSA_NAME)values(lhs,address_uses,ignored);
        fprintf(output,",\"value_uses\":[");first=true;
        for(unsigned u:data_uses){fprintf(output,"%s%u",first?"":",",u);first=false;}
        fprintf(output,"],\"address_uses\":[");first=true;
        for(unsigned u:address_uses){fprintf(output,"%s%u",first?"":",",u);first=false;}
        fprintf(output,"]");
    }
    if (gimple_code(s)==GIMPLE_CALL) {
        tree callee=gimple_call_fndecl(s);
        fprintf(output,",\"internal_call\":%s,\"internal_name\":",gimple_call_internal_p(s)?"true":"false");
        if(gimple_call_internal_p(s))quoted(internal_fn_name(gimple_call_internal_fn(s)));else fprintf(output,"null");
        fprintf(output,",\"callee\":");
        if(callee&&DECL_NAME(callee))quoted(IDENTIFIER_POINTER(DECL_NAME(callee)));else fprintf(output,"null");
        fprintf(output,",\"call_expression\":");
        quoted(gimple_call_internal_p(s)?"":expr(gimple_call_fn(s)).c_str());
        fprintf(output,",\"arguments\":[");
        for(unsigned j=0;j<gimple_call_num_args(s);++j) {
            if(j)fputc(',',output);
            quoted(expr(gimple_call_arg(s,j)).c_str());
        }
        fprintf(output,"]");
    }
    fputc('}',output);
}
static const pass_data data={GIMPLE_PASS,"full_ir_observer",OPTGROUP_NONE,TV_NONE,PROP_cfg|PROP_ssa,0,0,0,0};
class full_pass:public gimple_opt_pass {
public:
    explicit full_pass(gcc::context *ctx):gimple_opt_pass(data,ctx){}
    opt_pass *clone() override{return new full_pass(g);}
    unsigned int execute(function *fn) override {
        fprintf(output,"{\"function\":");quoted(IDENTIFIER_POINTER(DECL_NAME(fn->decl)));
        fprintf(output,",\"translation_unit\":");quoted(main_input_filename);
        fprintf(output,",\"blocks\":[");bool first=true;basic_block bb;unsigned id=0;
        FOR_EACH_BB_FN(bb,fn) {
            if(!first)fputc(',',output);
            first=false;
            fprintf(output,"{\"index\":%d,\"successors\":[",bb->index);
            bool ef=true;edge e;edge_iterator ei;
            FOR_EACH_EDGE(e,ei,bb->succs) {
                fprintf(output,"%s{\"target\":%d,\"flags\":%d}",ef?"":",",e->dest->index,e->flags);ef=false;
            }
            fprintf(output,"],\"statements\":[");bool sf=true;
            for(gphi_iterator it=gsi_start_phis(bb);!gsi_end_p(it);gsi_next(&it)) {
                if(!sf)fputc(',',output);
                sf=false;stmt(it.phi(),id++,fn);
            }
            for(gimple_stmt_iterator it=gsi_start_bb(bb);!gsi_end_p(it);gsi_next(&it)) {
                gimple *s=gsi_stmt(it);if(is_gimple_debug(s))continue;
                if(!sf)fputc(',',output);
                sf=false;stmt(s,id++,fn);
            }
            fprintf(output,"]}");
        }
        fprintf(output,"]}\n");fflush(output);return 0;
    }
};
static void finish(void *,void *) {if(output)fclose(output);output=nullptr;}
int plugin_init(plugin_name_args *args,plugin_gcc_version *version) {
    if(!plugin_default_version_check(version,&gcc_version))return 1;
    const char *path=nullptr;
    for(int i=0;i<args->argc;++i)if(!strcmp(args->argv[i].key,"output"))path=args->argv[i].value;
    if(!path||(output=fopen(path,"w"))==nullptr)return 1;
    register_pass_info info{new full_pass(g),"optimized",1,PASS_POS_INSERT_BEFORE};
    register_callback(args->base_name,PLUGIN_PASS_MANAGER_SETUP,nullptr,&info);
    register_callback(args->base_name,PLUGIN_FINISH,finish,nullptr);return 0;
}
