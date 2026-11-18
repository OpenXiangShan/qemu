/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef HART_MASK
#define HART_MASK 1
#endif
#ifndef SNAP_PRIV
#define SNAP_PRIV 1
#endif
#ifndef UART_PA
#define UART_PA 0x310b0000
#endif
    .option arch, +h
    .option norvc
    .section .text
    .globl _start
_start:
    csrr a6, mhartid
    la sp, stacks
    addi t0, a6, 1
    slli t0, t0, 12
    add sp, sp, t0
    li t0, -1
    csrw pmpaddr0, t0
    li t0, 0x1f
    csrw pmpcfg0, t0
    la t0, trap
    csrw mtvec, t0
    li t0, -1
    csrw 0x30c, t0
    csrw 0x10c, t0
    li t0, 0x6000 | 0x600
    csrs mstatus, t0
    li t0, 0x70
    csrw 0x150, t0
    li t0, 1
    csrw 0x151, t0
    li t0, 0xc0
    csrw 0x150, t0
    li t0, 1
    addi t1, a6, 21
    sll t0, t0, t1
    csrw 0x151, t0
    /* EIP remains empty at the portable save boundary. */
    li t0, 0x80
    csrw 0x150, t0
    csrw 0x151, zero
    /* Machine timer pending, masked until the trap handler checks it. */
    li t0, 0x38004000
    slli t1, a6, 3
    add t0, t0, t1
    sd a6, 0(t0)
    li t0, 0x38000000
    slli t1, a6, 2
    add t0, t0, t1
    andi t1, a6, 1
    sw t1, 0(t0)
    csrw mie, zero
    bnez a6, 1f
    li t0, 0x31100000
    li t1, 4
    sw t1, 252(t0)
    /* Source 63 is idle and within Kunminghu's 96-source APLIC. */
    li t1, 63
    /* Enable the configured source without leaving a pending IRQ. */
    li t2, 0x1edc
    add t2, t2, t0
    sw t1, 0(t2)
1:  li s2, 0x123456789abcdef
    add s2, s2, a6
    la t0, sentinels
    slli t1, a6, 3
    add t0, t0, t1
    sd s2, 0(t0)
    csrw sscratch, s2
    fmv.d.x fs4, s2
    li t0, 2
    vsetvli zero, t0, e64, m1, ta, ma
    vmv.v.x v24, s2
    csrwi vcsr, 3
#ifdef SNAP_VMASK
    # Set distinct HS and VS banks, and actually enable both translation stages.
    la t0, hs_trap
    csrw stvec, t0
    li t0, 0x12345
    add t0, t0, a6
    csrw htimedelta, t0
    li t0, 7
    csrw mcounteren, t0
    csrw hcounteren, t0
    li t0, (1 << 63)
    csrw 0x30a, t0
    csrw 0x60a, t0
    li t0, -1
    csrw 0x14d, t0
    csrw 0x24d, t0
    csrw 0x60c, t0
    csrw 0x10c, t0
    li t0, 0x444
    csrw hideleg, t0
    csrw mideleg, t0
    la t0, g_root
    srli t0, t0, 12
    li t1, (8 << 60)
    or t0, t0, t1
    csrw hgatp, t0
    la t0, vs_root
    srli t0, t0, 12
    or t0, t0, t1
    csrw vsatp, t0
    la t0, vs_trap
#if SNAP_PRIV == 0
    li t1, 0x40000000
    sub t0, t0, t1
#endif
    csrw vstvec, t0
    csrw vsscratch, s2
    li t0, 0x6000 | 0x600 | (2 << 32) | 2
#if SNAP_PRIV == 0
    li t1, (1 << 18)
    or t0, t0, t1
#endif
    csrw vsstatus, t0
    # All guest files contain nonzero delivery/threshold/enable state. File 1
    # is selected; the M trap later checks the other four independently.
    li t3, 1
1:  slli t0, t3, 12
    csrw hstatus, t0
    li t0, 0x70
    csrw 0x250, t0
    li t0, 1
    csrw 0x251, t0
    li t0, 0x72
    csrw 0x250, t0
    addi t0, t3, 50
    csrw 0x251, t0
    li t0, 0xc0
    csrw 0x250, t0
    li t0, 1
    addi t1, t3, 20
    add t1, t1, a6
    sll t0, t0, t1
    csrw 0x251, t0
    addi t3, t3, 1
    li t0, 6
    bne t3, t0, 1b
    li t0, (1 << 12)
    csrw hstatus, t0
    hfence.gvma
    hfence.vvma
    li t0, SNAP_VMASK
    srl t0, t0, a6
    andi t0, t0, 1
    beqz t0, 1f
    li t0, (1 << 39)
    csrs mstatus, t0
    xori t0, s2, 0x100
    csrw sscratch, t0
1:
#endif
    la t0, snapshot
    csrw mepc, t0
    li t0, (3 << 11)
    csrc mstatus, t0
    li t0, (SNAP_PRIV << 11)
    csrs mstatus, t0
#ifdef BAD_M
    li t0, BAD_HART
    beq a6, t0, snapshot
#endif
#ifdef BAD_VIRT
    li t0, BAD_HART
    bne a6, t0, 1f
    li t0, (1 << 39)
    csrs mstatus, t0
1:
#endif
#ifdef BAD_VS_FILE
    li t0, BAD_HART
    bne a6, t0, 1f
    li t0, (1 << 12)
    csrw hstatus, t0
    li t0, 0xc0
    csrw 0x250, t0
    li t0, (1 << 20)
    csrw 0x251, t0
    csrw hstatus, zero
1:
#endif
    mret
snapshot:
    li t0, 1
    sll t0, t0, a6
    la t1, arrived
    amoor.d zero, t0, (t1)
1:  ld t2, 0(t1)
    li t3, HART_MASK
    bne t2, t3, 1b
    bnez a6, wait_resume
#if defined(QMP_TRIGGER)
    la a0, qmp_text
    jal puts
    /* The save operation publishes the native directory before resuming. */
    li t0, 0x92000008
1:  lw t1, 0(t0)
    li t2, 3
    bne t1, t2, 1b
#elif defined(INTERVAL_TRIGGER)
    li t0, 100000000
1:  addi t0, t0, -1
    bnez t0, 1b
#elif !defined(BASELINE)
    .word 0x0000006b
#endif
    la t0, resumed
    li t1, 1
    sd t1, 0(t0)
wait_resume:
    la t0, resumed
1:  ld t1, 0(t0)
    beqz t1, 1b
    li t0, 0x123456789abcdef
    add t0, t0, a6
    bne s2, t0, fail
    fmv.x.d t1, fs4
    bne t0, t1, fail
    vmv.x.s t1, v24
    bne t0, t1, fail
    csrr t1, vcsr
    li t0, 3
    bne t0, t1, fail
#if SNAP_PRIV == 1
    csrr t1, sscratch
    bne t1, s2, fail
    li t0, 0xc0
    csrw 0x150, t0
    csrr t1, 0x151
    li t0, 1
    addi t2, a6, 21
    sll t0, t0, t2
    bne t0, t1, fail
    li t0, 0x80
    csrw 0x150, t0
    csrr t1, 0x151
    bnez t1, fail
#endif
    li t0, 0x80000000
    ld t1, 0(t0)
    bnez t1, fail
    li t0, 0x31100000
    lw t1, 252(t0)
    li t2, 4
    bne t1, t2, fail
    li t2, 0x1e04
    add t2, t0, t2
    lw t1, 0(t2)
    li t2, 0x80000000
    slli t1, t1, 32
    srli t1, t1, 32
    bne t1, t2, fail
    la t0, sentinels
    slli t1, a6, 3
    add t0, t0, t1
    ld t1, 0(t0)
    bne t1, s2, fail
#ifdef SNAP_VMASK
    # The comparator is changed after the saved boundary. The returned guest
    # must take a real virtual timer interrupt and return through sret.
    li t0, SNAP_VMASK
    srl t0, t0, a6
    andi t0, t0, 1
    beqz t0, 2f
    li a7, 3
    ecall
1:  la t0, timer_seen
    slli t1, a6, 3
    add t0, t0, t1
    ld t1, 0(t0)
    beqz t1, 1b
2:
#endif
    # Check a zero DDR page as well as nonzero sentinels. The restore test
    # seeds this page through a loader before importing the saved RAM.
    li t0, 0x80800000
    ld t1, 0(t0)
    bnez t1, fail
    /* A real machine trap must work after firmware entry bytes are restored. */
    li a7, 0
    ecall
    li t0, 1
    sll t0, t0, a6
    la t1, finished
    amoor.d zero, t0, (t1)
1:  ld t2, 0(t1)
    li t3, HART_MASK
    bne t2, t3, 1b
    bnez a6, park
#ifdef SECOND_SLICE
    .word 0x0000006b
#endif
    la a0, pass_text
    jal puts
    li a7, 1
    ecall
park:
    j park
fail:
    la a0, fail_text
    jal puts
    li a7, 2
    ecall
    j park
trap:
    /* Preserve both scratch registers and advance past the test ecall. */
    addi sp, sp, -16
    sd t0, 0(sp)
    sd t1, 8(sp)
#ifdef SNAP_VMASK
    li t0, 3
    beq a7, t0, arm_timer
#endif
    bnez a7, exit_test
    csrr t0, mcause
    addi t0, t0, -8
    beqz t0, 1f
    addi t0, t0, -1
#ifdef SNAP_VMASK
    beqz t0, 1f
    addi t0, t0, -1
#endif
    bnez t0, trap_fail
1:  li t0, 0x38004000
    slli t1, a6, 3
    add t0, t0, t1
    ld t1, 0(t0)
    bne t1, a6, trap_fail
    li t0, 0x38000000
    slli t1, a6, 2
    add t0, t0, t1
    lw t0, 0(t0)
    andi t1, a6, 1
    bne t0, t1, trap_fail
    csrr t0, mip
    andi t0, t0, 0x80
    beqz t0, trap_fail
#ifdef SNAP_VMASK
    li t0, SNAP_VMASK
    srl t0, t0, a6
    andi t0, t0, 1
    beqz t0, 2f
    csrr t0, sscratch
    xori t1, s2, 0x100
    bne t0, t1, trap_fail
    csrr t0, vsscratch
    bne t0, s2, trap_fail
    csrr t0, satp
    bnez t0, trap_fail
    csrr t0, vsatp
    srli t0, t0, 60
    li t1, 8
    bne t0, t1, trap_fail
    csrr t0, hgatp
    srli t0, t0, 60
    bne t0, t1, trap_fail
    csrr t0, htimedelta
    li t1, 0x12345
    add t1, t1, a6
    bne t0, t1, trap_fail
    csrr t0, stvec
    la t1, hs_trap
    bne t0, t1, trap_fail
    csrr t0, vstvec
    la t1, vs_trap
#if SNAP_PRIV == 0
    li t0, 0x40000000
    sub t1, t1, t0
    csrr t0, vstvec
#endif
    bne t0, t1, trap_fail
    # Save the remaining temporaries used to check every guest file.
    addi sp, sp, -24
    sd t2, 0(sp)
    sd t3, 8(sp)
    sd t4, 16(sp)
    csrr t4, hstatus
    li t3, 1
3:  slli t0, t3, 12
    csrw hstatus, t0
    li t0, 0x72
    csrw 0x250, t0
    csrr t0, 0x251
    addi t1, t3, 50
    bne t0, t1, trap_fail
    li t0, 0xc0
    csrw 0x250, t0
    csrr t0, 0x251
    li t1, 1
    addi t2, t3, 20
    add t2, t2, a6
    sll t1, t1, t2
    bne t0, t1, trap_fail
    addi t3, t3, 1
    li t0, 6
    bne t3, t0, 3b
    csrw hstatus, t4
    ld t2, 0(sp)
    ld t3, 8(sp)
    ld t4, 16(sp)
    addi sp, sp, 24
2:
#endif
    csrr t0, mepc
    addi t0, t0, 4
    csrw mepc, t0
    ld t0, 0(sp)
    ld t1, 8(sp)
    addi sp, sp, 16
    mret
#ifdef SNAP_VMASK
arm_timer:
    csrr t0, 0x24d
    li t1, -1
    bne t0, t1, trap_fail
    csrr t0, 0x14d
    bne t0, t1, trap_fail
    # M-mode sets a comparator for VU as well as VS; interrupt state survives
    # the ensuing mret, and VS sret returns to the saved execution mode.
    csrr t0, time
    csrr t1, htimedelta
    add t0, t0, t1
    li t1, 100000
    add t0, t0, t1
    csrw 0x24d, t0
    li t0, 0x20
    csrw vsie, t0
    csrr t0, mepc
    addi t0, t0, 4
    csrw mepc, t0
    ld t0, 0(sp)
    ld t1, 8(sp)
    addi sp, sp, 16
    mret
hs_trap:
    j fail
vs_trap:
    addi sp, sp, -16
    sd t0, 0(sp)
    sd t1, 8(sp)
    csrr t0, scause
    li t1, (1 << 63) | 5
    bne t0, t1, fail
    li t0, -1
    csrw 0x14d, t0
    la t0, timer_seen
    slli t1, a6, 3
    add t0, t0, t1
    li t1, 1
    sd t1, 0(t0)
    ld t0, 0(sp)
    ld t1, 8(sp)
    addi sp, sp, 16
    sret
#endif
trap_fail:
    j fail
exit_test:
    li a0, 0x20
    la a1, exit_ok
    li t0, 1
    beq a7, t0, 1f
    la a1, exit_bad
1:  slli zero, zero, 0x1f
    ebreak
    srai zero, zero, 7
    j park
puts:
    li t0, UART_PA
1:  lbu t1, 0(a0)
    beqz t1, 3f
2:  lbu t2, 20(t0)
    andi t2, t2, 0x20
    beqz t2, 2b
    sw t1, 0(t0)
    addi a0, a0, 1
    j 1b
3:  ret
    .section .rodata
qmp_text: .asciz "CHECKPOINT_QMP_READY\n"
pass_text: .asciz "KMH_CPU_PASS\n"
fail_text: .asciz "KMH_CPU_FAIL\n"
    .balign 8
exit_ok: .quad 0x20026, 0
exit_bad: .quad 0x20026, 1
    .section .data
    .balign 8
arrived: .quad 0
resumed: .quad 0
finished: .quad 0
#ifdef SNAP_VMASK
    .section .data
    .balign 16384
g_root:
    .quad 0xdf, 0, 0x200000df
    .zero 16384 - 24
    .balign 4096
vs_root:
#if SNAP_PRIV == 0
    .quad 0xdf, 0x200000cf, 0x200000df
#else
    .quad 0xcf, 0, 0x200000cf
#endif
    .zero 4096 - 24
#endif
    .section .bss
#ifdef SNAP_VMASK
timer_seen: .space 16 * 8
#endif
    .balign 16
sentinels: .space 16 * 8
    .balign 16
stacks: .space 16 * 4096
