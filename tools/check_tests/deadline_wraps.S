/* EXPECT rejected: can be missed
 * The deadline is the anchor + 2^32 + 40: on a 32-bit counter, 40 cycles away. */
#include "pinv.h"
    .section .text.start
    .globl _start
_start:
    TIME(t0)
    li   a1, 0x7fffffff
    add  t0, t0, a1
    add  t0, t0, a1
    addi t0, t0, 42
    .rept 60
    nop
    .endr
    WAIT_UNTIL(zero, t0)
1:  j    1b
