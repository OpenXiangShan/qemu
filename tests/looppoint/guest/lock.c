/* One shared address space, two harts, S-mode: lock owner + waiting peer. */
#include <stdint.h>
static uint64_t lock_word, ready, waiting, done, shared_result, owner_iterations;
static uint64_t progress[2];
static inline void signal_nemu(uint64_t code) {
    register uint64_t a0 __asm__("a0") = code;
    __asm__ volatile (".word 0x0000006b" : "+r"(a0) :: "memory");
}
static void print(const char *s) {
    volatile uint8_t *uart = (void *)0x310b0000;
    while (*s) *uart = *s++;
}
static void fail(void) {
    print("LOCK_FIXTURE_FAIL\n");
    signal_nemu(99);
    for (;;) {}
}
__attribute__((noinline)) static void owner_loop(void) {
    for (uint64_t i = 0; i < 200000; i++) {
        __asm__ volatile (".global owner_marker\nowner_marker:" ::: "memory");
        owner_iterations++;
    }
}
__attribute__((noinline)) static void waiter_lock(void) {
    while (__atomic_exchange_n(&lock_word, 1, __ATOMIC_ACQUIRE)) {
        __asm__ volatile ("nop" ::: "memory");
    }
}
int main(uint64_t hart) {
    /* s2 must survive an actual checkpoint restore on each hart. */
    register uint64_t canary __asm__("s2") = 0x12345000 + hart;
    uint64_t time_sample;
    __asm__ volatile ("" : "+r"(canary));
    __asm__ volatile ("rdtime %0" : "=r"(time_sample));
    if (time_sample == UINT64_MAX) fail();
    signal_nemu(0x101);
    if (hart == 0) {
        if (__atomic_exchange_n(&lock_word, 1, __ATOMIC_ACQUIRE)) fail();
        shared_result = 41;
        __atomic_store_n(&ready, 1, __ATOMIC_RELEASE);
        while (!__atomic_load_n(&waiting, __ATOMIC_ACQUIRE)) {}
        owner_loop();
        __asm__ volatile ("" : "+r"(canary));
        if (canary != 0x12345000 || owner_iterations != 200000) fail();
        progress[0] = 1;
        __atomic_store_n(&lock_word, 0, __ATOMIC_RELEASE);
        while (!__atomic_load_n(&done, __ATOMIC_ACQUIRE)) {}
        if (shared_result != 42 || progress[1] != 1) fail();
        print("LOCK_FIXTURE_PASS owner=1 waiter=1 result=42 iterations=200000\n");
    } else {
        while (!__atomic_load_n(&ready, __ATOMIC_ACQUIRE)) {}
        __atomic_store_n(&waiting, 1, __ATOMIC_RELEASE);
        waiter_lock();
        __asm__ volatile ("" : "+r"(canary));
        if (canary != 0x12345001 || shared_result != 41) fail();
        shared_result++;
        progress[1] = 1;
        __atomic_store_n(&lock_word, 0, __ATOMIC_RELEASE);
        signal_nemu(0x102);
        __atomic_store_n(&done, 1, __ATOMIC_RELEASE);
    }
    /* The peer has reported exit before publishing done. */
    if (hart == 0) {
        signal_nemu(0x102);
        signal_nemu(0);
    }
    for (;;) __asm__ volatile ("nop");
}
