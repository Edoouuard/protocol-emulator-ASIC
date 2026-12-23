/*
 * I2C master demo: reads one register of an I2C device and prints it on
 * the UART. Prints '!' if the device does not acknowledge its address.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Pins (open drain, external pull-ups): SDA = uio[0], SCL = uio[1].
 * The output value of both pins stays 0; PIN_DIR drives the line low
 * (output enabled) or releases it (input). After releasing SCL the master
 * waits until the line is really high (clock stretching) and re-anchors
 * its deadlines on that moment.
 *
 * Every wait for SCL to rise is bounded (SET_LIMIT): a device that holds SCL
 * low forever cannot hang the chip. The transaction then completes in bounded
 * time and the program prints '#' instead of the value.
 *
 * I2C_LOW and I2C_HIGH are the SCL low and high times, in clock cycles. One
 * clock lasts I2C_LOW + I2C_HIGH + 14 cycles: the high time starts when the
 * chip sees SCL high, through its input synchroniser. The rise time of the
 * bus comes on top, so a slow bus only makes the clock slower.
 *
 *   default               200 / 187    99.8 kHz at 40 MHz (standard mode)
 *   make I2C_FAST=1        56 / 31     396 kHz at 40 MHz (fast mode)
 */
#include "pinv.h"

#ifndef I2C_LOW
#define I2C_LOW 200
#endif
#ifndef I2C_HIGH
#define I2C_HIGH 187
#endif
#ifndef I2C_ADDR
#define I2C_ADDR 0x68
#endif
#ifndef I2C_REG
#define I2C_REG 0x75
#endif
#ifndef I2C_LIMIT
#define I2C_LIMIT 4000              /* max clock stretching, cycles (100 us at 40 MHz) */
#endif

#define SDA 0x100
#define SCL 0x200

/* Registers kept by every I2C routine:
 *   a1 = SDA mask   a2 = SCL mask   a3 = I2C_HIGH   a4 = I2C_LOW
 *   t0 = time of the last bus event (the timing anchor) */

/* Wait until `time` cycles (a register) after the last event. */
.macro AFTER time
    add  t0, t0, \time
    WAIT_UNTIL(zero, t0)
.endm
#define SDA_LOW  PIN_DIR(zero, a1, a1)
#define SDA_REL  PIN_DIR(zero, zero, a1)
#define SCL_LOW  PIN_DIR(zero, a2, a2)
/* Release SCL and wait until it is high: that moment is the new anchor. */
.macro SCL_REL
    PIN_DIR(zero, zero, a2)
    WAIT_PIN(t0, a2, a2)
.endm

    .section .text.start
    .globl _start
_start:
    /* An earlier program may have left any idle state (SET_IDLE): make sure that both
     * outputs are 0, so that the lines can only be pulled low, then release them. */
    li   a3, SDA | SCL
    PIN_OUT(zero, zero, a3)
    PIN_DIR(zero, zero, a3)
    call uart_init
    li   a1, SDA
    li   a2, SCL
    li   a3, I2C_HIGH
    li   a4, I2C_LOW
    li   a0, I2C_LIMIT
    SET_LIMIT(a0)
    PIN_IN(zero)                  /* clear the timeout flag */
    li   s1, 0                    /* every value of PIN_IN is added to s1: reading the
                                     flag clears it, so it must be kept somewhere */

    call i2c_start
    li   a0, ((I2C_ADDR << 1) | 0) << 1 | 1   /* address + write, ACK slot released */
    call i2c_xfer
    bnez a5, nack
    li   a0, (I2C_REG << 1) | 1               /* register pointer */
    call i2c_xfer
    bnez a5, nack
    call i2c_rstart
    li   a0, ((I2C_ADDR << 1) | 1) << 1 | 1   /* address + read */
    call i2c_xfer
    bnez a5, nack
    li   a0, (0xFF << 1) | 1                  /* read: release SDA; last byte: NACK */
    call i2c_xfer
    mv   s0, a0
    call i2c_stop
    PIN_IN(a0)                    /* did any wait on SCL give up? */
    or   a0, a0, s1
    li   a1, PIN_TIMED_OUT
    and  a0, a0, a1
    bnez a0, stuck
    mv   a0, s0
    call uart_tx
    j    done
stuck:
    li   a0, '#'
    call uart_tx
    j    done
nack:
    call i2c_stop
    PIN_IN(a0)                    /* a stuck bus can look like a NACK */
    or   a0, a0, s1
    li   a1, PIN_TIMED_OUT
    and  a0, a0, a1
    bnez a0, stuck
    li   a0, '!'
    call uart_tx
done:
    j    done

/* START: SDA falls while SCL is high. Bus assumed idle (both released). */
i2c_start:
    PINV_BUDGET(I2C_HIGH)
    TIME(t0)
    AFTER a4                      /* bus free time */
    SDA_LOW
    AFTER a3                      /* hold time of START */
    SCL_LOW
    ret

/* Repeated START, from SCL low after an ACK. SDA is already released. */
i2c_rstart:
    PINV_BUDGET(I2C_HIGH)
    TIME(t0)
    AFTER a4
    SCL_REL
    AFTER a4                      /* set-up time (as long as a low, in standard mode) */
    SDA_LOW
    AFTER a3
    SCL_LOW
    ret

/* STOP: SDA rises while SCL is high. Called with SCL low. */
i2c_stop:
    PINV_BUDGET(I2C_HIGH)
    SDA_LOW
    TIME(t0)
    AFTER a4
    SCL_REL
    AFTER a3
    SDA_REL
    ret

/*
 * One byte on the bus, in both directions at once: 9 clocks, MSB first.
 *
 * a0 = 9 bits to present on SDA (1 = release, 0 = drive low):
 *        write a byte:   (byte << 1) | 1     the device answers in the last bit
 *        read a byte:    (0xFF << 1) | nack  the device sends the first 8
 * Returns a0 = the 8 bits seen on SDA, a5 = the 9th (0 = ACK, 1 = NACK).
 * Called with SCL low; leaves SCL low and SDA released.
 * Clobbers t0, t1, t2; adds what it reads to s1.
 *
 * The bits are kept inverted (1 = drive low) and shifted so that the current
 * one is always at the SDA position: PIN_DIR takes it as it is.
 *
 * Aligned, so the clock period does not depend on where the linker puts it
 * (a 32-bit instruction costs one more cycle when it is misaligned).
 */
    .balign 4
i2c_xfer:
    PINV_BUDGET(I2C_HIGH)
    not  a0, a0
    li   t2, 0
    li   a5, 9
    TIME(t0)
    PIN_DIR(zero, a0, a1)         /* first bit */
1:  AFTER a4                      /* end of the low time */
    SCL_REL
    PIN_IN(t1)                    /* sample SDA */
    or   s1, s1, t1               /* keep the timeout flag */
    AFTER a3                      /* end of the high time */
    SCL_LOW
    slli a0, a0, 1
    PIN_DIR(zero, a0, a1)         /* next bit, about 0.3 us after SCL falls;
                                     after the last one, zeros: SDA released */
    and  t1, t1, a1
    slli t2, t2, 1
    or   t2, t2, t1
    addi a5, a5, -1
    bnez a5, 1b
    srli t2, t2, 8                /* SDA position -> bit 0 */
    andi a5, t2, 1
    srli a0, t2, 1
    ret
