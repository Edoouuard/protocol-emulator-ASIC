/*
 * CAN 2.0A transmitter: a UART to CAN adapter. The host sends a frame on the
 * UART; the program computes the CRC-15, stuffs the bits, waits for the bus to
 * be free, takes part in the arbitration, sends the frame and checks the
 * acknowledge.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Pins: CAN TXD = uio[2], CAN RXD = ui_in[1], to an external CAN transceiver
 * (dominant = 0). TXD is a uio pin because those are released while the chip
 * is in reset: with a pull-up on TXD, an unprogrammed chip leaves the bus alone.
 *
 * From the host:  IIIIIIII IIIRDDDD  then the data bytes
 *                 I = 11-bit identifier, R = RTR (no data), D = DLC (0-8)
 * To the host:    K  sent and acknowledged
 *                 L  arbitration lost, the frame will be sent again (then K, ! or E)
 *                 !  nobody acknowledged, after 3 attempts
 *                 E  bus error, after 3 attempts
 *                 S  bus stuck at dominant
 *
 * The host must leave the chip time to process each byte before the next one
 * (1200 cycles, 30 us, after its last data bit), and wait for K, !, E or
 * S before it sends another frame.
 *
 * The whole frame is prepared first; then one bit takes CAN_BIT cycles, in
 * four equal slots, and the bus is sampled at 75 % of the bit:
 *
 *   | output a bit |              |              | sample, compare |
 *
 * 40 MHz: CAN_BIT = 80 is 500 kbit/s, 160 is 250, 320 is 125.
 *
 * What a real controller has and this program does not: error counters. Every
 * detected error is answered with an active error flag (6 dominant bits), as
 * by a node that is "error active". That is right for the 3 attempts of one
 * frame, but a host that keeps sending into a failing bus should stop by
 * itself. The program does not acknowledge the frames of other nodes, does
 * not resynchronise inside a frame, and ignores overload frames.
 */
#include "pinv.h"

#ifndef CAN_BIT
#define CAN_BIT 80
#endif
#ifndef CAN_TRIES
#define CAN_TRIES 3                 /* attempts when there is an error or no ACK */
#endif
#ifndef BIT_CYCLES
#define BIT_CYCLES 347              /* 40 MHz / 115200 baud */
#endif
#ifndef CAN_POLY
#define CAN_POLY 0x4599             /* x15 + x14 + x10 + x8 + x7 + x4 + x3 + 1 */
#endif

#define TX   1                      /* uo_out[0] */
#define TXD  0x400                  /* uio[2] */
#define TXD_PIN 10
#define RXD  2                      /* ui_in[1] */
#define RXD_PIN 1
#define BUF  (512 - 16)             /* the frame as sent, MSB first: 128 bits. The longest
                                       takes 123: 98, 24 stuff bits, CRC delimiter */

/* The wait for 11 recessive bits, in two parts. The instructions around the
 * two waits take 36 cycles before the first and 30 between them. */
#define IDLE1 (41 * CAN_BIT / 4 - 36)
#define IDLE2 (3 * CAN_BIT / 4 - 30)

    .section .text.start
    .globl _start
_start:
    li   t0, TX | TXD
    li   gp, TXD                    /* gp = TXD mask, for good */
    SET_IDLE(t0, gp)                /* recessive, even during a reload */
    PIN_OUT(zero, t0, t0)
    PIN_DIR(zero, gp, gp)
    li   s0, BUF                    /* s0 = BUF, for good */
    li   a4, 0                      /* (a simulator dislikes unset registers) */

/* ---- 1. receive a frame from the host, and encode it on the way ----
 * a2 = CRC (15 bits, at the top)   s1 = last 32 bits of the frame
 * tp = bits in the frame so far    sp = the same, at the end of the arbitration */
frame:
    SET_LIMIT(zero)                 /* the host may take its time */
    li   a2, 0
    li   s1, 2                      /* bus idle (1), start of frame (0) */
    li   tp, 1
    call uart_rx                    /* ID 10-3 */
    li   a5, 8
    call push
    call uart_rx                    /* ID 2-0, RTR, DLC */
    slli t2, a0, 3                  /* t2 < 0: RTR */
    li   a5, 4
    call push
    mv   sp, tp
    srli a1, a0, 28                 /* a1 = DLC = data bytes */
    srli a0, a0, 2                  /* IDE = 0, r0 = 0, DLC */
    li   a5, 6
    call push
    bltz t2, 4f                     /* no data, whatever the DLC */
    j    2f
1:  call uart_rx
    li   a5, 8
    call push
    addi a1, a1, -1
2:  bnez a1, 1b
4:  mv   a0, a2
    li   a5, 15
    call push                       /* CRC */
    mv   t2, tp                     /* t2 = length up to here */
3:  li   a0, -1                     /* CRC delimiter (1), then anything: fill BUF */
    li   a5, 1
    call push
    li   a5, 128
    bltu tp, a5, 3b
    li   tp, CAN_TRIES

/* ---- 2. wait until the bus is free: 11 recessive bits ---- */
again:
    li   a5, RXD
    li   a4, 2 * IDLE1
    SET_LIMIT(a4)
    WAIT_PIN(zero, a5, a5)
    li   a0, 'S'
    PIN_IN(a3)
    srli a3, a3, 16
    bnez a3, report
    srli a4, a4, 1                  /* 10.25 bits... */
    SET_LIMIT(a4)
    WAIT_PIN(zero, a5, zero)
    li   a1, IDLE2
    SET_LIMIT(a1)
    PIN_IN(a3)
    srli a3, a3, 16
    beqz a3, again                  /* somebody is talking */
    .balign 4                       /* the start of frame lasts exactly one bit */
    WAIT_PIN(t0, a5, zero)          /* ...and 0.75: if another node starts now,
                                       its start of frame is ours too */
    PIN_OUT(zero, zero, gp)         /* start of frame, 6 cycles after t0 */
    PIN_IN(zero)                    /* clear the timeout flag */
    addi t0, t0, 3 * CAN_BIT / 4 + 6
    li   t1, CAN_BIT / 4
    SET_TIMER(t0, t1)
    mv   a3, s0
    lw   a0, 0(a3)
    slli a0, a0, 1                  /* the start of frame is sent already */
    li   a5, 1
    li   a1, TXD_PIN
    li   t0, RXD_PIN
    WAIT_TICK(zero)

/* ---- 3. one bit per turn, up to the CRC delimiter ----
 * a0 = bits to send   s1 = the same, one bit later   a4 = the bit being sent
 * a5 = bits sent      t2 = length                    a3 = current word */
    .balign 4
bit:
    SHIFT_OUTM(s1, a0, a1)
    addi a5, a5, 1
    andi t1, a5, 31
    WAIT_TICK(zero)
    bnez t1, 1f
    addi a3, a3, 4
    lw   s1, 0(a3)
1:  WAIT_TICK(zero)
    bltu t2, a5, last               /* this one is the CRC delimiter */
    mv   a4, a0
    mv   a0, s1
    SHIFT_IN(t1, zero, t0)          /* what the bus says, in bit 31 */
    xor  t1, t1, a4
    bgez t1, bit

/* ---- 4. the bus differs from what we sent ---- */
    bgez a4, error                  /* we sent dominant */
    bltu sp, a5, error              /* not in the arbitration field any more */
    li   a0, 'L'                    /* a frame with a higher priority goes first */
    call uart_tx
    j    again

/* ---- 5. acknowledge and end of frame ---- */
last:
    call sample_now
    beqz s1, error                  /* CRC delimiter */
    call sample
    bnez s1, flag                   /* ACK slot: nobody answered */
    call sample
    beqz s1, error                  /* ACK delimiter */
    li   a5, RXD
    li   a4, 7 * CAN_BIT
    SET_LIMIT(a4)
    WAIT_PIN(zero, a5, zero)        /* end of frame: 7 recessive bits, or a receiver */
    PIN_IN(a4)                      /* has refused the frame */
    srli a4, a4, 16
    li   a0, 'K'
    bnez a4, report

error:
    li   a0, 'E'
flag:
    TIME(t0)                        /* active error flag, from the next bit */
    addi t0, t0, CAN_BIT / 4
    WAIT_UNTIL(zero, t0)
    PIN_OUT(zero, zero, gp)
    addi t0, t0, 6 * CAN_BIT
    WAIT_UNTIL(zero, t0)
    PIN_OUT(zero, gp, gp)
    addi tp, tp, -1
    bnez tp, again
report:
    call uart_tx
    j    frame

/* Read the bus at the sample point of the next bit: s1 = 1 if recessive. */
sample:
    WAIT_TICK(zero)
    li   a0, '!'                    /* what to report if the ACK is missing */
    WAIT_TICK(zero)
    WAIT_TICK(zero)
sample_now:
    SHIFT_INM(s1, zero, t0)
    ret

/* Append the top a5 bits of a0 to the frame, with CRC and bit stuffing.
 * Each full word enters BUF at the end and pushes the others: every store has
 * a fixed address, so the checkers can bound them. Clobbers a3, a4, a5, t0, t1;
 * a0 is left shifted by the number of bits. */
push:
    li   t1, CAN_POLY << 17
1:  xor  t0, a0, a2
    slli a2, a2, 1
    bgez t0, 2f
    xor  a2, a2, t1
2:  srli a3, a0, 31                 /* a3 = the bit */
    slli a0, a0, 1
3:  slli s1, s1, 1
    or   s1, s1, a3
    addi tp, tp, 1
    andi a4, tp, 31
    bnez a4, 4f
    .irp i, 0, 4, 8
    lw   a4, \i + 4(s0)
    sw   a4, \i(s0)
    .endr
    sw   s1, 12(s0)
4:  andi a4, s1, 31                 /* five equal bits? add the opposite one */
    xori a3, a3, 1
    addi a4, a4, 1
    andi a4, a4, 30
    beqz a4, 3b
    addi a5, a5, -1
    bnez a5, 1b
    ret

/* The UART of this program: both directions share one loop, to save memory.
 * uart_tx sends a0. uart_rx receives a byte into the top 8 bits of a0 and
 * returns as the stop bit starts. Clobbers a4, a5, t0, t1. */
uart_tx:
    ori  a0, a0, 0x100              /* stop bit, 8 data bits, start bit */
    slli a0, a0, 1
    li   a5, 10
    TIME(t0)
    j    1f
uart_rx:
    li   a0, -1                     /* TX stays high */
    li   a5, 1
    WAIT_PIN(zero, a5, a5)
    WAIT_PIN(t0, a5, zero)          /* start bit */
    li   a5, 9
1:  li   t1, BIT_CYCLES / 2
    add  t0, t0, t1
    SET_TIMER(t0, t1)
2:  SHIFT_IN(a4, a4, zero)          /* RX = ui_in[0], in the middle of a bit */
    SHIFT_OUT(a0, a0, zero)         /* TX = uo_out[0], between two bits */
    addi a5, a5, -1
    bnez a5, 2b
    mv   a0, a4
    ret
