/* SPDX-License-Identifier: GPL-2.0-or-later */
.option norvc
.option arch, +v
.section .text.entry
.globl _start
_start:
    la sp, stack_top
    la t0, machine_fail
    csrw mtvec, t0
    li t0, -1
    csrw pmpaddr0, t0
    li t0, 0x1f
    csrw pmpcfg0, t0
    li t0, -1
    csrw 0x30c, t0
    li t0, 0x222
    csrw mideleg, t0
    li t0, 7
    csrw mcounteren, t0
    li t0, (1 << 11) | (3 << 13) | (3 << 9)
    csrw mstatus, t0
    la t0, main
    csrw mepc, t0
    mret
machine_fail:
    csrr a1, mcause
    csrr a2, mepc
    csrr a3, mtval
    tail fail
.globl checkpoint_boundary
checkpoint_boundary:
    addi sp, sp, -16
    sd s2, 0(sp)
    li s2, 0x123456789abcdef0
    fmv.d.x ft0, s2
    vsetivli zero, 2, e64, m1, ta, ma
    vmv.v.x v8, s2
    li t0, 5
    csrw vcsr, t0
    li t0, 1
    csrw vstart, t0
#ifndef BASELINE
    .word 0x0000006b
#endif
    li t0, 0x123456789abcdef0
    bne s2, t0, machine_fail
    fmv.x.d t0, ft0
    bne s2, t0, machine_fail
    csrr t0, vstart
    li t1, 1
    bne t0, t1, machine_fail
    csrw vstart, zero
    csrr t0, vcsr
    li t1, 5
    bne t0, t1, machine_fail
    vmv.x.s t0, v8
    bne t0, s2, machine_fail
    ld s2, 0(sp)
    addi sp, sp, 16
    ret
.section .bss
.balign 16
.space 8192
stack_top:
