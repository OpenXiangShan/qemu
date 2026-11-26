/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Hand-countable main ELF: both sides cover branch directions. */
.option push
.option norvc
.section .text
.globl _start
.type _start,@function
_start:
    ld t0,0(sp)
    li t1,1
    beq t0,t1,left
    li a0,0
    j done
left:
    li a0,0
done:
    li a7,93
    ecall
.size _start,.-_start
.globl never
.type never,@function
never:
    addi a0,a0,7
    ret
.size never,.-never
.option pop
