/*
 * put_hex: print the 32 bits of a2 as 8 hexadecimal digits and a newline.
 * SPDX-License-Identifier: Apache-2.0
 *
 * put_hex_n: print only the top a3 digits, and a newline.
 *
 * Called with `jal a4, put_hex` (it calls uart_tx, which uses ra).
 * Clobbers a0, a2, a3, a5, t0, t1, t2.
 */
#include "pinv.h"

    .text
    .globl put_hex, put_hex_n
put_hex:
    li   a3, 8
put_hex_n:
1:  srli a0, a2, 28               /* top digit */
    slli a2, a2, 4
    li   a5, 10
    bltu a0, a5, 2f
    addi a0, a0, 'A' - '0' - 10
2:  addi a0, a0, '0'
    call uart_tx
    addi a3, a3, -1
    bnez a3, 1b
    li   a0, '\n'
    call uart_tx
    jr   a4
