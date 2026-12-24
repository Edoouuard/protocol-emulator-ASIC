/*
 * clk_bits: clock bits out and in at the same time, LSB first. The clock is
 * uo_out[1]; JTAG and SWD differ only in the data pins they give it.
 * SPDX-License-Identifier: Apache-2.0
 *
 *   a0 = bits to send        a5 = how many clocks (1 or more)
 *   a2 = output pin number   a3 = input pin number
 *   a1 = bits received: each one enters at bit 31, so after 32 clocks (in one
 *        call or several) a1 is the word, first bit in bit 0
 * Clobbers a0, a5, t0, t1, t2.
 *
 * One clock is four equal slots of CLK_HALF / 2 cycles:
 *
 *         out     rise    in      fall
 *   CLK   ________/~~~~~~~~~~~~~~~\_______   data out: set half a CLK_HALF before
 *                                            the rising edge, held for 3 slots after
 *
 * The input is read between the two edges: 3 slots after the last falling edge,
 * where a JTAG device changes it, and 1 slot after the rising edge, where an
 * SWD device changes it.
 */
#include "pinv.h"

#ifndef CLK_HALF
#define CLK_HALF 40                 /* 500 kHz at 40 MHz */
#endif

    .text
    .globl clk_bits
    .balign 4                       /* 32-bit instructions: 6 cycles when aligned */
clk_bits:
    PINV_BUDGET(CLK_HALF / 2)
    .option push
    .option norvc
    li   t1, CLK_HALF / 2
    li   t2, 1                      /* clock pin number, and a 1 to drive on it */
    TIME(t0)
    addi t0, t0, 12 + CLK_HALF / 2
    SET_TIMER(t0, t1)
    WAIT_TICK(zero)                 /* the loop always starts from a met deadline */
1:  SHIFT_OUT(a0, a0, a2)
    addi a5, a5, -1
    SHIFT_OUT(zero, t2, t2)         /* rising edge */
    SHIFT_IN(a1, a1, a3)
    SHIFT_OUT(zero, zero, t2)       /* falling edge */
    bnez a5, 1b
    WAIT_TICK(zero)
    .option pop
    ret
