/*
 * SWD controller demo: connects to an ARM debug port and prints its
 * identification register DPIDR (Arm Debug Interface, ADIv5).
 * SPDX-License-Identifier: Apache-2.0
 *
 * Pins: SWCLK = uo_out[1], SWDIO = uio[0], driven by both sides in turn
 * (external pull-up, as Arm recommends).
 *
 *   1. line reset: more than 50 clocks with SWDIO high
 *   2. the 16 bits 0xE79E: a port that starts in JTAG switches to SWD
 *   3. line reset again, then a few clocks low
 *   4. request 0xA5: start, debug port, read, address 0, parity, stop, park
 *   5. turnaround; the port answers ACK (3 bits), 32 bits and their parity;
 *      turnaround back
 *
 * Prints  2BA01477\n   the DPIDR
 *         !7           no answer (or the ACK received: 2 = WAIT, 4 = FAULT)
 *         P            parity error
 *
 * Ports that sleep in the "dormant" state of ADIv5.2 need a longer wake-up
 * sequence, which is not sent.
 */
#include "pinv.h"

#ifndef SWD_SWITCH
#define SWD_SWITCH 0xE79E
#endif

#define TX    1
#define SWDIO 0x100                 /* uio[0] */
#define SWDIO_PIN 8

/* 56 clocks with SWDIO high. */
.macro LINE_RESET
    .rept 2
    li   a0, -1
    li   a5, 28
    call clk_bits
    .endr
.endm

    .section .text.start
    .globl _start
_start:
    li   t0, TX | SWDIO
    PIN_OUT(zero, t0, t0)           /* SWCLK low, SWDIO high */
    PIN_DIR(zero, t0, t0)
    li   a1, 0
    li   a2, SWDIO_PIN
    li   a3, SWDIO_PIN
    LINE_RESET
    li   a0, SWD_SWITCH
    li   a5, 16
    call clk_bits
    LINE_RESET
    li   a0, 0xA5 << 4              /* 4 clocks low, then the request */
    li   a5, 12
    call clk_bits

    li   s0, SWDIO
    PIN_DIR(zero, zero, s0)         /* release the line: from the next rising edge, */
    li   a5, 3                      /* the port drives it. clk_bits reads just after */
    call clk_bits                   /* a rising edge, so the turnaround clock already */
    srli s1, a1, 29                 /* brings the first bit of the ACK */
    li   a5, 32
    call clk_bits
    mv   a4, a1                     /* a4 = DPIDR */
    li   a5, 1
    call clk_bits
    srli tp, a1, 31                 /* tp = parity bit */
    li   a5, 2                      /* rest of the last bit, and turnaround */
    call clk_bits
    PIN_OUT(zero, zero, s0)
    PIN_DIR(zero, s0, s0)
    li   a0, 0
    li   a5, 8                      /* idle: the port completes the access */
    call clk_bits

    li   a0, 1
    bne  s1, a0, no_ack
    mv   a2, a4
1:  xor  tp, tp, a4                 /* bit 0 of tp = parity of the 33 bits */
    srli a4, a4, 1
    bnez a4, 1b
    andi a5, tp, 1
    bnez a5, bad_parity
    jal  a4, put_hex
2:  j    2b

no_ack:
    li   a0, '!'
    call uart_tx
    addi a0, s1, '0'
3:  call uart_tx
    j    2b
bad_parity:
    li   a0, 'P'
    j    3b
