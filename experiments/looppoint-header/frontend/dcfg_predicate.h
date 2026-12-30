/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef LOOPPOINT_DCFG_PREDICATE_H
#define LOOPPOINT_DCFG_PREDICATE_H
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
static inline int lp_dcfg_register_number(const char *name) {
    static const char *abi[32]={"zero","ra","sp","gp","tp","t0","t1","t2","s0","s1","a0","a1","a2","a3","a4","a5","a6","a7","s2","s3","s4","s5","s6","s7","s8","s9","s10","s11","t3","t4","t5","t6"};
    if(!strcmp(name,"fp"))return 8;
    for(unsigned i=0;i<32;i++)if(!strcmp(name,abi[i]))return (int)i;
    if(name[0]=='x'&&name[1]){unsigned n=0;for(const char *p=name+1;*p;p++){if(*p<'0'||*p>'9')return -1;n=n*10+(*p-'0');if(n>31)return -1;}return (int)n;}
    return -1;
}
static inline bool lp_poll_branch(uint32_t op,unsigned size,unsigned *left,unsigned *right,bool *equal,int64_t *offset) {
    if(size==4 && (op&127)==0x63 && ((op>>12)&7)<=1) {
        *left=(op>>15)&31;*right=(op>>20)&31;*equal=((op>>12)&7)==0;
        uint32_t imm=((op>>31)<<12)|(((op>>7)&1)<<11)|(((op>>25)&63)<<5)|(((op>>8)&15)<<1);
        *offset=(int64_t)(int32_t)(imm<<19)>>19;return true;
    }
    if(size==2 && (op&3)==1 && ((op>>13)&7)>=6) {
        *left=8+((op>>7)&7);*right=0;*equal=((op>>13)&7)==6;
        uint32_t imm=(((op>>12)&1)<<8)|(((op>>10)&3)<<3)|(((op>>5)&3)<<6)|(((op>>3)&3)<<1)|(((op>>2)&1)<<5);
        *offset=(int64_t)(int32_t)(imm<<23)>>23;return true;
    }
    return false;
}

/* Generic branch operands for diagnostics; these do not admit wait filtering. */
static inline bool lp_probe_operands(uint32_t op,unsigned size,unsigned *left,unsigned *right,unsigned *relation,int64_t *offset) {
    bool equal;
    if(lp_poll_branch(op,size,left,right,&equal,offset)) {*relation=equal?0:1;return true;}
    if(size!=4||(op&127)!=0x63)return false;
    unsigned kind=(op>>12)&7;
    if(kind<4)return false;
    *left=(op>>15)&31;*right=(op>>20)&31;*relation=kind;
    uint32_t imm=((op>>31)<<12)|(((op>>7)&1)<<11)|(((op>>25)&63)<<5)|(((op>>8)&15)<<1);
    *offset=(int64_t)(int32_t)(imm<<19)>>19;return true;
}
static inline bool lp_probe_taken(unsigned relation,uint64_t left,uint64_t right) {
    switch(relation) {
        case 0:return left==right;
        case 1:return left!=right;
        case 4:return (int64_t)left<(int64_t)right;
        case 5:return (int64_t)left>=(int64_t)right;
        case 6:return left<right;
        case 7:return left>=right;
        default:return false;
    }
}

#endif
