/* EXPECT rejected: a register that PinV does not have
 * PinV has 16 registers: a write to x21 lands in x5, which holds the deadline. */
#include "pinv.h"
    .section .text.start
    .globl _start
_start:
    TIME(t0)
    addi t0, t0, 100
    .insn 0x00500A93            /* addi x21, x0, 5 */
    WAIT_UNTIL(zero, t0)
1:  j    1b
