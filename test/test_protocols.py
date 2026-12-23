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
