/*
 * JTAG controller demo: finds every device of a scan chain and prints its
 * 32-bit IDCODE (IEEE 1149.1), one line of 8 hexadecimal digits each.
 * SPDX-License-Identifier: Apache-2.0
 *
 * Pins: TCK = uo_out[1], TMS = uo_out[2], TDI = uo_out[3], TDO = ui_in[1]
 * (external pull-up on TDO: an empty chain must read as ones).
 *
 * Five clocks with TMS high bring a TAP to Test-Logic-Reset from any state.
 * That selects the IDCODE register in the devices that have one, and the
 * one-bit BYPASS register in the others. A DR scan then gives, device after
 * device: an IDCODE, whose first bit is always 1, or a single 0. TDI is held
 * high, so 32 ones mark the end of the chain (no valid IDCODE is all ones).
 *
 *   4BA00477\n    a device with an IDCODE
 *   -             a device without one
 *   !             no device, or more than JTAG_MAX (TDO stuck low)
 */
#include "pinv.h"

#ifndef JTAG_RESET
#define JTAG_RESET 5                /* TMS-high clocks that reset any TAP */
#endif
#ifndef JTAG_MAX
#define JTAG_MAX 8                  /* devices, at most */
#endif

#define TX  1
#define TMS 4
#define TDI 8
#define TMS_PIN 2                   /* uo_out[2] */
#define TDO_PIN 1                   /* ui_in[1] */

    .section .text.start
    .globl _start
_start:
    li   t0, TX | TMS | TDI         /* TCK low; TDI stays high for good */
    PIN_OUT(zero, t0, t0)
    li   s0, JTAG_MAX
    li   a1, 0
    li   a2, TMS_PIN
    /* reset, then 0 Run-Test/Idle, 1 Select-DR, 0 Capture-DR, 0 Shift-DR */
    li   a0, ((1 << JTAG_RESET) - 1) | (2 << JTAG_RESET)
    li   a5, JTAG_RESET + 4
    li   a3, TDO_PIN
    call clk_bits

next:                               /* TCK rests low while we print: the TAP waits */
    li   a2, TMS_PIN
    li   a3, TDO_PIN
    li   a0, 0                      /* TMS low: stay in Shift-DR */
    li   a5, 1
    call clk_bits
    bltz a1, id
    li   a0, '-'                    /* a 0: this device is in BYPASS */
    call uart_tx
    j    count
id: li   a0, 0
    li   a5, 31                     /* the rest of the IDCODE */
    call clk_bits
    not  a0, a1
    beqz a0, end
    mv   a2, a1
    jal  a4, put_hex
count:
    addi s0, s0, -1
    bnez s0, next
    j    fail

end:
    li   a0, JTAG_MAX
    bne  s0, a0, leave
fail:
    li   a0, '!'
    call uart_tx
leave:
    li   a2, TMS_PIN
    li   a0, 0x1F                   /* back to Test-Logic-Reset */
    li   a5, 5
    call clk_bits
1:  j    1b
