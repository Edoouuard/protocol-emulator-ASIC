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


# ---------------------------------------------------------------------------
# SWD: an ARM debug port (ADIv5) that starts in JTAG
# ---------------------------------------------------------------------------

class SwdPort:
    """SWCLK = uo[1], SWDIO = uio[0]. The port samples SWDIO on the rising edges
    and also changes it there. It answers nothing before a switch to SWD and a
    line reset, and the first access must be a read of DPIDR."""

    def __init__(self, dut, dpidr, present=True, flip=0, ack=0b001):
        self.dut, self.dpidr, self.present, self.flip, self.ack = dut, dpidr, present, flip, ack
        self.log = []
        self.clocks, self.shortest = 0, 1 << 30
        dut.sda_dev_low.value = 0
        cocotb.start_soon(self._run())

    async def _run(self):
        dut = self.dut
        prev, cycle, moved, rose, edge = None, 0, -1000, -1000, None
        self.ones, self.history, self.swd, self.state = 0, [], False, "off"
        self.driving, self.answer = False, []
        while True:
            await RisingEdge(dut.clk)
            cycle += 1
            try:
                clk = int(dut.uo_out.value) >> 1 & 1
                host, line = int(dut.uio_oe.value) & 1, int(dut.sda_bus.value)
                value = host and line           # what the host does with the line
            except ValueError:
                continue
            expect(not (host and self.driving), "both sides drive SWDIO")
            if prev is None:
                prev = (clk, host, value)
                continue
            pclk, phost, pvalue = prev
            prev = (clk, host, value)
            if (host, value) != (phost, pvalue):
                expect(cycle - rose >= SWD_HALF, "SWDIO changed too soon after SWCLK rose")
                moved = cycle
            if clk == pclk:
                continue
            if edge is not None:
                self.shortest = min(self.shortest, cycle - edge)
            edge = cycle
            if clk:
                rose = cycle
                if not self.driving:
                    expect(cycle - moved >= SWD_HALF // 2, "SWDIO changed too close to the rise of SWCLK")
                self.clocks += 1
                self.rising(line, host)

    def rising(self, bit, host):
        self.ones = self.ones + 1 if bit else 0
        self.history = (self.history + [bit])[-16:]
        if not self.present:
            return
        if not self.swd:
            # 16 bits, LSB first, after a line reset of the JTAG side
            word = sum(b << i for i, b in enumerate(self.history))
            if self.ones == 50:
                self.state = "reset"
            elif self.state == "reset" and len(self.history) == 16 and word == 0xE79E:
                self.swd, self.state, self.ones = True, "off", 0
                self.log.append("SWD")
            return
        if self.ones == 50 and not self.driving:
            self.state = "reset"
            self.log.append("line reset")
        elif self.state == "reset":
            if not bit:
                self.state, self.lows = "idle", 1
        elif self.state == "idle":
            if not bit:
                self.lows += 1
            elif self.lows >= 2:
                self.state, self.request = "request", [1]
            else:
                self.state = "off"
        elif self.state == "request":
            self.request.append(bit)
            if len(self.request) == 8:
                start, ap, read, a2, a3, parity, stop, park = self.request
                self.log.append(("AP" if ap else "DP", "read" if read else "write", a2 << 2 | a3 << 3))
                good = parity == ap ^ read ^ a2 ^ a3 and not stop and park
                self.state = "turnaround" if good and self.request[:5] == [1, 0, 1, 0, 0] else "off"
        elif self.state == "turnaround":
            expect(not host, "the host still drives SWDIO after the turnaround")
            data = [self.dpidr >> i & 1 for i in range(32)]
            parity = sum(data) & 1
            self.answer = [self.ack >> i & 1 for i in range(3)]
            if self.ack == 0b001:
                self.answer += data + [parity]
                if self.flip:
                    self.answer[self.flip] ^= 1
            self.driving, self.state = True, "answer"
            self.drive(self.answer.pop(0))
        elif self.state == "turnaround back":
            expect(not host, "the host drives SWDIO during the turnaround")
            self.state, self.lows = "idle", 0
        elif self.state == "answer":
            if self.answer:
                self.drive(self.answer.pop(0))
            else:
                self.driving, self.state = False, "turnaround back"
                self.drive(1)               # released: the pull-up
                self.log.append("done")

    def drive(self, level):
        self.dut.sda_dev_low.value = 1 - level


SWD_HALF = 24       # CLK_HALF of the test images


async def run_swd(dut, image, expected, **port):
    await reset(dut)
    rec = EdgeRecorder(dut, 0)
    dev = SwdPort(dut, **port)
    mon = DeadlineMonitor(dut)
    await load_program(dut, proven_image(image))
    await ClockCycles(dut.clk, 200 * 2 * SWD_HALF + 10 * BYTE + 4000)
    text, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
    dut._log.info(f"SWD port {dev.log}, {dev.clocks} clocks, UART {text!r}")
    expect(text == expected, f"printed {text!r}, expected {expected!r}")
    if dev.present and dev.ack == 1:
        expect(dev.log == ["SWD", "line reset", ("DP", "read", 0), "done"], f"unexpected sequence {dev.log}")
        expect(dev.lows >= 8, "the port needs 8 idle clocks to complete the access")
    expect(dev.shortest == SWD_HALF, f"half SWCLK period {dev.shortest}")
    expect(not mon.misses, f"missed deadlines: {mon.misses}")


@cocotb.test()
@cocotb.parametrize(dpidr=[0x2BA01477, 0x0BC11477, 0x80000001])
async def test_swd_dpidr(dut, dpidr):
    """SWD: switch from JTAG, line reset, read DPIDR (both parities)."""
    await run_swd(dut, "swd_dpidr", b"%08X\n" % dpidr, dpidr=dpidr)


@cocotb.test()
@cocotb.parametrize((
    ("expected", "port"),
    [(b"!7", dict(present=False)),              # nothing connected: the pull-up
     (b"!4", dict(ack=0b100)),                  # FAULT
     (b"P", dict(flip=3)),                      # first data bit wrong
     (b"P", dict(flip=35))]))                    # parity bit wrong
async def test_swd_errors(dut, expected, port):
    """SWD: no port, a FAULT and parity errors are reported, never an identifier."""
    await run_swd(dut, "swd_dpidr", expected, dpidr=0x2BA01477, **port)


@cocotb.test()
async def test_swd_wrong(dut):
    """SWD, wrong build: it sends the switch from SWD to JTAG (0xE73C) instead."""
    await refused(run_swd, dut, "swd_dpidr_wrong", b"2BA01477\n", dpidr=0x2BA01477, why="printed b'!7'")


# ---------------------------------------------------------------------------
# CAN 2.0A: a bus with one or more nodes that follow the Bosch specification
# ---------------------------------------------------------------------------

CAN_BIT = 80            # 500 kbit/s at 40 MHz
CAN_LOOP = 8            # delay of the transceivers, TXD to RXD: 200 ns


def can_crc(bits):
    """CRC-15: remainder of the bits, times x^15, by the generator polynomial."""
    n = int("0" + "".join(map(str, bits)), 2) << 15
    while n.bit_length() > 15:
        n ^= 0xC599 << (n.bit_length() - 16)
    return n


def can_bits(ident, data, rtr=False, dlc=None):
    """Start of frame to CRC, before stuffing."""
    dlc = len(data) if dlc is None else dlc
    text = f"0{ident:011b}{int(rtr)}00{dlc:04b}" + "".join(f"{b:08b}" for b in data)
    bits = [int(c) for c in text]
    return bits + [int(c) for c in f"{can_crc(bits):015b}"]


def can_stuff(bits):
    out, run = [], 0
    for b in bits:
        run = run + 1 if out and out[-1] == b else 1
        out.append(b)
        if run == 5:
            out.append(1 - b)
            run = 1
    return out


class CanNode:
    """A controller: bit timing with hard and soft synchronisation, receiver,
    transmitter with arbitration, acknowledge, error flags."""

    def __init__(self, ack=True):
        self.ack = ack
        self.tx = 1                         # what this node drives (0 = dominant)
        self.frames, self.errors, self.lost = [], [], 0
        self.queue, self.sent = [], 0       # frames to send: (ident, data)
        self.phase, self.prev, self.next_tx = 0, 1, 1
        self.state, self.recessive, self.flag = "wait", 0, 0
        self.out = None

    def error(self, kind):
        self.errors.append(kind)
        self.state, self.flag, self.out, self.next_tx = "flag", 6, None, 0

    def step(self, bus):
        """One cycle of the clock; bus is the level of the bus."""
        sample_at = CAN_BIT * 3 // 4
        if self.prev == 1 and bus == 0:
            if self.state == "idle":
                if self.out is None:
                    self.phase = 0                              # hard synchronisation
            elif self.tx == 1:
                late = self.phase if self.phase < sample_at else self.phase - CAN_BIT
                jump = CAN_BIT // 8
                self.phase -= max(-jump, min(jump, late))
        self.prev = bus
        if self.phase >= CAN_BIT:
            self.phase = 0
        if self.phase == 0:
            if self.state == "idle" and self.queue:     # also when another node starts first
                self.out, self.index, self.next_tx = can_stuff(can_bits(*self.queue[0])), 0, 0
            self.tx = self.next_tx
        if self.phase == sample_at:
            self.sample(bus)
        self.phase += 1

    def sample(self, b):
        self.next_tx = 1
        self.recessive = self.recessive + 1 if b else 0
        if self.state == "flag":
            self.flag -= 1
            if self.flag:
                self.next_tx = 0
            else:
                self.state, self.recessive = "wait", 0
            return
        if self.state == "wait":            # 8 bits of delimiter (or ACK delimiter + end of
            if self.recessive == 11:        # frame) and 3 of intermission
                self.state = "idle"
            return
        if self.state == "idle":
            if b == 0:
                self.state, self.bits, self.run, self.last, self.tail = "frame", [], 0, None, -1
            else:
                return
        if self.state == "frame":
            self.transmit(b)
            if self.state == "frame":
                self.receive(b)

    def transmit(self, b):
        if self.out is None:
            return
        n, self.index = self.index, self.index + 1
        if n < len(self.out) and b != self.out[n]:
            if b == 0 and len(self.bits) < 13:
                self.lost += 1              # arbitration lost: go on as a receiver
                self.out = None
            else:
                self.error("bit")
            return
        self.next_tx = self.out[n + 1] if n + 1 < len(self.out) else 1

    def receive(self, b):
        if self.tail < 0:                   # bit stuffing applies
            stuffed = self.run == 5
            if stuffed and b == self.last:
                return self.error("stuff")
            self.run = self.run + 1 if b == self.last else 1
            self.last = b
            if not stuffed:
                self.bits.append(b)
            n = len(self.bits)
            if n >= 19:
                value = lambda i, j: int("".join(map(str, self.bits[i:j])), 2)
                rtr, dlc = self.bits[12], min(value(15, 19), 8)
                end = 19 + (0 if rtr else 8 * dlc)
                if n == end + 15 and self.run < 5:
                    self.tail = 0
                    self.good = value(end, n) == can_crc(self.bits[:end])
                    data = bytes(value(i, i + 8) for i in range(19, end, 8))
                    self.frame = (value(1, 12), bool(rtr), value(15, 19), data)
            return
        self.tail += 1
        if self.tail == 1:                  # CRC delimiter
            if b == 0:
                return self.error("form")
            if self.out is None and self.good and self.ack:
                self.next_tx = 0
        elif self.tail == 2:                # ACK slot
            if self.out is not None and b == 1:
                return self.error("ack")
        elif self.tail == 3:                # ACK delimiter
            if b == 0:
                return self.error("form")
            if not self.good:
                return self.error("crc")
        elif b == 0 and self.tail < 10:     # end of frame
            return self.error("form")
        elif self.tail == 10:
            self.frames.append(self.frame)
            if self.out is not None:
                self.queue.pop(0)
                self.sent += 1
            self.out, self.state, self.recessive = None, "wait", 8


class CanBus:
    """Wired AND of the chip (TXD = uio[2], pulled up) and the nodes; RXD = ui[1]."""

    def __init__(self, dut, nodes):
        self.dut, self.nodes = dut, nodes
        self.force = 1                      # 0: the bus is held dominant
        self.cycle, self.edges = 0, []      # of the chip's TXD
        self.hook = None
        set_ui_bit(dut, 1, 1)
        cocotb.start_soon(self._run())

    async def _run(self):
        delay, last, shown = [1] * CAN_LOOP, 1, 1
        while True:
            await RisingEdge(self.dut.clk)
            self.cycle += 1
            try:
                txd = (int(self.dut.uio_out.value) | ~int(self.dut.uio_oe.value)) >> 2 & 1
            except ValueError:
                txd = 1
            if txd != last:
                self.edges.append((self.cycle, txd))
                last = txd
            if self.hook:
                self.hook()
            bus = txd & self.force
            for n in self.nodes:
                bus &= n.tx
            for n in self.nodes:
                n.step(bus)
            delay.append(bus)
            rxd = delay.pop(0)
            if rxd != shown:
                set_ui_bit(self.dut, 1, rxd)
                shown = rxd


def can_request(ident, data=b"", rtr=False, dlc=None):
    """A frame as the host sends it to can_send.S."""
    return (ident << 5 | rtr << 4 | (len(data) if dlc is None else dlc)).to_bytes(2, "big") + bytes(data)


async def can_start(dut, image, nodes):
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    bus = CanBus(dut, nodes)
    rec = EdgeRecorder(dut, 0)
    mon = DeadlineMonitor(dut)
    await load_program(dut, proven_image(image))
    await ClockCycles(dut.clk, 200)
    return bus, rec, mon


async def can_host(dut, request):
    for b in request:
        await send_uart_byte(dut, b, UART_BIT_CYCLES)
        await ClockCycles(dut.clk, 1000)        # the pause can_send.S asks for


async def can_answer(dut, rec, want, limit):
    """Wait until the chip has printed `want` more characters."""
    for _ in range(limit // 200):
        await ClockCycles(dut.clk, 200)
        if rec.cycle - rec.edges[-1][0] > BYTE:
            text, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
            if len(text) >= want:
                dut._log.info(f"the chip answered {text!r}")
                return text
    text, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
    raise AssertionError(f"the chip only answered {text!r}")


def can_grid(edges):
    """Every edge of a frame is a whole number of bits after its start."""
    start = None
    for c, v in edges:
        if start is None or c - start > 12 * CAN_BIT + last:
            start = c
        last = c - start
        expect(last % CAN_BIT == 0, f"TXD edge {last % CAN_BIT} cycles off the bit grid")


async def run_can_send(dut, image, frames):
    expect(can_crc([int(c) for b in b"123456789" for c in f"{b:08b}"]) == 0x059E, "the CRC of the model")
    node = CanNode()
    bus, rec, mon = await can_start(dut, image, [node])
    for n, (ident, data, rtr) in enumerate(frames):
        await can_host(dut, can_request(ident, data, rtr))
        text = await can_answer(dut, rec, n + 1, 60000)
        expect(text == b"K" * (n + 1), f"the chip answered {text!r}, the node saw {node.errors}")
    want = [(i, r, len(d), bytes(d)) for i, d, r in frames]
    dut._log.info(f"CAN node received {[(hex(i), r, d.hex()) for i, r, _, d in node.frames]}")
    expect(node.frames == want, f"received {node.frames}, expected {want}")
    expect(not node.errors, f"errors {node.errors}")
    can_grid(bus.edges)
    expect(not mon.misses, f"missed deadlines: {mon.misses}")
    dut._log.info(f"deadlines: worst observed segments {mon.segments}")


@cocotb.test()
async def test_can_send(dut):
    """CAN at 500 kbit/s: frames of every shape, checked and acknowledged by a node."""
    rnd = random.Random(1)
    frames = [(0x000, bytes(8), False), (0x7FF, b"\xff" * 8, False), (0x078, b"\x3c\x1f\x07", False),
              (0x123, b"", False), (0x555, b"", True)]
    frames += [(rnd.randrange(2048), rnd.randbytes(rnd.randrange(9)), False) for _ in range(7)]
    await run_can_send(dut, "can_send", frames)


@cocotb.test()
async def test_can_wrong(dut):
    """CAN, wrong build: one wrong bit in the CRC polynomial. No node acknowledges."""
    await refused(run_can_send, dut, "can_send_wrong", [(0x123, b"PinV", False)], why="answered b'!'")


@cocotb.test()
async def test_can_no_ack(dut):
    """CAN: alone on the bus, three attempts, each ended by an error flag."""
    node = CanNode(ack=False)
    bus, rec, mon = await can_start(dut, "can_send", [node])
    await can_host(dut, can_request(0x2A5, b"\x01\x80"))
    expect(await can_answer(dut, rec, 1, 60000) == b"!", "a missing ACK was not reported")
    # The error flag starts in the ACK delimiter: the node sees a form error.
    expect(node.errors == ["form"] * 3 and not node.frames, f"{node.errors} {node.frames}")
    expect(not mon.misses, f"missed deadlines: {mon.misses}")


@cocotb.test()
async def test_can_arbitration(dut):
    """CAN: two nodes and the chip start together. The lowest identifier wins,
    nothing is destroyed, and the chip sends its frame afterwards."""
    a, b = CanNode(), CanNode()
    bus, rec, mon = await can_start(dut, "can_send", [a, b])
    a.queue += [(0x100, b"busy" * 2)] * 3 + [(0x2A4, b"wins")]  # against 0x2A5: the last bit decides
    b.queue += [(0x700, b"last")]
    await ClockCycles(dut.clk, 12 * CAN_BIT)                # the first frame is on the bus
    await can_host(dut, can_request(0x2A5, b"chip"))
    expect(await can_answer(dut, rec, 2, 90000) == b"LK", "expected one lost arbitration, then a success")
    await ClockCycles(dut.clk, 120 * CAN_BIT)
    got = [f[3] for f in b.frames]
    dut._log.info(f"order on the bus {got}, lost arbitrations: a {a.lost}, b {b.lost}")
    expect(got == [b"busybusy"] * 3 + [b"wins", b"chip", b"last"], f"{got}")
    expect(a.frames == b.frames and not a.errors and not b.errors, f"errors {a.errors} {b.errors}")
    expect(b.lost >= 2, "the node with the highest identifier must have lost against the chip")
    expect(not mon.misses, f"missed deadlines: {mon.misses}")


@cocotb.test()
@cocotb.parametrize(at=[30, 56])
async def test_can_bus_error(dut, at):
    """CAN: a disturbance in the data (bit 30) or in the end of frame (bit 56):
    the chip raises an error flag and sends the frame again."""
    node = CanNode()
    bus, rec, mon = await can_start(dut, "can_send", [node])
    start = len(bus.edges)

    def disturb():
        if len(bus.edges) > start:
            t = bus.cycle - bus.edges[start][0]
            bus.force = 0 if at * CAN_BIT <= t < (at + 1) * CAN_BIT else 1

    bus.hook = disturb
    # 0x555, 0xAA, 0xAA: 19 + 16 + 15 bits and at most one or two stuff bits
    await can_host(dut, can_request(0x555, b"\xaa\xaa"))
    expect(await can_answer(dut, rec, 1, 60000) == b"K", "not sent again")
    dut._log.info(f"node: {node.frames}, errors {node.errors}")
    expect(node.frames == [(0x555, False, 2, b"\xaa\xaa")] and len(node.errors) == 1,
           f"{node.frames} {node.errors}")
    expect(not mon.misses, f"missed deadlines: {mon.misses}")


@cocotb.test()
async def test_can_stuck_bus(dut):
    """CAN: a bus held dominant is reported; the chip never drives it."""
    bus, rec, _ = await can_start(dut, "can_send", [])
    bus.force = 0
    n = len(bus.edges)
    await can_host(dut, can_request(0x123, b"x"))
    expect(await can_answer(dut, rec, 1, 30000) == b"S", "a stuck bus was not reported")
    expect(len(bus.edges) == n, "the chip drove a stuck bus")


# ---------------------------------------------------------------------------
# I2C target: the chip is the device, the testbench is the controller
# ---------------------------------------------------------------------------

I2C_TARGET = 0x27


class I2cController:
    """Standard mode controller at 100 kHz, with the shortest times that the I2C
    specification (UM10204, table 10) allows it, in cycles of 25 ns."""
    LOW, HIGH = 4700 // CLK_NS, 4000 // CLK_NS      # and 1.3 us of rise and fall times
    EDGE = (10000 - 4700 - 4000) // CLK_NS // 2     # spent after each edge
    DATA = 300 // CLK_NS                            # SDA changes this long after SCL falls
    VALID = 3450 // CLK_NS                          # tVD;DAT, tVD;ACK: the target must be ready
    SETUP = 250 // CLK_NS                           # tSU;DAT

    def __init__(self, dut):
        self.dut = dut
        dut.sda_dev_low.value = 0
        dut.scl_dev_low.value = 0
        self.slowest, self.faults = 0, []
        self.check = True
        cocotb.start_soon(self._watch())

    async def _watch(self):
        """Every change of SDA made by the chip must fall while SCL is low,
        early enough; the chip must never touch SCL."""
        prev, fell, cycle = None, 0, 0
        while True:
            await RisingEdge(self.dut.clk)
            cycle += 1
            try:
                oe, scl = int(self.dut.uio_oe.value), int(self.dut.scl_bus.value)
                high = oe & int(self.dut.uio_out.value) & 1
            except ValueError:
                continue
            pull = oe & 1
            if oe & 2 or high:
                self.faults.append("the target drives SCL, or SDA high")
            if prev and scl == 0 and prev[0] == 1:
                fell = cycle
            if prev and pull != prev[1] and self.check:
                late = cycle - fell
                self.slowest = max(self.slowest, late)
                if scl:
                    self.faults.append("the target moved SDA while SCL was high")
                elif late > self.VALID:
                    self.faults.append(f"SDA valid {late} cycles after SCL fell")
            prev = (scl, pull)

    async def wait(self, n):
        await ClockCycles(self.dut.clk, n)

    def sda(self, level):
        self.dut.sda_dev_low.value = 1 - level

    def scl(self, level):
        self.dut.scl_dev_low.value = 1 - level

    async def start(self):
        """From an idle bus, or from SCL low (repeated START)."""
        self.sda(1)
        await self.wait(self.LOW)
        self.scl(1)
        await self.wait(self.LOW)           # tSU;STA and tBUF
        self.sda(0)
        await self.wait(self.HIGH)          # tHD;STA
        self.scl(0)

    async def stop(self):
        await self.wait(self.DATA)
        self.sda(0)
        await self.wait(self.LOW - self.DATA)
        self.scl(1)
        await self.wait(self.HIGH)
        self.sda(1)
        await self.wait(self.LOW)

    async def bit(self, level):
        """One clock; returns SDA as the controller samples it."""
        await self.wait(self.DATA)
        self.sda(level)
        await self.wait(self.LOW + self.EDGE - self.DATA)
        self.scl(1)
        await self.wait(self.EDGE + self.HIGH)
        value = int(self.dut.sda_bus.value)
        self.scl(0)
        return value

    async def write(self, byte):
        """Returns True if the target acknowledged."""
        for i in range(7, -1, -1):
            await self.bit(byte >> i & 1)
        return await self.bit(1) == 0

    async def read(self, ack):
        value = 0
        for _ in range(8):
            value = value << 1 | await self.bit(1)
        await self.bit(0 if ack else 1)
        return value


def set_inputs(dut, value):
    for i in range(7):
        set_ui_bit(dut, i, value >> i & 1)


async def target_start(dut, image):
    await reset(dut)
    bus = I2cController(dut)
    mon = DeadlineMonitor(dut)
    await load_program(dut, proven_image(image))
    await ClockCycles(dut.clk, 300)
    return bus, mon, lambda: int(dut.uo_out.value) & 0x7F


async def run_i2c_target(dut, image):
    bus, mon, port = await target_start(dut, image)
    rnd = random.Random(2)
    # write three bytes in one transaction
    await bus.start()
    expect(await bus.write(I2C_TARGET << 1), "address not acknowledged")
    for value in (0x55, 0x2A, 0x13):
        expect(await bus.write(value), "data not acknowledged")
        expect(port() == value, f"outputs {port():#x} after writing {value:#x}")
    await bus.stop()
    # another address: silence, and nothing changes
    await bus.start()
    expect(not await bus.write(I2C_TARGET + 1 << 1), "it answered to another address")
    expect(not await bus.write(0x7F), "it acknowledged data for another device")
    await bus.stop()
    expect(port() == 0x13, "data for another device reached the outputs")
    # read several bytes: each one is the inputs at that moment
    await bus.start()
    values = [rnd.randrange(128) for _ in range(4)]
    set_inputs(dut, values[0])
    expect(await bus.write(I2C_TARGET << 1 | 1), "read address not acknowledged")
    got = []
    for n in range(4):
        await bus.wait(40)
        got.append(await bus.read(ack=n < 3) if n == 3 else await read_then(dut, bus, values[n + 1]))
    await bus.stop()
    expect(got == values, f"read {got}, expected {values}")
    # write, repeated START, read; a write to the port in between
    await bus.start()
    expect(await bus.write(I2C_TARGET << 1) and await bus.write(0x64), "not acknowledged")
    await bus.start()
    set_inputs(dut, 0x1B)
    expect(await bus.write(I2C_TARGET << 1 | 1), "not acknowledged after a repeated START")
    expect(await bus.read(ack=False) == 0x1B and port() == 0x64, "wrong data after a repeated START")
    await bus.stop()
    expect(not bus.faults, f"{bus.faults[:3]}")
    dut._log.info(f"I2C target: SDA valid at most {bus.slowest} cycles after SCL falls "
                  f"({bus.slowest * CLK_NS} ns, 3450 allowed)")
    expect(not mon.misses, f"missed deadlines: {mon.misses}")
    dut._log.info(f"deadlines: worst observed segments {mon.segments}")


async def read_then(dut, bus, next_inputs):
    """Read a byte; the inputs change while it is on the bus."""
    value = 0
    for i in range(8):
        value = value << 1 | await bus.bit(1)
        if i == 3:
            set_inputs(dut, next_inputs)
    await bus.bit(0)
    return value


@cocotb.test()
async def test_i2c_target(dut):
    """I2C target at 100 kHz: writes, reads, repeated START, another address."""
    await run_i2c_target(dut, "i2c_target")


@cocotb.test()
async def test_i2c_target_wrong(dut):
    """I2C target, wrong build: SDA moves 130 cycles after SCL. It is exact, and
    pinv_check proves it, but the I2C specification does not allow it."""
    await refused(run_i2c_target, dut, "i2c_target_wrong", why="cycles after SCL fell")


@cocotb.test()
async def test_i2c_target_disturbed(dut):
    """I2C target: a STOP or a START in the middle of a byte, and a clock that
    stops while the chip holds SDA low. It always comes back."""
    bus, mon, port = await target_start(dut, "i2c_target")
    for cut in (bus.stop, bus.start):
        await bus.start()
        expect(await bus.write(I2C_TARGET << 1), "address not acknowledged")
        for level in (1, 0, 1):
            await bus.bit(level)
        await cut()
        if cut == bus.stop:
            await bus.start()
        expect(await bus.write(I2C_TARGET << 1), "lost after an interrupted byte")
        expect(await bus.write(0x31) and port() == 0x31, "wrong data after an interrupted byte")
        await bus.stop()
    set_inputs(dut, 0)
    await bus.start()
    expect(await bus.write(I2C_TARGET << 1 | 1), "read address not acknowledged")
    await bus.bit(1)                        # the chip now holds SDA low; the clock stops low
    await bus.wait(1000)
    expect(int(dut.sda_bus.value) == 0, "the first bits are zeros")
    bus.check = False
    await bus.wait(2 * 4000)                # two waits of I2C_LIMIT
    expect(int(dut.sda_bus.value) == 1, "the chip blocks the bus")
    bus.check = True
    await bus.stop()
    await bus.start()
    expect(await bus.write(I2C_TARGET << 1) and await bus.write(0x0C) and port() == 0x0C, "it did not come back")
    await bus.stop()
    expect(not bus.faults, f"{bus.faults[:3]}")


# ---------------------------------------------------------------------------
# PS/2: a keyboard. DATA = uio[0], CLK = uio[1], both open drain
# ---------------------------------------------------------------------------

class Ps2Keyboard:
    """Sends bytes at the highest clock rate allowed (16.7 kHz, 30 us per half).
    DATA changes 5 us after CLK rises, the least the specification allows. A
    host that pulls CLK low stops it: it sends the whole byte again later."""
    HALF, CHANGE = 30000 // CLK_NS, 5000 // CLK_NS

    def __init__(self, dut):
        self.dut = dut
        self.stopped, self.inhibits = 0, []
        dut.sda_dev_low.value = 0
        dut.scl_dev_low.value = 0
        cocotb.start_soon(self._watch())

    async def _watch(self):
        low = 0
        while True:
            await RisingEdge(self.dut.clk)
            try:
                host = int(self.dut.uio_oe.value) >> 1 & 1
            except ValueError:
                continue
            if host:
                low += 1
            elif low:
                self.inhibits.append(low)
                low = 0

    async def high(self, cycles):
        """CLK released for some time: False if the host pulls it low."""
        for _ in range(cycles // 20):
            await ClockCycles(self.dut.clk, 20)
            if not int(self.dut.scl_bus.value):
                return False
        return True

    async def send(self, byte, parity=None, stop=1, bits=11):
        data = [byte >> i & 1 for i in range(8)]
        parity = 1 - sum(data) % 2 if parity is None else parity
        while True:
            while not await self.high(50000 // CLK_NS):     # idle for 50 us first
                pass
            if await self.frame(([0] + data + [parity, stop])[:bits]):
                return
            self.stopped += 1

    async def frame(self, frame):
        for bit in frame:
            self.dut.sda_dev_low.value = 1 - bit
            if not await self.high(self.HALF - self.CHANGE):
                self.dut.sda_dev_low.value = 0
                return False
            self.dut.scl_dev_low.value = 1
            await ClockCycles(self.dut.clk, self.HALF)
            self.dut.scl_dev_low.value = 0
            await ClockCycles(self.dut.clk, self.CHANGE)
        self.dut.sda_dev_low.value = 0
        return True


async def run_ps2(dut, image, frames, expected):
    await reset(dut)
    rec = EdgeRecorder(dut, 0)
    kbd = Ps2Keyboard(dut)
    mon = DeadlineMonitor(dut)
    await load_program(dut, proven_image(image))
    await ClockCycles(dut.clk, 500)
    for f in frames:
        await kbd.send(**f)
    await ClockCycles(dut.clk, 45000 if "bits" in frames[-1] else 10000)
    text, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
    dut._log.info(f"PS/2: UART {text!r}, host held CLK low for {kbd.inhibits} cycles")
    expect(text == expected, f"printed {text!r}, expected {expected!r}")
    expect(min(kbd.inhibits) * CLK_NS >= 100000, "CLK must be held low for 100 us or more")
    expect(kbd.stopped == 0, "a byte was interrupted")
    expect(not mon.misses, f"missed deadlines: {mon.misses}")


@cocotb.test()
async def test_ps2_receive(dut):
    """PS/2: the A key pressed and released (1C, F0 1C), then all-0 and all-1 bytes."""
    await run_ps2(dut, "ps2_receive", [dict(byte=b) for b in (0x1C, 0xF0, 0x1C, 0x00, 0xFF)],
                  b"1C\nF0\n1C\n00\nFF\n")


@cocotb.test()
async def test_ps2_errors(dut):
    """PS/2: wrong parity, wrong stop bit and a frame cut short; a good byte still passes."""
    await run_ps2(dut, "ps2_receive", [dict(byte=0x1C, parity=1), dict(byte=0x1C), dict(byte=0x5A, stop=0),
                                       dict(byte=0x1C, bits=6)], b"?1C\n??")


@cocotb.test()
async def test_ps2_wrong(dut):
    """PS/2, wrong build: DATA is sampled 40 us after CLK falls, when it may have changed."""
    await refused(run_ps2, dut, "ps2_receive_wrong", [dict(byte=0x1C)], b"1C\n", why="printed")
