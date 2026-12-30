.option norvc
.section .boot,"ax"
.global _start
_start:
    csrr a0, mhartid
    li t0, 0x81000000
    jr t0
.section .text.entry,"ax"
.global enter_supervisor
enter_supervisor:
    la t0, failed_trap
    csrw mtvec, t0
    li t0, -1
    csrw pmpaddr0, t0
    li t0, 0xf
    csrw pmpcfg0, t0
    li t0, -1
    csrw mcounteren, t0
    li sp, 0x81100000
    slli t0, a0, 14
    add sp, sp, t0
    li t0, 0x800
    csrw mstatus, t0
    la t0, main
    csrw mepc, t0
    mret
failed_trap:
    li a0, 77
    .word 0x0000006b
    j failed_trap
