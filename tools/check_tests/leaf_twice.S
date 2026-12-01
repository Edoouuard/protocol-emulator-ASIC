/* EXPECT proven
 * The same leaf function called twice between an anchor and a deadline. Each
 * call returns to its own call site: no false loop, and the worst case counts
 * the function twice. */
#include "pinv.h"
    .section .text.start
    .globl _start
_start:
    PINV_BUDGET(80)
    TIME(t0)
    addi t0, t0, 80
    call f
    call f
    WAIT_UNTIL(zero, t0)
    j    _start
f:
    addi a1, a1, 1
    bnez a1, 1f
    addi a2, a2, 1
1:  ret
