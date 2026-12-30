/* Real plan decoder and online state machines, QEMU register reads stubbed. */
#include <assert.h>
#include "../frontend/dcfg_collect.c"
static uint64_t regs[32];
static Thread a={.id=1},b={.id=2};
bool qemu_plugin_read_register(struct qemu_plugin_register *handle, GByteArray *buf)
{
    g_byte_array_append(buf,(guint8 *)handle,8);
    return true;
}
static Insn instruction(uint64_t pc)
{
    RtSite *site=rt_site(pc);
    assert(site);
    return (Insn){.pc=pc,.size=site->size,.op=site->op,.runtime=site};
}
static void step(Thread *t, uint64_t pc)
{
    Insn x=instruction(pc);
    rt_exec(0,t,&x);
}
static void read_flag(uint64_t addr, uint64_t value)
{
    Insn x=instruction(0x100);
    step(&a,x.pc);
    rt_memory(&a,&x,addr,value,4,false);
    regs[14]=value;
    step(&a,0x104);
}
int main(int argc,char **argv)
{
    assert(argc==3);
    out_dir=argv[1];
    binary_hash=g_strnfill(64,'c');
    regbuf[0]=g_byte_array_new();
    for (unsigned i=1;i<32;i++) gpr[0][i]=(void *)&regs[i];
    assert(rt_init(g_build_filename(out_dir,"runtime-plan.tsv",NULL)));
    const char *test=argv[2];
    RtLoop *l=g_ptr_array_index(rt_loops,0);
    if (!strcmp(test,"unobserved")) {
        step(&a,0x108);
    } else if (l->kind==RT_COMPUTE) {
        Insn store=instruction(0x100);
        step(&a,0x100);rt_memory(&a,&store,0x900,1,4,true);
        step(&a,0x104);step(&a,0x108);step(&a,0x100);
        if (!strcmp(test,"separate")) {
            step(&a,0x104);step(&a,0x108);step(&a,0x10c);step(&a,0x100);
        }
        if (!strcmp(test,"thread")) {
            step(&b,0x100);rt_memory(&b,&store,0x904,1,4,true);
        } else rt_memory(&a,&store,0x904,1,4,true);
        step(&a,0x104);step(&a,0x108);step(&a,0x10c);
    } else if (l->kind==RT_POLL) {
        if (strcmp(test,"ready")) {
            read_flag(0x900,1);
            Insn writer=instruction(0x108);
            rt_memory(!strcmp(test,"self")?&a:&b,&writer,0x900,0,4,true);
        }
        read_flag(!strcmp(test,"wrong_address")?0x800:0x900,0);
        if (!strcmp(test,"late_self")) {
            Insn writer=instruction(0x108);
            rt_memory(&a,&writer,0x900,1,4,true);
        }
        if (strcmp(test,"unfinished")) step(&a,!strcmp(test,"wrong_edge")?0x100:0x108);
    } else if (l->kind==RT_COND) {
        step(&a,0x100);step(&a,0x104);
        regs[10]=123; regs[11]=456; step(&a,0x108);
        step(&a,0x200);
        if (!strcmp(test,"cond")) step(&b,0x300);
        regs[10]=0;step(&a,0x10c);step(&a,0x100);
        regs[7]=1;step(&a,0x104);step(&a,0x110);
    } else if (l->kind==RT_FUTEX) {
        regs[10]=4096; regs[11]=!strcmp(test,"wake")?1:128; regs[17]=98;
        step(&a,0x108);regs[10]=0;step(&a,0x10c);step(&a,0x100);
    } else if (l->kind==RT_RETRY) {
        step(&a,0x108);regs[13]=1;step(&a,0x10c);step(&a,!strcmp(test,"bad_sc")?0x110:0x100);
        step(&a,0x108);regs[13]=0;step(&a,0x10c);step(&a,0x110);
    }
    complete=true;
    rt_finish();
    return 0;
}
