/*
 * I2C target demo: the chip is the device, not the controller. It answers at
 * address 0x27 like an I/O expander (PCF8574 style, no register number):
 * a byte written to it appears on its outputs, a read returns its inputs.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Pins (open drain, external pull-ups): SDA = uio[0], SCL = uio[1].
 *   write:  bits 6-0 -> uo_out[6:0]      read:  ui_in[6:0] -> bits 6-0
 * Both can be repeated in one transaction. Standard mode, 100 kHz.
 *
 * SCL is never driven: the chip does not stretch the clock, so it must keep up
 * with the controller. Whenever SCL falls and it has something to put on SDA,
 * SDA moves exactly I2C_HOLD cycles after the chip has seen the edge, and
 * pinv_check proves that the code is ready by then on every path. The I2C
 * specification allows 3.45 us (138 cycles at 40 MHz) from the edge itself;
 * the polling loop sees it at most 40 cycles late (33 in the test).
 *
 * START and STOP are recognised at any bit received. If the clock stops, the
 * chip releases SDA after at most two waits of I2C_LIMIT cycles and looks for
 * the next START: it cannot block the bus.
 */
#include "pinv.h"

#ifndef I2C_ADDR
#define I2C_ADDR 0x27
#endif
#ifndef I2C_HOLD
#define I2C_HOLD 80                 /* 2 us at 40 MHz */
#endif
#ifndef I2C_LIMIT
#define I2C_LIMIT 40000             /* longest half clock: 1 ms at 40 MHz */
#endif

#define SDA 0x100
#define SCL 0x200
#define PORT 0x7F                   /* uo_out[6:0]; uo_out[7] belongs to the witness */

/* a1 = SDA mask   a2 = SCL mask   a3 = both
 * t0 = when SCL fell (the anchor)
 * s0 = 0 while the address is received, then 1    s1 = 1 if the controller reads */

/* Put SDA in its next state: \low is SDA to pull it low, 0 to release it. */
.macro SET_SDA low
    addi t0, t0, I2C_HOLD
    WAIT_UNTIL(zero, t0)
    PIN_DIR(zero, \low, a1)
.endm
/* Wait for SCL to rise; t1 = the pins at that moment. If the clock has stopped
 * (this wait gave up, or one before it), release SDA and go idle. */
.macro SCL_RISES
    WAIT_PIN(zero, a2, a2)
    PIN_IN(t1)
    srli t2, t1, 16
    bnez t2, idle
.endm
#define SCL_FALLS WAIT_PIN(t0, a2, zero)

    .section .text.start
    .globl _start
_start:
    /* An earlier program may have left any idle state (SET_IDLE): make sure that the
     * open-drain outputs are 0, so that they can only pull low, then release them. */
    li   a1, SDA
    PIN_OUT(zero, zero, a1)
    PIN_DIR(zero, zero, a1)
    li   a2, SCL
    li   a3, SDA | SCL
    li   t0, I2C_LIMIT
    SET_LIMIT(t0)

idle:
    PIN_DIR(zero, zero, a1)         /* SDA released */
    PIN_IN(t1)                      /* (also forgets a timeout) */
1:  and  t1, t1, a3
2:  PIN_IN(t2)
    and  t2, t2, a3
    beq  t2, t1, 2b
    bne  t1, a3, 3f
    beq  t2, a2, start              /* SDA fell, SCL still high */
3:  mv   t1, t2
    j    1b

start:
    li   s0, 0

/* ---- receive a byte ---- */
receive:
    li   a0, 1                      /* reaches bit 8 after 8 bits */
bit_in:
    WAIT_PIN(zero, a2, zero)
    SCL_RISES
    and  t1, t1, a3
1:  PIN_IN(t2)                      /* until something moves */
    and  t2, t2, a3
    beq  t2, t1, 1b
    TIME(t0)
    beq  t2, a3, idle               /* SDA rose, SCL high: STOP */
    and  t2, t2, a2
    bnez t2, start                  /* SDA fell, SCL high: repeated START */
    slli a0, a0, 1
    and  t1, t1, a1
    beqz t1, 2f
    addi a0, a0, 1
2:  srli a5, a0, 8
    beqz a5, bit_in

    bnez s0, output
    andi s1, a0, 1                  /* direction */
    srli a0, a0, 1
    li   a5, 0x80 | I2C_ADDR
    bne  a0, a5, idle               /* somebody else's address: stay silent */
    li   s0, 1
    j    ack
output:
    li   a5, PORT
    PIN_OUT(zero, a0, a5)
ack:
    SET_SDA a1
    SCL_RISES
    SCL_FALLS
    bnez s1, send
    SET_SDA zero
    j    receive

/* ---- send a byte ---- */
send:
    PIN_IN(a0)                      /* the inputs, now */
    not  a0, a0                     /* 1 = pull SDA low */
    slli a0, a0, 1                  /* bit 7 at the position of SDA */
    li   a5, 8
1:  SET_SDA a0
    slli a0, a0, 1
    SCL_RISES
    SCL_FALLS
    addi a5, a5, -1
    bnez a5, 1b
    SET_SDA zero
    SCL_RISES                       /* t1 = the answer of the controller */
    SCL_FALLS
    and  t1, t1, a1
    beqz t1, send                   /* ACK: one more */
    j    idle
