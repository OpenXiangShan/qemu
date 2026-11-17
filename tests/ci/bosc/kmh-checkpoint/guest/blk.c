/* SPDX-License-Identifier: GPL-2.0-or-later */
/* A live, nonzero-index virtqueue crosses the checkpoint boundary. */
#include <stdint.h>
#include <stddef.h>
#define BLK 0x310a0000UL
#define UART 0x310b0000UL
#define AM 0x31100000UL
#define AS 0x31120000UL
#define R32(a) (*(volatile uint32_t *)(uintptr_t)(a))
#define W32(a,v) (R32(a) = (v))
#define CSR_W(n,v) __asm__ volatile("csrw " #n ",%0" :: "r"((uint64_t)(v)) : "memory")
#define CSR_R(n) ({ uint64_t v; __asm__ volatile("csrr %0," #n : "=r"(v)); v; })
static void fence(void) { __asm__ volatile("fence rw,rw" ::: "memory"); }
static void puts(const char *p) {
    while (*p) { while (!(R32(UART + 20) & 0x20)) {} W32(UART, *p++); }
}
static void hex(uint64_t v) {
    for (int i=60;i>=0;i-=4) { unsigned n=(v>>i)&15; W32(UART,n<10?'0'+n:'a'+n-10); }
}
static void finish(int bad) {
    register uint64_t result __asm__("a0") = bad;
    __asm__ volatile(".word 0x0005006b" :: "r"(result) : "memory");
    for (;;) {}
}
void fail(uint64_t unused, uint64_t cause, uint64_t pc, uint64_t val) {
    (void)unused;
    puts("CPT_FAIL "); hex(cause); hex(pc); hex(val); puts("\n"); finish(1);
}
#define CHECK(x) do { if (!(x)) fail(0,__LINE__,0,0); } while (0)
struct desc { uint64_t addr; uint32_t len; uint16_t flags, next; };
static unsigned char ring[8192] __attribute__((aligned(4096)));
static struct { uint32_t type, reserved; uint64_t sector; } request;
static unsigned char data[512] __attribute__((aligned(64)));
static volatile unsigned char status;
static volatile uint32_t interrupts;
static volatile uint64_t sentinel;
static uint16_t index;
static void indirect(unsigned sel, uint64_t val) { CSR_W(0x150,sel); CSR_W(0x151,val); }
void __attribute__((interrupt("supervisor"))) supervisor_trap(void) {
    uint64_t cause=CSR_R(scause);
    if (cause != (1ULL<<63 | 9)) fail(0,cause,CSR_R(sepc),CSR_R(stval));
    uint64_t irq=CSR_R(0x15c);
    if ((irq>>16) != 20) fail(0,irq,0,0);
    W32(BLK+0x64,R32(BLK+0x60));
    CSR_W(0x15c,0);
    interrupts++;
}
static void io(unsigned type, unsigned sector) {
    struct desc *d=(void *)ring;
    volatile uint16_t *avail=(void *)(ring+128);
    volatile uint16_t *used=(void *)(ring+4096);
    unsigned before=interrupts;
    request.type=type; request.sector=sector; status=0xff;
    d[0]=(struct desc){(uintptr_t)&request,16,1,1};
    d[1]=(struct desc){(uintptr_t)data,512,(uint16_t)(1|(type==0?2:0)),2};
    d[2]=(struct desc){(uintptr_t)&status,1,2,0};
    if (type==4) d[0].next=2;
    avail[2+(index%8)]=0;
    fence(); avail[1]=++index; fence(); W32(BLK+0x50,0);
    for (unsigned long spins=0; used[1]!=index || interrupts==before; spins++) {
        if (spins==100000000) fail(0,0xdead,index,interrupts);
    }
    fence(); CHECK(status==0); CHECK(R32(BLK+0x60)==0);
}
static volatile unsigned stage;
extern void checkpoint_boundary(unsigned hart);
void main(unsigned hart) {
#ifdef DUAL
    if (!hart) {
        while (__atomic_load_n(&stage, __ATOMIC_ACQUIRE) != 1) {}
        checkpoint_boundary(hart);
        while (__atomic_load_n(&stage, __ATOMIC_ACQUIRE) != 2) {}
        CHECK(sentinel == 0x1122334455667788UL);
        CHECK(index == 4 && interrupts == 4);
        for (unsigned i = 0; i < 512; i++)
            CHECK(data[i] == (unsigned char)(i * 13 + 47));
        puts("CPT_DUAL_PASS hart0-shared hart1-irq-io\n");
        finish(0);
    }
#else
    (void)stage;
#endif
    W32(UART+12,0x80); W32(UART,27); W32(UART+4,0);
    W32(UART+12,3); W32(UART+4,0);
    CSR_W(stvec,(uintptr_t)supervisor_trap);
    W32(AM+0x1bc0,0x3a800); W32(AM+0x1bc4,4<<12);
    W32(AM+0x1bc8,0x3b000); W32(AM+0x1bcc,3<<20);
    W32(AM+15*4,0x400);
    W32(AS,4); W32(AS+15*4,4); W32(AS+0x3000+15*4,(hart<<18)|20);
    W32(AS+0x1edc,15); W32(AS,0x104);
    indirect(0x70,0); indirect(0x72,0); indirect(0xc0,1UL<<20); indirect(0x70,1);
    CSR_W(sie,1UL<<9); CSR_W(sstatus,2 | (3<<13) | (3<<9));
    CHECK(R32(BLK)==0x74726976); CHECK(R32(BLK+4)==1);
    W32(BLK+0x70,0); W32(BLK+0x70,3);
    W32(BLK+0x24,0); W32(BLK+0x20,1U<<9); /* FLUSH */
    W32(BLK+0x28,4096); W32(BLK+0x30,0); W32(BLK+0x38,8);
    W32(BLK+0x3c,4096); W32(BLK+0x40,(uintptr_t)ring>>12);
    W32(BLK+0x70,7);
    io(0,0);
    for (unsigned i=0;i<512;i++) CHECK(data[i]==(unsigned char)(i*17+3));
    sentinel=0x1122334455667788UL;
    puts("CPT_READY\n");
#ifdef DUAL
    __atomic_store_n(&stage, 1, __ATOMIC_RELEASE);
#endif
    checkpoint_boundary(hart);
    puts("CPT_CPU_PASS GPR/FPR/vector/vstart/vcsr/RAM\n");
    CHECK(sentinel==0x1122334455667788UL); CHECK(index==1); CHECK(interrupts==1);
    CHECK(R32(BLK+0x70)==7); CHECK(R32(BLK+0x40)==((uintptr_t)ring>>12));
    puts("CPT_QUEUE_PASS index=1 irq=1 no-reinit\n");
    for (unsigned i=0;i<512;i++) data[i]=i*13+47;
    io(1,16); puts("CPT_WRITE_PASS\n");
    io(4,0); puts("CPT_FLUSH_PASS\n");
    for (unsigned i=0;i<512;i++) data[i]=0;
    io(0,16);
    for (unsigned i=0;i<512;i++) CHECK(data[i]==(unsigned char)(i*13+47));
    CHECK(interrupts==4); CHECK(index==4);
    puts("CPT_READBACK_PASS index=4 irq=4\n");
    W32(BLK+0x70,0); CHECK(R32(BLK+0x70)==0);
    puts("CPT_RESET_PASS\n");
    puts("CPT_BLK_PASS\n");
#ifdef DUAL
    __atomic_store_n(&stage, 2, __ATOMIC_RELEASE);
    for (;;) {}
#else
    finish(0);
#endif
}
