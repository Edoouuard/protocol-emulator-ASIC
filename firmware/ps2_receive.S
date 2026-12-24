/*
 * PS/2 host demo: receives the bytes of a keyboard or mouse and prints them,
 * two hexadecimal digits and a newline each. Prints '?' instead of a byte with
 * a wrong start, parity or stop bit, or cut short.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Pins (open drain, external pull-ups): DATA = uio[0], CLK = uio[1].
 *
 * The device drives the clock (10 to 16.7 kHz) and both lines. A frame is 11
 * bits: start (0), 8 data bits LSB first, odd parity, stop (1), each valid
 * while CLK is low. DATA is sampled exactly PS2_SAMPLE cycles after CLK falls.
 *
 * Between two bytes the program holds CLK low, for at least 100 us: that is how
 * a PS/2 host tells the device to wait, so nothing is lost while it prints.
 */
#include "pinv.h"

#ifndef PS2_SAMPLE
#define PS2_SAMPLE 200              /* 5 us at 40 MHz */
#endif
#ifndef PS2_LIMIT
#define PS2_LIMIT 4000              /* longest half clock: 100 us at 40 MHz */
#endif
#ifndef PS2_INHIBIT
#define PS2_INHIBIT 4400            /* 110 us at 40 MHz */
#endif

#define CLK 0x200                   /* uio[1] */
#define DATA_PIN 8                  /* uio[0] */

    .section .text.start
    .globl _start
_start:
    /* An earlier program may have left any idle state (SET_IDLE): make sure that the
     * open-drain outputs are 0, so that they can only pull low, then release them. */
    li   a0, CLK | (1 << DATA_PIN)
    PIN_OUT(zero, zero, a0)
    PIN_DIR(zero, zero, a0)
    call uart_init
    li   s0, CLK
    li   s1, DATA_PIN
    li   t0, PS2_LIMIT
    SET_LIMIT(t0)
    li   a1, 0

receive:
    PIN_DIR(zero, zero, s0)         /* release CLK: the device may send */
    WAIT_PIN(zero, s0, s0)
1:  PIN_IN(zero)                    /* forget a timeout */
    WAIT_PIN(t0, s0, zero)          /* CLK falls: start bit */
    PIN_IN(a4)
    srli a4, a4, 16
    bnez a4, 1b                     /* nothing yet */
    li   a5, 11
2:  addi t0, t0, PS2_SAMPLE
    SET_TIMER(t0, zero)
    SHIFT_IN(a1, a1, s1)            /* DATA, at the deadline */
    WAIT_PIN(zero, s0, s0)
    addi a5, a5, -1
    beqz a5, 3f
    WAIT_PIN(t0, s0, zero)
    j    2b

3:  PIN_DIR(zero, s0, s0)           /* CLK low: wait, please */
    PIN_IN(a4)
    srli a4, a4, 16
    bnez a4, bad                    /* a wait gave up: the frame is not whole */
    srli a1, a1, 21                 /* bit 0 = start, 8-1 = data, 9 = parity, 10 = stop */
    slli a2, a1, 23                 /* data in the top 8 bits, for put_hex_n */
    andi a5, a1, 1
    bnez a5, bad
    srli a5, a1, 10
    beqz a5, bad
4:  xor  a4, a4, a1                 /* parity: data + parity bit is odd, and the stop bit */
    srli a1, a1, 1                  /* is 1, so the 11 bits together are even */
    bnez a1, 4b
    andi a4, a4, 1
    bnez a4, bad
    li   a3, 2
    jal  a4, put_hex_n
    j    pause
bad:
    li   a0, '?'
    call uart_tx
pause:
    TIME(t0)
    li   a5, PS2_INHIBIT
    add  t0, t0, a5
    WAIT_UNTIL(zero, t0)
    j    receive
