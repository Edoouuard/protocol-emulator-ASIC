# SPDX-FileCopyrightText: © 2026 Edouard Guillermain
# SPDX-License-Identifier: Apache-2.0
#
# Protocols added after the circuit was finished: each one is only a program
# (firmware/), on the unchanged chip. Every device model below follows the
# protocol's own specification and knows nothing about the program. Each
# protocol also has an image with one mistake in it (*_wrong): the same check
# must refuse it, which shows that the check can fail.

import random

import cocotb
from cocotb.triggers import ClockCycles, RisingEdge

from deadline_monitor import DeadlineMonitor
from test import (CLK_NS, UART_BIT_CYCLES, EdgeRecorder, decode_uart, load_program, proven_image,
                  reset, send_uart_byte, set_ui_bit)

BYTE = UART_BIT_CYCLES * 10


def expect(condition, message):
    """A failed check of a model or a test (AssertionError, kept under -O)."""
    if not condition:
        raise AssertionError(message)


async def refused(check, *args, why, **kwargs):
    """Run a check that must fail, for the expected reason."""
    try:
        await check(*args, **kwargs)
    except AssertionError as e:
        expect(why in str(e), f"refused, but for another reason: {e}")
        return
    raise AssertionError("the wrong program passed: this check proves nothing")


# ---------------------------------------------------------------------------
# JTAG: a scan chain of IEEE 1149.1 TAPs
# ---------------------------------------------------------------------------

TAP_NEXT = {    # state: (next if TMS = 0, next if TMS = 1), IEEE 1149.1 figure 6-1
    "reset": ("idle", "reset"), "idle": ("idle", "sel-dr"),
    "sel-dr": ("cap-dr", "sel-ir"), "cap-dr": ("shift-dr", "exit1-dr"),
    "shift-dr": ("shift-dr", "exit1-dr"), "exit1-dr": ("pause-dr", "upd-dr"),
    "pause-dr": ("pause-dr", "exit2-dr"), "exit2-dr": ("shift-dr", "upd-dr"),
    "upd-dr": ("idle", "sel-dr"),
    "sel-ir": ("cap-ir", "reset"), "cap-ir": ("shift-ir", "exit1-ir"),
    "shift-ir": ("shift-ir", "exit1-ir"), "exit1-ir": ("pause-ir", "upd-ir"),
    "pause-ir": ("pause-ir", "exit2-ir"), "exit2-ir": ("shift-ir", "upd-ir"),
    "upd-ir": ("idle", "sel-dr"),
}


class Tap:
    """One device: a 4-bit instruction register, BYPASS, and IDCODE if it has one."""

    def __init__(self, idcode, state):
        self.idcode, self.state = idcode, state
        self.ir, self.shift_ir, self.dr, self.dr_len = 0xF, 0, 0, 1    # powers up in BYPASS
        self.tdo = 1                    # not driven: the pull-up gives 1

    def rising(self, tms, tdi):
        s = self.state
        if s == "cap-dr":
            use_id = self.ir == 0x1 and self.idcode is not None
            self.dr, self.dr_len = (self.idcode, 32) if use_id else (0, 1)
        elif s == "shift-dr":
            self.dr = (self.dr | tdi << self.dr_len) >> 1
        elif s == "cap-ir":
            self.shift_ir = 0b0001
        elif s == "shift-ir":
            self.shift_ir = (self.shift_ir | tdi << 4) >> 1
        self.state = TAP_NEXT[s][tms]
        if self.state == "reset":
            self.ir = 0x1 if self.idcode is not None else 0xF

    def falling(self):
        if self.state == "upd-ir":
            self.ir = self.shift_ir
        self.tdo = {"shift-dr": self.dr & 1, "shift-ir": self.shift_ir & 1}.get(self.state, 1)


class JtagChain:
    """TCK = uo[1], TMS = uo[2], TDI = uo[3], TDO = ui[1]. devices[0] is next to TDO."""

    def __init__(self, dut, devices, setup, hold):
        self.dut, self.devices = dut, devices
        self.setup, self.hold = setup, hold
        self.clocks, self.shortest = 0, 1 << 30
        cocotb.start_soon(self._run())

    async def _run(self):
        prev, cycle, moved, rose, edge = None, 0, -1000, -1000, None
        set_ui_bit(self.dut, 1, 1)
        while True:
            await RisingEdge(self.dut.clk)
            cycle += 1
            try:
                v = int(self.dut.uo_out.value)
            except ValueError:
                continue
            tck, data = v >> 1 & 1, v >> 2 & 3
            if prev is None:
                prev = (tck, data)
                continue
            ptck, pdata = prev
            prev = (tck, data)
            if data != pdata:
                expect(cycle - rose >= self.hold, "TMS or TDI changed too soon after TCK rose")
                moved = cycle
            if tck == ptck:
                continue
            if edge is not None:
                self.shortest = min(self.shortest, cycle - edge)
            edge = cycle
            if tck:
                rose = cycle
                expect(cycle - moved >= self.setup, "TMS or TDI changed too close to the rise of TCK")
                self.clocks += 1
                # every device shifts at the same edge: use the values before it
                tdi = [d.tdo for d in self.devices[1:]] + [data >> 1]
                for d, i in zip(self.devices, tdi):
                    d.rising(data & 1, i)
            else:
                for d in self.devices:
                    d.falling()
                set_ui_bit(self.dut, 1, self.devices[0].tdo if self.devices else 1)


JTAG_HALF = 24      # CLK_HALF of the test images


async def run_jtag(dut, image, idcodes, expected, states=None):
    await reset(dut)
    rec = EdgeRecorder(dut, 0)
    states = states or ["reset"] * len(idcodes)
    chain = JtagChain(dut, [Tap(i, s) for i, s in zip(idcodes, states)], setup=JTAG_HALF // 2, hold=JTAG_HALF)
    mon = DeadlineMonitor(dut)
    await load_program(dut, proven_image(image))
    await ClockCycles(dut.clk, 3000 + (len(expected) + 1) * (BYTE + 150) + (len(idcodes) + 1) * 33 * 2 * JTAG_HALF)
    text, widths = decode_uart(rec.edges, UART_BIT_CYCLES)
    dut._log.info(f"chain {[i and hex(i) for i in idcodes]} from {states}: {text!r}")
    expect(text == expected, f"printed {text!r}, expected {expected!r}")
    expect(set(widths) == {0}, "UART edges off the bit grid")
    expect(chain.shortest == JTAG_HALF, f"half TCK period {chain.shortest}")
    expect(all(d.state == "reset" for d in chain.devices), "the chain is not left in Test-Logic-Reset")
    expect(not mon.misses, f"missed deadlines: {mon.misses}")


@cocotb.test()
@cocotb.parametrize(state=["reset", "shift-dr", "pause-ir"])
async def test_jtag_idcode(dut, state):
    """JTAG: reset one TAP (whatever state it is in) and read its IDCODE."""
    await run_jtag(dut, "jtag_idcode", [0x4BA00477], b"4BA00477\n", [state])


@cocotb.test()
async def test_jtag_chain(dut):
    """JTAG: three devices in one chain, the middle one without an IDCODE."""
    await run_jtag(dut, "jtag_idcode", [0x06433041, None, 0x149511C3], b"06433041\n-149511C3\n",
                   ["shift-ir", "exit2-dr", "idle"])


@cocotb.test()
async def test_jtag_no_device(dut):
    """JTAG: an empty connector (TDO pulled up) is reported."""
    await run_jtag(dut, "jtag_idcode", [], b"!")


@cocotb.test()
async def test_jtag_wrong(dut):
    """JTAG, wrong build: two clocks of reset instead of five."""
    await refused(run_jtag, dut, "jtag_idcode_wrong", [0x4BA00477], b"4BA00477\n", ["shift-dr"], why="printed")
