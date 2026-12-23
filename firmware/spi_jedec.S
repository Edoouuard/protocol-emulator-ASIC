/*
 * SPI master demo: reads the JEDEC ID of an SPI flash (command 0x9F) and
 * prints the 3 ID bytes on the UART.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Pins: SCK = uo_out[1], MOSI = uo_out[2], CS_n = uo_out[3], MISO = ui_in[1].
 * SPI_MODE (0-3) selects clock polarity and phase at build time.
 * SPI_HALF = half an SCK period, in clock cycles (even). The timing checker
 * proves every edge on time for SPI_HALF >= 12 (1.67 MHz at 40 MHz).
 */
#include "pinv.h"

#ifndef SPI_MODE
#define SPI_MODE 0
#endif
#ifndef SPI_HALF
#define SPI_HALF 20
#endif

#define CPOL ((SPI_MODE >> 1) & 1)
#define CPHA (SPI_MODE & 1)

#define SCK_BIT  2
#define MOSI_BIT 4
#define CS_BIT   8
#define SCK_IDLE   (CPOL * SCK_BIT)
/* SCK levels for one byte, MSB first: active, idle, active, idle... */
#define SCK_WAVE   (0xAAAA0000 - CPOL * 0x55550000)
#define SCK_PIN  1      /* uo_out[1] */
#define MOSI_PIN 2      /* uo_out[2] */
#define MISO_PIN 1      /* ui_in[1]: same number as SCK, so one register does both */

    .section .text.start
    .globl _start
_start:
    call uart_init
    /* CS_n high, SCK at its idle level, MOSI low */
    li   a0, CS_BIT | SCK_IDLE
    li   a1, CS_BIT | SCK_BIT | MOSI_BIT
    PIN_OUT(zero, a0, a1)

    li   a1, CS_BIT
    PIN_OUT(zero, zero, a1)       /* select the flash */
    li   a0, 0x9F
    call spi_xfer                 /* command: read JEDEC ID */
    li   s1, 3
1:  li   a0, 0
    call spi_xfer                 /* clock in one ID byte */
    call uart_tx                  /* and print it */
    addi s1, s1, -1
    bnez s1, 1b
    li   a1, CS_BIT
    PIN_OUT(zero, a1, a1)         /* deselect */
2:  j    2b

/*
 * Full-duplex transfer of one byte, MSB first.
 * a0 = byte to send, returns the byte received in a0.
 * Clobbers a3, a4, a5, t0, t1, t2.
 *
 * Four fused instructions per bit, a quarter of an SCK period apart. SCK is
 * just another bit stream: a register holds its levels and SHIFT_OUTM sends
 * them, so the clock mode is data. The loop is unrolled: nothing runs between
 * two edges, and the slowest path is one instruction.
 */
    .balign 4                     /* 32-bit instructions: 6 cycles when aligned */
spi_xfer:
    PINV_BUDGET(SPI_HALF / 2)
    .option push
    .option norvc
    slli a0, a0, 24               /* first bit to send in bit 31 */
    li   a3, SCK_WAVE
    li   a4, MOSI_PIN
    li   a5, SCK_PIN
    li   t1, SPI_HALF / 2
    li   t2, 0                    /* bits received */
    TIME(t0)
    addi t0, t0, 32               /* first slot once the set-up below is done */
    SET_TIMER(t0, t1)
    .rept 8
#if CPHA == 0
    SHIFT_OUTM(a0, a0, a4)        /* MOSI, while SCK is idle */
    SHIFT_OUTM(a3, a3, a5)        /* leading edge: the device samples */
    SHIFT_INM(t2, t2, a5)         /* MISO */
    SHIFT_OUTM(a3, a3, a5)        /* trailing edge: the device moves on */
#else
    SHIFT_OUTM(a3, a3, a5)        /* leading edge: the device moves on */
    SHIFT_OUTM(a0, a0, a4)        /* MOSI */
    SHIFT_OUTM(a3, a3, a5)        /* trailing edge: the device samples */
    SHIFT_INM(t2, t2, a5)         /* MISO */
#endif
    .endr
    WAIT_TICK(zero)
    mv   a0, t2
    .option pop
    ret
