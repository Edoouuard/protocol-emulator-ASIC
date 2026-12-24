# SPDX-FileCopyrightText: © 2026 Edouard Guillermain
# SPDX-License-Identifier: Apache-2.0
#
# End-to-end tests for PinV: load a RISC-V program through the SPI loader,
# run it, and check the protocol it produces on the pins, cycle by cycle.

import sys
from pathlib import Path

import cocotb
import cocotb.simtime
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge, Timer

from deadline_monitor import GATE_LEVEL, DeadlineMonitor

PROGRAMS = Path(__file__).parent / "programs"
sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))
from pinv_check import verify_cert  # noqa: E402
import pinv_receipt  # noqa: E402


def proven_image(name):
    """The image of a test program, only if its proof certificate matches it
    byte for byte (same SHA-256, made by this version of pinv_check)."""
    image, cert = PROGRAMS / f"{name}.bin", PROGRAMS / f"{name}.proof.json"
    assert verify_cert(image, cert), f"{name}.bin has no valid proof certificate: run programs/build.sh"
    return image.read_bytes()

# Must match the BIT_CYCLES the program was built with (see programs/README.md).
UART_BIT_CYCLES = 64

LOAD, SCK, MOSI = 7, 6, 5
SCK_HALF = 4  # loader SCK half period, in clock cycles (SCK = clk / 8)


_ui_shadow = {}


def set_ui_bit(dut, bit, value):
    # Keep our own copy: writes in the same simulation step are not visible
    # when reading dut.ui_in back, so read-modify-write on the signal loses bits.
    v = _ui_shadow.get(id(dut), 0)
    v = (v | (1 << bit)) if value else (v & ~(1 << bit))
    _ui_shadow[id(dut)] = v
    dut.ui_in.value = v


async def reset(dut):
    clock = Clock(dut.clk, 10, unit="ns")
    cocotb.start_soon(clock.start())
    dut.ena.value = 1
    _ui_shadow[id(dut)] = 0
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.sda_dev_low.value = 0       # the previous test may have left the bus held
    dut.scl_dev_low.value = 0
    dut.i2c_rise.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)


async def reset_again(dut):
    """Pulse rst_n once more: reset() also starts the clock, so call it once per test."""
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)


async def load_program(dut, image: bytes, half=SCK_HALF):
    """Shift the program in through the loader (SPI mode 0, MSB first)."""
    set_ui_bit(dut, LOAD, 1)
    await ClockCycles(dut.clk, 8)
    for byte in image:
        for i in range(7, -1, -1):
            set_ui_bit(dut, MOSI, (byte >> i) & 1)
            await ClockCycles(dut.clk, half)
            set_ui_bit(dut, SCK, 1)
            await ClockCycles(dut.clk, half)
            set_ui_bit(dut, SCK, 0)
    await ClockCycles(dut.clk, 8)
    set_ui_bit(dut, LOAD, 0)


class EdgeRecorder:
    """Records (cycle, value) every time one output bit changes."""

    def __init__(self, dut, bit):
        self.dut, self.bit = dut, bit
        self.cycle = 0
        self.edges = []
        cocotb.start_soon(self._run())

    async def _run(self):
        last = None
        while True:
            await RisingEdge(self.dut.clk)
            self.cycle += 1
            try:
                v = (int(self.dut.uo_out.value) >> self.bit) & 1
            except ValueError:
                continue
            if v != last:
                self.edges.append((self.cycle, v))
                last = v


def decode_uart(edges, bit_cycles, start_index=0):
    """Decode 8N1 frames from recorded edges. Returns (bytes, bit_widths)."""
    def level_at(c):
        level = 1
        for (t, v) in edges:
            if t > c:
                break
            level = v
        return level

    out, widths = [], []
    i = start_index
    # At the very start, ignore the reset state until the line first goes idle (high).
    if start_index == 0:
        while i < len(edges) and edges[i][1] != 1:
            i += 1
    while i < len(edges):
        t, v = edges[i]
        if v == 0:  # start bit
            byte = 0
            for b in range(8):
                byte |= level_at(t + bit_cycles * (b + 1) + bit_cycles // 2) << b
            stop = level_at(t + bit_cycles * 9 + bit_cycles // 2)
            assert stop == 1, f"missing stop bit after byte 0x{byte:02x}"
            out.append(byte)
            frame_end = t + bit_cycles * 10
            # every edge inside the frame must sit on an exact multiple of the bit period
            for (te, _) in edges[i:]:
                if te >= frame_end:
                    break
                widths.append((te - t) % bit_cycles)
            while i < len(edges) and edges[i][0] < frame_end:
                i += 1
        else:
            i += 1
    return bytes(out), widths


async def send_uart_byte(dut, byte, bit_cycles, bit=0):
    for level in [0] + [(byte >> b) & 1 for b in range(8)] + [1]:
        set_ui_bit(dut, bit, level)
        await ClockCycles(dut.clk, bit_cycles)


@cocotb.test()
async def test_uart_hello_and_echo(dut):
    """UART TX at an exact bit period, then RX -> TX echo, all in firmware."""
    await reset(dut)
    set_ui_bit(dut, 0, 1)  # RX idle high
    image = proven_image("uart_echo")
    dut._log.info(f"loading {len(image)} bytes")

    rec = EdgeRecorder(dut, 0)
    mon = DeadlineMonitor(dut)
    await load_program(dut, image)

    # 6 characters + start-up margin: wait for the whole message to finish.
    await ClockCycles(dut.clk, UART_BIT_CYCLES * 10 * 9)
    text, widths = decode_uart(rec.edges, UART_BIT_CYCLES)
    dut._log.info(f"received {text!r}")
    assert text == b"Hello\n", f"unexpected output {text!r}"
    assert set(widths) == {0}, f"edges off the bit grid: {sorted(set(widths))}"

    n_before = len(rec.edges)
    # The echo loop is single-threaded: it cannot receive while it transmits,
    # so each byte is sent once the previous echo has finished (like typing).
    for byte in b"PinV":
        await send_uart_byte(dut, byte, UART_BIT_CYCLES)
        # the echo takes 10 bit periods plus a fixed set-up time in cycles
        await ClockCycles(dut.clk, UART_BIT_CYCLES * 12 + 300)
    echo, widths = decode_uart(rec.edges, UART_BIT_CYCLES, start_index=n_before)
    dut._log.info(f"echo {echo!r}")
    assert echo == b"PinV", f"unexpected echo {echo!r}"
    assert set(widths) == {0}, f"echo edges off the bit grid: {sorted(set(widths))}"
    assert not mon.misses, f"missed deadlines: {mon.misses}"
    dut._log.info(f"deadlines: worst observed segments {mon.segments}")


@cocotb.test()
async def test_reload(dut):
    """Loading again while running restarts the core with the new program."""
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    image = proven_image("uart_echo")
    await load_program(dut, image)
    await ClockCycles(dut.clk, UART_BIT_CYCLES * 15)  # interrupt mid-message

    await load_program(dut, image)
    # Record from the restart: the line is low while the core is in reset,
    # then goes idle (high) when the new program starts.
    rec = EdgeRecorder(dut, 0)
    await ClockCycles(dut.clk, UART_BIT_CYCLES * 10 * 8)
    text, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
    assert text.endswith(b"Hello\n"), f"unexpected output after reload {text!r}"


# ---------------------------------------------------------------------------
# SPI: simulated SPI flash answering the JEDEC ID command (0x9F)
# ---------------------------------------------------------------------------

SPI_HALF = 12  # must match the SPI_HALF the programs were built with
SPI_JEDEC_ID = [0xEF, 0x40, 0x18]  # Winbond W25Q128


class SpiFlash:
    """SPI slave model: SCK = uo[1], MOSI = uo[2], CS_n = uo[3], MISO = ui[1]."""

    def __init__(self, dut, mode, response):
        self.dut = dut
        self.cpol, self.cpha = (mode >> 1) & 1, mode & 1
        self.response = response
        self.received = []
        self.idle_errors = 0
        cocotb.start_soon(self._run())

    def _drive(self, bits, idx):
        set_ui_bit(self.dut, 1, bits[idx] if idx < len(bits) else 1)

    async def _run(self):
        prev = None
        bits, idx, cur, nbits = [], 0, 0, 0
        while True:
            await RisingEdge(self.dut.clk)
            try:
                v = int(self.dut.uo_out.value)
            except ValueError:
                continue
            sck, mosi, cs = (v >> 1) & 1, (v >> 2) & 1, (v >> 3) & 1
            if prev is None:
                prev = (sck, cs)
                continue
            psck, pcs = prev
            if pcs == 1 and cs == 0:  # selected
                bits = [(b >> i) & 1 for b in self.response for i in range(7, -1, -1)]
                idx, cur, nbits = 0, 0, 0
                if self.cpha == 0:  # first bit must be ready before the first edge
                    self._drive(bits, idx)
                    idx += 1
            elif cs == 0 and sck != psck:
                leading = sck != self.cpol
                if leading == (self.cpha == 0):  # sampling edge
                    cur = (cur << 1) | mosi
                    nbits += 1
                    if nbits % 8 == 0:
                        self.received.append(cur & 0xFF)
                else:  # shifting edge
                    self._drive(bits, idx)
                    idx += 1
            elif cs == 1 and pcs == 1 and sck != self.cpol and len(self.received) > 0:
                self.idle_errors += 1  # SCK not at its idle level while deselected
            prev = (sck, cs)


async def run_spi_mode(dut, mode):
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    rec = EdgeRecorder(dut, 0)
    sck = EdgeRecorder(dut, 1)
    flash = SpiFlash(dut, mode, [0x00] + SPI_JEDEC_ID)
    mon = DeadlineMonitor(dut)
    await load_program(dut, proven_image(f"spi_jedec_mode{mode}"))
    await ClockCycles(dut.clk, 9000)
    text, widths = decode_uart(rec.edges, UART_BIT_CYCLES)
    dut._log.info(f"mode {mode}: MOSI {bytes(flash.received).hex()} UART {text.hex()}")
    assert flash.received == [0x9F, 0, 0, 0], f"bad MOSI bytes {flash.received}"
    assert list(text) == SPI_JEDEC_ID, f"bad ID printed {text.hex()}"
    assert set(widths) == {0}
    # Every SCK edge inside a byte is exactly half a period after the last one.
    cycles = [c for c, _ in sck.edges][-64:]    # 4 bytes, 16 edges each
    halves = {b - a for n in range(0, 64, 16) for a, b in zip(cycles[n:n + 16], cycles[n + 1:n + 16])}
    assert halves == {SPI_HALF}, f"SCK half periods {sorted(halves)}, expected {SPI_HALF}"
    assert flash.idle_errors == 0, "SCK not at idle level after deselect"
    assert not mon.misses, f"missed deadlines: {mon.misses}"
    dut._log.info(f"deadlines: worst observed segments {mon.segments}")


@cocotb.test()
async def test_spi_mode0(dut):
    """SPI mode 0: read a flash JEDEC ID and print it on the UART."""
    await run_spi_mode(dut, 0)


@cocotb.test()
async def test_spi_mode1(dut):
    """SPI mode 1."""
    await run_spi_mode(dut, 1)


@cocotb.test()
async def test_spi_mode2(dut):
    """SPI mode 2."""
    await run_spi_mode(dut, 2)


@cocotb.test()
async def test_spi_mode3(dut):
    """SPI mode 3."""
    await run_spi_mode(dut, 3)


# ---------------------------------------------------------------------------
# I2C: simulated device with one register, open-drain bus, clock stretching
# ---------------------------------------------------------------------------

CLK_NS = 25  # the chip clock is 40 MHz (the simulation clock runs faster)

# Minimum times of the I2C specification for the master, in ns, and SCL limit.
I2C_SPEC = {
    "standard": dict(low=4700, high=4000, hd_sta=4000, su_sta=4700, su_sto=4000, su_dat=250, khz=100),
    "fast":     dict(low=1300, high=600,  hd_sta=600,  su_sta=600,  su_sto=600,  su_dat=100, khz=400),
}


class I2cTiming:
    """Records every edge of the bus and checks it against I2C_SPEC."""

    def __init__(self, dut):
        self.dut = dut
        self.edges = []         # (cycle, line, level, level of the other line)
        cocotb.start_soon(self._run())

    async def _run(self):
        prev, cycle = None, 0
        while True:
            await RisingEdge(self.dut.clk)
            cycle += 1
            try:
                now = (int(self.dut.sda_bus.value), int(self.dut.scl_bus.value))
            except ValueError:
                continue
            if prev is not None:
                if now[0] != prev[0]:
                    self.edges.append((cycle, "sda", now[0], now[1]))
                if now[1] != prev[1]:
                    self.edges.append((cycle, "scl", now[1], now[0]))
            prev = now

    def check(self, mode, least_khz=None):
        spec, worst = I2C_SPEC[mode], {}

        def seen(name, cycles):
            worst[name] = min(worst.get(name, 1 << 30), cycles * CLK_NS)

        rise = fall = start = sda = None
        for cycle, line, level, other in self.edges:
            if line == "scl" and level == 1:
                if fall is not None:
                    seen("low", cycle - fall)
                if sda is not None:
                    seen("su_dat", cycle - sda)
                if rise is not None:
                    seen("period", cycle - rise)
                rise = cycle
            elif line == "scl":
                if start is not None:
                    seen("hd_sta", cycle - start)
                elif rise is not None:
                    seen("high", cycle - rise)
                fall, start = cycle, None
            else:
                sda = cycle
                if other == 1 and level == 0:       # START, repeated or not
                    if rise is not None:
                        seen("su_sta", cycle - rise)
                    start = cycle
                elif other == 1:                    # STOP
                    seen("su_sto", cycle - rise)
        for name, least in spec.items():
            if name != "khz":
                assert worst[name] >= least, f"{mode} mode: {name} = {worst[name]} ns, minimum {least}"
        khz = 1e6 / worst["period"]
        assert khz <= spec["khz"], f"SCL at {khz:.1f} kHz, above the {spec['khz']} kHz of {mode} mode"
        assert khz >= (least_khz or 0.95 * spec["khz"]), f"SCL only reaches {khz:.1f} kHz"
        return worst, khz


class I2cDevice:
    """I2C slave model on the testbench's open-drain bus (tb.sda_bus / tb.scl_bus)."""

    def __init__(self, dut, address, registers, stretch=0):
        self.dut = dut
        self.address = address
        self.registers = registers
        self.stretch = stretch
        self.log = []
        self.scl_edges = []
        dut.sda_dev_low.value = 0
        dut.scl_dev_low.value = 0
        cocotb.start_soon(self._run())

    def _sda(self, level):
        self.dut.sda_dev_low.value = 0 if level else 1

    async def _stretch(self):
        self.dut.scl_dev_low.value = 1
        await ClockCycles(self.dut.clk, self.stretch)
        self.dut.scl_dev_low.value = 0

    async def _run(self):
        prev = None
        state, nbits, cur, ack_bit = "idle", 0, 0, 1
        reading, out, ptr, cycle = False, 0, 0, 0
        while True:
            await RisingEdge(self.dut.clk)
            cycle += 1
            try:
                sda, scl = int(self.dut.sda_bus.value), int(self.dut.scl_bus.value)
            except ValueError:
                continue
            if prev is None:
                prev = (sda, scl)
                continue
            psda, pscl = prev
            prev = (sda, scl)
            if scl != pscl:
                self.scl_edges.append((cycle, scl))
            if scl == 1 and pscl == 1 and sda != psda:
                self._sda(1)
                if sda == 0:
                    self.log.append("START")
                    state, nbits, cur = "addr", 0, 0
                else:
                    self.log.append("STOP")
                    state = "idle"
                continue
            if state == "idle":
                continue
            if scl == 1 and pscl == 0:  # rising edge: sample
                if nbits < 8:
                    cur = ((cur << 1) | sda) & 0xFF
                    nbits += 1
                elif nbits == 9:
                    ack_bit = sda
            elif scl == 0 and pscl == 1:  # falling edge: drive
                if nbits == 8:  # start of the 9th clock
                    nbits = 9
                    if state == "addr":
                        match = (cur >> 1) == self.address
                        reading = bool(cur & 1)
                        self.log.append(("addr", cur, "ACK" if match else "NACK"))
                        self._sda(0 if match else 1)
                        if not match:
                            state = "ignore"
                        elif self.stretch:
                            cocotb.start_soon(self._stretch())
                    elif state in ("write", "ptr"):
                        self.log.append(("write", cur))
                        if state == "ptr":
                            ptr = cur
                        self._sda(0)
                    elif state == "send":
                        self._sda(1)  # master answers ACK/NACK
                elif nbits == 9:  # end of the 9th clock
                    self._sda(1)
                    nbits, cur = 0, 0
                    if state == "addr":
                        state = "send" if reading else "ptr"
                    elif state == "ptr":
                        state = "write"
                    elif state == "send":
                        self.log.append(("read", out, "ACK" if ack_bit == 0 else "NACK"))
                        if ack_bit != 0:
                            state = "ignore"
                    if state == "send":
                        out = self.registers.get(ptr, 0xFF)
                        ptr += 1
                        self._sda((out >> 7) & 1)
                elif state == "send" and 0 < nbits < 8:
                    self._sda((out >> (7 - nbits)) & 1)


async def run_i2c_read(dut, image, mode, stretch, rise=0, least_khz=None):
    await reset(dut)
    dut.i2c_rise.value = rise
    set_ui_bit(dut, 0, 1)
    rec = EdgeRecorder(dut, 0)
    dev = I2cDevice(dut, 0x68, {0x75: 0x71}, stretch=stretch)
    mon = DeadlineMonitor(dut)
    await load_program(dut, proven_image(image))
    bus = I2cTiming(dut)
    await ClockCycles(dut.clk, 20000 if mode == "standard" else 7000)
    text, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
    dut._log.info(f"I2C log {dev.log}, UART {text.hex()}")
    assert dev.log == [
        "START", ("addr", 0xD0, "ACK"), ("write", 0x75),
        "START", ("addr", 0xD1, "ACK"), ("read", 0x71, "NACK"),
        "STOP",
    ], f"unexpected bus transaction {dev.log}"
    assert list(text) == [0x71], f"bad value printed {text.hex()}"
    worst, khz = bus.check(mode, least_khz)
    dut._log.info(f"{mode} mode: {khz:.1f} kHz, shortest times in ns {worst}")
    assert not mon.misses, f"missed deadlines: {mon.misses}"
    dut._log.info(f"deadlines: worst observed segments {mon.segments}")


@cocotb.test()
async def test_i2c_register_read(dut):
    """I2C at 100 kHz: write register pointer, repeated START, read one byte."""
    await run_i2c_read(dut, "i2c_read", "standard", stretch=0)


@cocotb.test()
async def test_i2c_fast(dut):
    """I2C at 400 kHz (fast mode), every bus time within the specification."""
    await run_i2c_read(dut, "i2c_read_fast", "fast", stretch=0)


@cocotb.test()
async def test_i2c_fast_stretch(dut):
    """I2C at 400 kHz with a device that stretches the clock after each address."""
    await run_i2c_read(dut, "i2c_read_fast", "fast", stretch=200)


@cocotb.test()
async def test_i2c_nack(dut):
    """I2C: a missing device (no ACK) is detected; the program prints '!' and sends STOP."""
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    rec = EdgeRecorder(dut, 0)
    dev = I2cDevice(dut, 0x50, {})
    await load_program(dut, proven_image("i2c_read_fast"))
    await ClockCycles(dut.clk, 6000)
    text, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
    assert dev.log == ["START", ("addr", 0xD0, "NACK"), "STOP"], f"unexpected {dev.log}"
    assert text == b"!", f"unexpected output {text!r}"


@cocotb.test()
async def test_i2c_stuck_bus(dut):
    """Security: a device that holds SCL low forever cannot hang the chip.
    Every wait on SCL is bounded; the program finishes and reports '#'."""
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    rec = EdgeRecorder(dut, 0)
    dev = I2cDevice(dut, 0x68, {0x75: 0x71})
    await load_program(dut, proven_image("i2c_read_fast"))
    # let the address byte go through, then hold SCL low for good
    await ClockCycles(dut.clk, 1500)
    dut.scl_dev_low.value = 1
    await ClockCycles(dut.clk, 60000)
    text, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
    dut._log.info(f"I2C log {dev.log}, UART {text!r}")
    assert text == b"#", f"expected the stuck-bus report, got {text!r}"


@cocotb.test()
async def test_i2c_bus_stall(dut):
    """A device that holds SCL past the limit, then lets go: the program must
    say '#', not print a value read from a bus that misbehaved. Found by
    tools/pinv_prove.py, not by a test."""
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    rec = EdgeRecorder(dut, 0)
    I2cDevice(dut, 0x68, {0x75: 0x71}, stretch=1500)    # the limit is 1000 cycles
    await load_program(dut, proven_image("i2c_read_fast"))
    await ClockCycles(dut.clk, 30000)
    text, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
    assert text == b"#", f"a stalled bus was reported as {text!r}"


@cocotb.test()
async def test_i2c_after_idle_state(dut):
    """An earlier program left SDA and SCL high and enabled (SET.IDLE survives a reload).
    The next one must take them low before it uses them, and never drive them high."""
    await reset(dut)
    program = bytes.fromhex("93020030"          # li t0, 0x300
                            "0bE0520a" "01a0")  # SET_IDLE(zero, t0, t0); j .
    await load_program(dut, program)
    await ClockCycles(dut.clk, 100)
    set_ui_bit(dut, LOAD, 1)
    await ClockCycles(dut.clk, 20)
    assert int(dut.uio_out.value) & int(dut.uio_oe.value) & 3 == 3, "the idle state is not there"
    set_ui_bit(dut, LOAD, 0)
    await load_program(dut, proven_image("i2c_read"))
    await ClockCycles(dut.clk, 60)              # its first two instructions are done
    for _ in range(20000):
        await RisingEdge(dut.clk)
        high = int(dut.uio_out.value) & int(dut.uio_oe.value) & 3
        assert not high, f"open-drain lines driven high: {high:#x}"


@cocotb.test()
async def test_lock(dut):
    """Security: once the program has executed LOCK, the LOAD pin is ignored:
    the program can neither be replaced nor stopped from outside."""
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    await load_program(dut, proven_image("uart_echo_locked"))
    await ClockCycles(dut.clk, UART_BIT_CYCLES * 10 * 8)   # "Hello\n" sent

    # Try to load another program; watch that the core is never held in reset.
    stopped = []

    async def watch():
        while True:
            await RisingEdge(dut.clk)
            if int(dut.user_project.core_resetn.value) == 0:
                stopped.append(1)

    if not GATE_LEVEL:   # internal signals only exist in RTL simulation
        w = cocotb.start_soon(watch())
    await load_program(dut, proven_image("i2c_read"))
    if not GATE_LEVEL:
        w.cancel()
        assert not stopped, "LOAD stopped the core although the chip is locked"
        assert int(dut.user_project.locked.value) == 1

    # The original program still runs: it echoes.
    rec = EdgeRecorder(dut, 0)
    await send_uart_byte(dut, ord("K"), UART_BIT_CYCLES)
    await ClockCycles(dut.clk, UART_BIT_CYCLES * 12 + 300)
    echo, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
    assert echo == b"K", f"locked program no longer echoes: {echo!r}"

    # A reset unlocks the chip.
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)
    if not GATE_LEVEL:
        assert int(dut.user_project.locked.value) == 0


# ---------------------------------------------------------------------------
# WS2812 LEDs: the PULSE waveform serializer
# ---------------------------------------------------------------------------

WS_PERIOD, WS_T0, WS_T1, WS_RESET = 50, 16, 32, 12000   # firmware defaults
WS_COLORS = [0xFF0000, 0x00FF00, 0x0000FF, 0xA5C35A]    # 0xGGRRBB, as in ws2812.S


def decode_ws2812(edges):
    """Split the line into frames of (rise cycle, high time) pulses."""
    pulses, rise = [], None
    for cycle, v in edges:
        if v == 1:
            rise = cycle
        elif rise is not None:
            pulses.append((rise, cycle - rise))
            rise = None
    frames, cur = [], []
    for p in pulses:
        if cur and p[0] - cur[-1][0] > WS_RESET // 2:
            frames.append(cur)
            cur = []
        cur.append(p)
    if cur:
        frames.append(cur)
    return frames


@cocotb.test()
async def test_ws2812(dut):
    """WS2812 LED chain: one PULSE per bit, both edges exact to the cycle."""
    await reset(dut)
    rec = EdgeRecorder(dut, 1)
    mon = DeadlineMonitor(dut)
    await load_program(dut, proven_image("ws2812"))
    await ClockCycles(dut.clk, 2 * (24 * 4 * WS_PERIOD + WS_RESET) + 3000)

    frames = decode_ws2812(rec.edges)
    assert len(frames) >= 2, f"expected two frames, got {len(frames)}"
    colors = WS_COLORS
    for n, frame in enumerate(frames[:2]):
        assert len(frame) == 96, f"frame {n}: {len(frame)} bits instead of 96"
        widths = {w for _, w in frame}
        assert widths <= {WS_T0, WS_T1}, f"frame {n}: pulse widths {sorted(widths)}"
        periods = {b[0] - a[0] for a, b in zip(frame, frame[1:])}
        assert periods == {WS_PERIOD}, f"frame {n}: bit periods {sorted(periods)}"
        bits = [1 if w == WS_T1 else 0 for _, w in frame]
        words = [int("".join(map(str, bits[i:i + 24])), 2) for i in range(0, 96, 24)]
        dut._log.info(f"frame {n}: {[f'{w:06x}' for w in words]}")
        assert words == colors, f"frame {n}: {[hex(w) for w in words]}"
        colors = colors[1:] + colors[:1]   # the program rotates by one LED
    gap = frames[1][0][0] - (frames[0][-1][0] + frames[0][-1][1])
    assert gap >= WS_RESET, f"latch time {gap} < {WS_RESET}"
    assert not mon.misses, f"missed deadlines: {mon.misses}"


@cocotb.test()
async def test_idle_state(dut):
    """SET.IDLE: during a program reload the outputs hold the idle state the
    program chose (here UART TX high), not zero; a chip reset clears it."""
    await reset(dut)
    await load_program(dut, proven_image("uart_echo"))
    await ClockCycles(dut.clk, 200)
    set_ui_bit(dut, LOAD, 1)                    # reload: core held in reset
    await ClockCycles(dut.clk, 20)
    assert int(dut.uo_out.value) & 0x7F == 0x00, "without SET.IDLE the outputs reset to 0"
    set_ui_bit(dut, LOAD, 0)

    await load_program(dut, proven_image("ws2812"))
    await ClockCycles(dut.clk, 200)             # SET.IDLE executed
    set_ui_bit(dut, LOAD, 1)
    await ClockCycles(dut.clk, 20)
    assert int(dut.uo_out.value) & 0x7F == 0x01, f"idle state not applied: {int(dut.uo_out.value):#x}"
    await ClockCycles(dut.clk, 2000)            # held for the whole reload
    assert int(dut.uo_out.value) & 0x7F == 0x01
    set_ui_bit(dut, LOAD, 0)

    dut.rst_n.value = 0                         # chip reset clears it
    await ClockCycles(dut.clk, 5)
    assert int(dut.uo_out.value) & 0x7F == 0x00, "chip reset must clear the idle state"
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)


# ---------------------------------------------------------------------------
# SPI bus firewall: host <-> PinV <-> flash
# ---------------------------------------------------------------------------

FW_HALF = 600   # host SCK half period, cycles (see spi_firewall.S)


class FlashMemory:
    """SPI flash model (mode 0) behind the firewall: SCK = uo[1], MOSI = uo[2],
    CS_n = uo[3], MISO = ui[1]. Executes READ, JEDEC ID, WREN, PAGE PROGRAM,
    SECTOR ERASE, so a command that got through would really change it."""

    def __init__(self, dut, size=256):
        self.dut = dut
        self.mem = bytearray((i * 7 + 3) & 0xFF for i in range(size))
        self.wel = False
        self.commands = []      # every opcode the flash received
        cocotb.start_soon(self._run())

    def _respond(self, cmd_bytes):
        op = cmd_bytes[0]
        if op == 0x9F:
            return SPI_JEDEC_ID
        if op == 0x03 and len(cmd_bytes) >= 4:
            a = (cmd_bytes[1] << 16) | (cmd_bytes[2] << 8) | cmd_bytes[3]
            return [self.mem[(a + i) % len(self.mem)] for i in range(64)]
        return []

    async def _run(self):
        prev_sck, prev_cs = 0, 1
        cur, nbits, rx, out = 0, 0, [], []
        while True:
            await RisingEdge(self.dut.clk)
            try:
                v = int(self.dut.uo_out.value)
            except ValueError:
                continue
            sck, mosi, cs = (v >> 1) & 1, (v >> 2) & 1, (v >> 3) & 1
            if cs == 1:
                if prev_cs == 0 and rx:
                    self._execute(rx)
                cur, nbits, rx, out = 0, 0, [], []
                set_ui_bit(self.dut, 1, 0)
            elif sck and not prev_sck:          # rising: sample MOSI
                cur = ((cur << 1) | mosi) & 0xFF
                nbits += 1
                if nbits % 8 == 0:
                    rx.append(cur)
                    if len(rx) == 1:
                        self.commands.append(cur)
                    if not out:
                        out = [(b >> i) & 1 for b in self._respond(rx) for i in range(7, -1, -1)]
            elif not sck and prev_sck and out:  # falling: shift out the next bit
                set_ui_bit(self.dut, 1, out.pop(0))
            prev_sck, prev_cs = sck, cs

    def _execute(self, rx):
        op = rx[0]
        if op == 0x06:
            self.wel = True
        elif op == 0x02 and self.wel and len(rx) >= 4:
            a = (rx[1] << 16) | (rx[2] << 8) | rx[3]
            for i, b in enumerate(rx[4:]):
                self.mem[(a + i) % len(self.mem)] &= b
            self.wel = False
        elif op == 0x20 and self.wel and len(rx) >= 4:
            a = ((rx[1] << 16) | (rx[2] << 8) | rx[3]) & ~0xFF
            for i in range(256):
                self.mem[(a + i) % len(self.mem)] = 0xFF
            self.wel = False


async def host_transfer(dut, tx, nread=0):
    """SPI host, mode 0: SCK = ui[2], MOSI = ui[3], CS_n = ui[4], MISO = uo[4]."""
    out = []
    set_ui_bit(dut, 4, 0)
    await ClockCycles(dut.clk, FW_HALF)
    for byte in list(tx) + [0] * nread:
        val = 0
        for i in range(7, -1, -1):
            set_ui_bit(dut, 3, (byte >> i) & 1)
            await ClockCycles(dut.clk, FW_HALF)
            set_ui_bit(dut, 2, 1)
            val = (val << 1) | ((int(dut.uo_out.value) >> 4) & 1)
            await ClockCycles(dut.clk, FW_HALF)
            set_ui_bit(dut, 2, 0)
        out.append(val)
    await ClockCycles(dut.clk, FW_HALF)
    set_ui_bit(dut, 4, 1)
    await ClockCycles(dut.clk, FW_HALF)
    return out[len(tx):]


@cocotb.test()
async def test_spi_firewall(dut):
    """Cyber demo: reads reach the flash, write and erase commands from the
    host are dropped before the flash sees them, and logged on the UART."""
    await reset(dut)
    set_ui_bit(dut, 4, 1)                       # host CS_n idle
    rec = EdgeRecorder(dut, 0)
    flash = FlashMemory(dut)
    before = bytes(flash.mem)
    await load_program(dut, proven_image("spi_firewall"))
    await ClockCycles(dut.clk, 200)

    jedec = await host_transfer(dut, [0x9F], 3)
    assert jedec == SPI_JEDEC_ID, f"JEDEC ID through the firewall: {jedec}"
    data = await host_transfer(dut, [0x03, 0x00, 0x00, 0x10], 4)
    assert data == list(before[0x10:0x14]), f"READ through the firewall: {data}"

    # Attack: write enable, page program, sector erase.
    await host_transfer(dut, [0x06])
    await ClockCycles(dut.clk, UART_BIT_CYCLES * 25)
    await host_transfer(dut, [0x02, 0x00, 0x00, 0x10, 0x00, 0x00])
    await ClockCycles(dut.clk, UART_BIT_CYCLES * 25)
    await host_transfer(dut, [0x20, 0x00, 0x00, 0x00])
    await ClockCycles(dut.clk, UART_BIT_CYCLES * 25)

    assert bytes(flash.mem) == before, "the flash was modified through the firewall"
    assert flash.commands == [0x9F, 0x03], f"commands that reached the flash: {flash.commands}"
    log, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
    dut._log.info(f"firewall log {log!r}")
    assert log == b"!\x06!\x02!\x20", f"firewall log {log!r}"

    # Still serving reads after the attack.
    data = await host_transfer(dut, [0x03, 0x00, 0x00, 0x20], 2)
    assert data == list(before[0x20:0x22]), f"READ after the attack: {data}"

    # The host cannot reload PinV to remove the firewall: LOAD is ignored.
    set_ui_bit(dut, LOAD, 1)
    await ClockCycles(dut.clk, 50)
    assert (int(dut.uo_out.value) >> 3) & 1 == 1, "flash deselected"
    set_ui_bit(dut, LOAD, 0)
    data = await host_transfer(dut, [0x9F], 3)
    assert data == SPI_JEDEC_ID, "firewall stopped by the LOAD pin"


@cocotb.test()
async def test_firewall_abandoned_command(dut):
    """A host that gives up after 4 bits, then sends a normal read at once: the
    read must work. Found by tools/pinv_prove.py, not by a test."""
    await reset(dut)
    set_ui_bit(dut, 4, 1)
    rec = EdgeRecorder(dut, 0)
    flash = FlashMemory(dut)
    await load_program(dut, proven_image("spi_firewall"))
    await ClockCycles(dut.clk, 200)
    set_ui_bit(dut, 4, 0)
    await ClockCycles(dut.clk, FW_HALF)
    for _ in range(4):
        set_ui_bit(dut, 2, 1)
        await ClockCycles(dut.clk, FW_HALF)
        set_ui_bit(dut, 2, 0)
        await ClockCycles(dut.clk, FW_HALF)
    set_ui_bit(dut, 4, 1)
    await ClockCycles(dut.clk, FW_HALF)
    jedec = await host_transfer(dut, [0x9F], 3)
    await ClockCycles(dut.clk, UART_BIT_CYCLES * 25)
    log, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
    assert (jedec, flash.commands, log) == (SPI_JEDEC_ID, [0x9F], b""), \
        f"after an abandoned command: ID {jedec}, flash saw {flash.commands}, log {log!r}"


# ---------------------------------------------------------------------------
# Witness: receipts the program cannot forge, and an agent that tries to cheat
# ---------------------------------------------------------------------------

CHALLENGE = bytes(range(0xA0, 0xB4))        # 20 bytes: also covers a partial block
RECEIPT_CYCLES = 32 * 10 * 16


async def load_challenge(dut, secret):
    """Before the first program: raise LOAD with SCK high."""
    set_ui_bit(dut, SCK, 1)
    await ClockCycles(dut.clk, 4)
    set_ui_bit(dut, LOAD, 1)
    await ClockCycles(dut.clk, 8)
    set_ui_bit(dut, SCK, 0)
    await load_program(dut, secret)
    await ClockCycles(dut.clk, 40)


async def read_receipt(dut):
    """Collect the 32 bytes the witness sends on uo[7] after a rise of LOAD."""
    out = bytearray()
    for _ in range(pinv_receipt.FRAME):
        for _ in range(400):
            await RisingEdge(dut.clk)
            if not int(dut.uo_out.value) >> 7 & 1:
                break
        else:
            raise AssertionError(f"no receipt: {len(out)} bytes received")
        await ClockCycles(dut.clk, 8)
        byte = 0
        for b in range(8):
            await ClockCycles(dut.clk, 16)
            byte |= (int(dut.uo_out.value) >> 7 & 1) << b
        await ClockCycles(dut.clk, 16)
        assert int(dut.uo_out.value) >> 7 & 1, "missing stop bit"
        out.append(byte)
    await ClockCycles(dut.clk, 20)              # end of the last stop bit
    return bytes(out)


async def ask_receipt(dut):
    """Pulse LOAD without a clock: a receipt, and no new program."""
    set_ui_bit(dut, LOAD, 1)
    r = cocotb.start_soon(read_receipt(dut))
    await ClockCycles(dut.clk, 40)
    set_ui_bit(dut, LOAD, 0)
    return await r


async def load_and_log(dut, log, image):
    """Load a program; the receipt that closes what came before is logged first."""
    r = cocotb.start_soon(read_receipt(dut))
    await load_program(dut, image)
    log += [("receipt", await r), ("load", image)]


@cocotb.test()
async def test_witness_honest(dut):
    """Witness: an honest SPI session. The receipts are authentic, and their
    facts are what really happened on the pins."""
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    SpiFlash(dut, 0, [0x00] + SPI_JEDEC_ID)
    await load_challenge(dut, CHALLENGE)
    assert int(dut.uo_out.value) == 0x80, "nothing may run after a challenge"
    log, image = [], proven_image("spi_jedec_mode0")
    await load_and_log(dut, log, image)
    await ClockCycles(dut.clk, 9000)
    log.append(("receipt", await ask_receipt(dut)))
    bad, f = pinv_receipt.check(log, CHALLENGE, allow=[image], max_loads=1, moved=[0, 1, 2, 3], read=[1])
    dut._log.info(f"witness: {f}")
    assert not bad, bad
    assert pinv_receipt.pins(f["moved"]) == [0, 1, 2, 3]
    assert pinv_receipt.pins(f["read"]) == [1]
    assert f["loads"] == 1 and f["seq"] == 1 and not f["locked"]
    # 1 pin set-up, 2 chip select, 4 bytes of 34 and 3 UART bytes of 13 PinV instructions
    assert f["ops"] == 1 + 1 + 1 + 4 * 35 + 1 + 3 * 13, f"{f['ops']} instructions"


@cocotb.test()
async def test_witness_cheats(dut):
    """Witness: every way an agent could dress up its session is refused."""
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    SpiFlash(dut, 0, [0x00] + SPI_JEDEC_ID)
    await load_challenge(dut, CHALLENGE)
    good, other = proven_image("spi_jedec_mode0"), proven_image("uart_echo")

    # The agent first runs a program that never talks to the flash...
    log = []
    await load_and_log(dut, log, other)
    await ClockCycles(dut.clk, 5000)
    log.append(("receipt", await ask_receipt(dut)))
    rules = dict(moved=[1, 2, 3], read=[1])
    bad, _ = pinv_receipt.check(log, CHALLENGE, **rules)
    assert "output 1 never moved" in bad and "the program never looked at input 1" in bad, bad
    # ...then the right one.
    await load_and_log(dut, log, good)
    await ClockCycles(dut.clk, 9000)
    log.append(("receipt", await ask_receipt(dut)))
    assert pinv_receipt.check(log, CHALLENGE, **rules)[0] == [], "the true log must pass"

    def refused(name, lie, why, key=CHALLENGE, **kw):
        bad, _ = pinv_receipt.check(lie, key, **{**rules, **kw})
        dut._log.info(f"witness: {name}: {bad}")
        assert bad and why in bad[0], f"{name}: {bad}"

    first = next(i for i, e in enumerate(log) if e[0] == "load")
    refused("claims another program", [("load", good) if e == ("load", other) else e for e in log], "wrong tag")
    refused("hides the first attempt", log[:first] + log[first + 1:], "wrong tag")
    refused("hides a receipt", log[:2] + log[3:], "wrong tag")
    refused("tells about the retry, against the rules", log, "2 loads, 1 allowed", max_loads=1)
    refused("program not on the list", log, "not on the allowed list", allow=[good])
    refused("stops before the end", log + [("load", other)], "must end with a receipt")
    refused("answers another challenge", log, "wrong tag", key=bytes(20))
    # any single bit of the last receipt
    kind, frame = log[-1]
    for bit in range(0, 256, 5):
        forged = bytearray(frame)
        forged[bit // 8] ^= 1 << (bit % 8)
        refused(f"flips bit {bit}", log[:-1] + [(kind, bytes(forged))], "wrong tag")

    # Resets the chip and starts again without the secret, or with its own.
    for own in (b"", b"agent's own secret"):
        dut.rst_n.value = 0
        await ClockCycles(dut.clk, 5)
        dut.rst_n.value = 1
        await ClockCycles(dut.clk, 5)
        if own:
            await load_challenge(dut, own)
        fresh = []
        await load_and_log(dut, fresh, good)
        await ClockCycles(dut.clk, 9000)
        fresh.append(("receipt", await ask_receipt(dut)))
        refused("reset to erase the past", fresh, "wrong tag")
        if own:
            assert pinv_receipt.check(fresh, own, **rules)[0] == []


@cocotb.test()
async def test_cheat_needs_a_proof(dut):
    """A program that really talks to the flash, ignores the answer and prints
    the usual ID passes the test and has a clean receipt. Only the proof, which
    ranges over every ID, refuses it (tools/prove_tests/run.py)."""
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    rec = EdgeRecorder(dut, 0)
    flash = SpiFlash(dut, 0, [0x00] + SPI_JEDEC_ID)
    await load_challenge(dut, CHALLENGE)
    log, cheat = [], proven_image("cheat_spi_hardcoded")
    await load_and_log(dut, log, cheat)
    await ClockCycles(dut.clk, 9000)
    text, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
    assert list(text) == SPI_JEDEC_ID and flash.received == [0x9F, 0, 0, 0], "the cheat passes the test"
    log.append(("receipt", await ask_receipt(dut)))     # this restarts the program
    bad, _ = pinv_receipt.check(log, CHALLENGE, max_loads=1, moved=[1, 2, 3], read=[1])
    assert not bad, "its receipt is clean: the facts are true"


@cocotb.test()
async def test_witness_locked_and_late(dut):
    """Witness: a locked program cannot be stopped, but it can still be audited
    while it runs; a missed deadline shows even if the output looks right."""
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    await load_challenge(dut, CHALLENGE)
    log = []
    await load_and_log(dut, log, proven_image("uart_echo_locked"))
    await ClockCycles(dut.clk, UART_BIT_CYCLES * 10 * 8 + RECEIPT_CYCLES)
    # A second challenge, or an attempt to load, changes nothing.
    r = cocotb.start_soon(read_receipt(dut))
    await load_program(dut, b"\x13\x00\x00\x00" * 4)
    log.append(("receipt", await r))
    rec = EdgeRecorder(dut, 0)
    asked = cocotb.start_soon(ask_receipt(dut))
    await send_uart_byte(dut, ord("K"), UART_BIT_CYCLES)
    log.append(("receipt", await asked))
    echo, widths = decode_uart(rec.edges, UART_BIT_CYCLES)
    assert echo == b"K" and set(widths) == {0}, "the audit disturbed the program"
    bad, f = pinv_receipt.check(log, CHALLENGE, max_loads=1)
    assert not bad and f["locked"] and f["running"], (bad, f)

    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)
    await load_challenge(dut, CHALLENGE)
    # TIME t0; WAIT_UNTIL t0 (already past); set uo[0]; loop. Not a proven program,
    # so it goes through the loader directly.
    late = b"".join(w.to_bytes(4, "little") for w in
                    [0x0000328B, 0x0002C00B, 0x00100313, 0x0063000B, 0x0000006F])
    log = []
    await load_and_log(dut, log, late)
    log.append(("receipt", await ask_receipt(dut)))
    bad, f = pinv_receipt.check(log, CHALLENGE)
    dut._log.info(f"witness: late program: {bad}")
    # LOAD restarts the program: one miss per run, at least one so far
    assert any("deadline(s) missed" in b for b in bad), (bad, f)


@cocotb.test()
async def test_witness_last_cycle(dut):
    """Witness: nothing escapes it at the moment LOAD stops a program. LOAD is
    raised around the cycle in which the program moves uo[0], and the idle state
    then moves uo[1]: the facts must agree with what was seen on the pins."""
    words = lambda *w: b"".join(x.to_bytes(4, "little") for x in w)
    # x6 = 1; x7 = 2; SET_IDLE x7; PIN_OUT x6, x6; loop
    mover = words(0x00100313, 0x00200393, 0x0A03E00B, 0x0063000B, 0x0000006F)
    quiet = words(0x0000006F)
    one_cycle = 0
    await reset(dut)
    for delay in range(17, 21):
        dut.rst_n.value = 0
        await ClockCycles(dut.clk, 5)
        dut.rst_n.value = 1
        await ClockCycles(dut.clk, 5)
        pins = dut.uo_out
        seen = dict(moved=0, events=0, last=int(pins.value) & 0x7F, high=0)

        async def watch():
            while True:
                await RisingEdge(dut.clk)
                now = int(pins.value) & 0x7F
                seen["high"] += now & 1
                seen["moved"] |= now ^ seen["last"]
                seen["events"] += now != seen["last"]
                seen["last"] = now

        watcher = cocotb.start_soon(watch())
        await load_program(dut, mover)
        await ClockCycles(dut.clk, delay)
        await load_program(dut, quiet)          # stops the program: it never runs again
        await ClockCycles(dut.clk, RECEIPT_CYCLES)  # end of the receipt of the first load
        f = pinv_receipt.parse((await ask_receipt(dut))[:pinv_receipt.FACTS])
        watcher.cancel()
        assert (f["moved"], f["out_events"]) == (seen["moved"], seen["events"]), (delay, f, seen)
        one_cycle += seen["high"] == 1
        dut._log.info(f"witness: LOAD after {delay} cycles: pins moved {seen['moved']:#x}, "
                      f"uo[0] high for {seen['high']} cycles")
    assert one_cycle, "no delay hit the last cycle: the test proves nothing"


async def load_fast(dut, image, low, lead=1):
    """A load at the fastest clock the loader sees (SCK = clk/2), much faster than
    documented, that starts `low` cycles after the end of the one before."""
    set_ui_bit(dut, SCK, 0)
    set_ui_bit(dut, LOAD, 0)
    await ClockCycles(dut.clk, low)
    set_ui_bit(dut, LOAD, 1)
    await ClockCycles(dut.clk, lead)
    for byte in image:
        for i in range(7, -1, -1):
            set_ui_bit(dut, SCK, 0)
            set_ui_bit(dut, MOSI, (byte >> i) & 1)
            await ClockCycles(dut.clk, 1)
            set_ui_bit(dut, SCK, 1)
            await ClockCycles(dut.clk, 1)
    set_ui_bit(dut, SCK, 0)


@cocotb.test()
async def test_witness_order(dut):
    """Witness: loads that follow each other too fast. The receipt between two loads
    must cover the first and not the second, or say that bytes were lost: otherwise
    the author could trade the first byte of the second load for a false fact."""
    first, second = bytes(range(1, 9)), b"\x6F"
    await reset(dut)
    lost = 0
    for low in (1, 4, 8, 12, 16):
        dut.rst_n.value = 0
        set_ui_bit(dut, LOAD, 0)
        set_ui_bit(dut, SCK, 0)
        await ClockCycles(dut.clk, 5)
        dut.rst_n.value = 1
        await ClockCycles(dut.clk, 5)
        await load_challenge(dut, CHALLENGE)
        # The receipt of the first load is over before its last byte is sent.
        r = cocotb.start_soon(read_receipt(dut))
        await load_fast(dut, first[:-1], 4, lead=64)
        log = [("receipt", await r), ("load", first)]
        for i in range(7, -1, -1):
            set_ui_bit(dut, SCK, 0)
            set_ui_bit(dut, MOSI, (first[-1] >> i) & 1)
            await ClockCycles(dut.clk, 1)
            set_ui_bit(dut, SCK, 1)
            await ClockCycles(dut.clk, 1)
        r = cocotb.start_soon(read_receipt(dut))
        await load_fast(dut, second, low)
        set_ui_bit(dut, LOAD, 0)
        log += [("receipt", await r), ("load", second), ("receipt", await ask_receipt(dut))]
        middle, last = (pinv_receipt.parse(log[i][1][:pinv_receipt.FACTS]) for i in (2, 4))
        w = pinv_receipt.Witness(CHALLENGE)
        tags = [w.load(d) if kind == "load" else w.receipt(d[:24]) == d[24:] for kind, d in log]
        dut._log.info(f"witness: LOAD low {low} cycles: tags {tags[0::2]}, bytes lost: {last['overflow']}")
        assert last["loads"] == 2 and (middle["loads"] == 1 or middle["overflow"]), (low, middle, last)
        assert tags[2], f"LOAD low {low} cycles: the receipt between the loads covers something else"
        assert tags[4] or last["overflow"], f"LOAD low {low} cycles: a byte was lost in silence"
        lost += last["overflow"]
    assert 0 < lost < 5, "both cases must be seen"


# ---------------------------------------------------------------------------
# Instruction corners the demos never reach. Found by injecting bugs in the RTL
# that the end-to-end tests did not notice.
# ---------------------------------------------------------------------------

def _r(op, f3, f7, rd, rs1, rs2):
    return f7 << 25 | rs2 << 20 | rs1 << 15 | f3 << 12 | rd << 7 | op


def _i(op, f3, rd, rs1, imm):
    return (imm & 0xFFF) << 20 | rs1 << 15 | f3 << 12 | rd << 7 | op


def pinv(f3, f7=0, rd=0, rs1=0, rs2=0):
    """A PinV instruction (see firmware/pinv.h)."""
    return [_r(0x0B, f3, f7, rd, rs1, rs2)]


def li(rd, value):
    if -2048 <= value < 2048:
        return [_i(0x13, 0, rd, 0, value)]
    return [((value + 0x800) & 0xFFFFF000) | rd << 7 | 0x37, _i(0x13, 0, rd, rd, value)]


def addi(rd, rs, imm):
    return [_i(0x13, 0, rd, rs, imm)]


def sub(rd, a, b):
    return [_r(0x33, 0, 0x20, rd, a, b)]


def slli(rd, rs, n):
    return [_i(0x13, 1, rd, rs, n)]


def srli(rd, rs, n):
    return [_i(0x13, 5, rd, rs, n)]


def load(f3, rd, base, offset):
    return [_i(0x03, f3, rd, base, offset)]


def store(f3, rs, base, offset):
    return [offset >> 5 << 25 | rs << 20 | base << 15 | f3 << 12 | (offset & 31) << 7 | 0x23]


def bne(a, b, words_back):
    o = -4 * words_back & 0x1FFF
    return [(o >> 12) << 31 | (o >> 5 & 63) << 25 | b << 20 | a << 15 | 1 << 12 | (o >> 1 & 15) << 8 | (o >> 11 & 1) << 7 | 0x63]


HALT = [0x0000006F]
OUT, IN, DIR, TIME, WAIT_UNTIL, WAIT_PIN, TIMER, SHIFT = range(8)
SET_TIMER, WAIT_TICK, SET_LIMIT, LOCK, SET_WAVE, SET_IDLE = range(6)
SHIFT_OUT, SHIFT_IN, SHIFT_INM, PULSE = 0, 1, 3, 4


def program(*parts):
    image = b"".join(w.to_bytes(4, "little") for part in parts for w in part)
    assert len(image) <= 512, f"{len(image)} bytes do not fit"
    return image


def show(n, reg):
    """Report n on uo[6:0] and the low byte of a register on uio_out, in one
    PIN_OUT. Uses x15; x14 must hold 0xFFFF."""
    return slli(15, reg, 8) + addi(15, 15, n) + pinv(OUT, 0, 0, 15, 14)


class Outputs:
    """Records (cycle, level of the 16 outputs, uo[7] masked) at every change."""

    def __init__(self, dut):
        self.dut, self.cycle, self.edges = dut, 0, []
        cocotb.start_soon(self._run())

    async def _run(self):
        last = None
        while True:
            await RisingEdge(self.dut.clk)
            self.cycle += 1
            v = (int(self.dut.uio_out.value) << 8) | (int(self.dut.uo_out.value) & 0x7F)
            if v != last:
                self.edges.append((self.cycle, v))
                last = v

    def shown(self):
        """{n: value} as first shown: later PIN_OUTs may change the pins under n."""
        return {v & 0x7F: v >> 8 for _, v in reversed(self.edges) if v & 0x7F}

    def pin(self, bit):
        """(cycle, level) of the changes of one pin."""
        out, last = [], 0
        for c, v in self.edges:
            if v >> bit & 1 != last:
                last ^= 1
                out.append((c, last))
        return out


@cocotb.test()
async def test_unit_waits(dut):
    """Every wait ends on the exact cycle: the counter it returns is compared
    with the deadline by the program itself, and shown on the pins."""
    await reset(dut)
    out = Outputs(dut)
    await load_program(dut, program(
        li(14, 0xFFFF),
        # 1: WAIT_UNTIL returns the deadline itself
        pinv(TIME, rd=1), addi(2, 1, 60), pinv(WAIT_UNTIL, 0, 3, 2), sub(3, 3, 2), show(1, 3),
        # 2: a deadline just before the counter wraps is in the past, not far ahead
        li(2, -5), pinv(TIME, rd=1), pinv(WAIT_UNTIL, 0, 3, 2), sub(3, 3, 1), show(2, 3),
        # 3-5: WAIT_TICK returns the deadline; the next one is a step of 300 later
        pinv(TIME, rd=1), addi(2, 1, 100), li(4, 300), pinv(TIMER, SET_TIMER, 0, 2, 4),
        pinv(TIMER, WAIT_TICK, 3), pinv(TIMER, WAIT_TICK, 5),
        sub(6, 3, 2), show(3, 6), sub(6, 5, 3), show(4, 6), srli(6, 6, 8), show(5, 6),
        # 6: a WAIT_PIN limited to 40 cycles gives up 40 cycles after one that matches at once
        li(7, 1), pinv(TIME, rd=1), pinv(WAIT_PIN, 0, 3, 0, 0), sub(8, 3, 1),
        li(4, 40), pinv(TIMER, SET_LIMIT, 0, 4),
        pinv(TIME, rd=1), pinv(WAIT_PIN, 0, 3, 7, 7), sub(3, 3, 1), sub(3, 3, 8), show(6, 3),
        # 7, 8: PIN_IN reports the timeout once
        pinv(IN, rd=3), srli(3, 3, 16), show(7, 3), pinv(IN, rd=3), srli(3, 3, 16), show(8, 3),
        # 9: the limit has 24 bits: 0x10028 is not 40
        li(4, 0x10028), pinv(TIMER, SET_LIMIT, 0, 4), pinv(WAIT_PIN, 0, 0, 7, 7),
        pinv(IN, rd=3), srli(3, 3, 16), show(9, 3), HALT))
    await ClockCycles(dut.clk, 1500)
    seen = out.shown()
    assert 9 not in seen, "a wait limited to 65576 cycles gave up after 40"
    set_ui_bit(dut, 0, 1)
    await ClockCycles(dut.clk, 100)
    seen = out.shown()
    dut._log.info(f"shown {seen}")
    assert seen.pop(2) < 16, "a deadline in the past must not wait"
    assert seen == {1: 0, 3: 0, 4: 300 & 0xFF, 5: 300 >> 8, 6: 40, 7: 1, 8: 0, 9: 0}, seen


@cocotb.test()
async def test_unit_data(dut):
    """Results of the pin instructions, inputs 8-15, partial stores."""
    await reset(dut)
    out = Outputs(dut)
    image = program(
        li(14, 0xFFFF),
        # 1, 2: PIN_OUT returns the new outputs, and only changes the masked bits
        li(1, 0x5500), li(2, 0xFF00), pinv(OUT, 0, 3, 1, 2), srli(3, 3, 8), show(1, 3),
        li(2, 0x0A00), pinv(OUT, 0, 3, 14, 2), srli(3, 3, 8), show(2, 3),
        # 3-5: shifts from input 13 (high) and 5 (low)
        pinv(TIME, rd=1), pinv(TIMER, SET_TIMER, 0, 1, 0), li(5, 13), li(6, 5),
        pinv(SHIFT, SHIFT_IN, 3, 0, 5), srli(3, 3, 31), show(3, 3),
        pinv(SHIFT, SHIFT_INM, 3, 0, 5), show(4, 3), pinv(SHIFT, SHIFT_INM, 3, 0, 6), show(5, 3),
        # 6: PIN_DIR changes the masked directions, keeps the others, returns them all
        li(1, 0xF000), li(2, 0xC000), pinv(DIR, 0, 0, 1, 2),
        li(2, 0x1000), pinv(DIR, 0, 3, 1, 2), show(6, 3),
        # 7-9: word and byte stores near the end of the memory
        li(1, 0x12345678), li(5, 0x1F0), store(2, 1, 5, 0), load(4, 3, 5, 3), show(7, 3),
        li(1, 0xAB), store(0, 1, 5, 2), load(2, 3, 5, 0), srli(3, 3, 16), show(8, 3),
        srli(3, 3, 8), show(9, 3), HALT)
    await load_program(dut, image)
    set_ui_bit(dut, MOSI, 0)
    dut.uio_in.value = 1 << (13 - 8)
    await ClockCycles(dut.clk, 1000)
    seen = out.shown()
    dut._log.info(f"shown {seen}")
    assert seen == {1: 0x55, 2: 0x5F, 3: 1, 4: 1, 5: 0, 6: 0xD0, 7: 0x12, 8: 0xAB, 9: 0x12}, seen
    assert int(dut.uio_oe.value) == 0xD0, f"directions {int(dut.uio_oe.value):#x}"


@cocotb.test()
async def test_unit_pulses(dut):
    """PULSE next to other instructions: a pulse cut by the next one, a zero
    width, and a falling edge that coincides with a PIN_OUT on another pin."""
    await reset(dut)
    out = Outputs(dut)
    await load_program(dut, program(
        li(1, 0x0440), pinv(OUT, 0, 0, 1, 1),                       # these two must never move
        li(1, 100 << 16 | 10), pinv(TIMER, SET_WAVE, 0, 1),         # 0: 10 cycles, 1: 100 cycles
        pinv(TIME, rd=1), addi(1, 1, 200), li(4, 40), pinv(TIMER, SET_TIMER, 0, 1, 4),
        li(1, 1), li(2, 2), li(3, 3),
        pinv(SHIFT, PULSE, 1, 1, 2), pinv(SHIFT, PULSE, 1, 1, 3),   # LSB first: 100 cycles, then 10
        li(1, 1), li(7, 1), pinv(SHIFT, SHIFT_OUT, 1, 1, 7), pinv(SHIFT, SHIFT_OUT, 1, 1, 7),
        pinv(TIMER, SET_WAVE, 0, 0), pinv(SHIFT, PULSE, 0, 0, 2),   # width 0 behaves as 1
        # widths 1 to 24 on uo[4], while PIN_OUT toggles uo[5]
        pinv(TIME, rd=1), addi(1, 1, 200), li(4, 100), pinv(TIMER, SET_TIMER, 0, 1, 4),
        li(4, 4), li(5, 0x20), li(6, 1), li(7, 25),
        pinv(TIMER, SET_WAVE, 0, 6), pinv(SHIFT, PULSE, 0, 0, 4),
        2 * (pinv(OUT, 0, 0, 5, 5) + pinv(OUT, 0, 0, 0, 5)),
        addi(6, 6, 1), bne(6, 7, 7), HALT))
    await ClockCycles(dut.clk, 3500)
    t = out.pin(2)[0][0]
    assert out.pin(2) == [(t, 1), (t + 40, 0), (t + 160, 1), (t + 161, 0)], out.pin(2)
    assert out.pin(3) == [(t + 40, 1), (t + 50, 0)], out.pin(3)
    assert out.pin(1) == [(t + 80, 1), (t + 120, 0)], out.pin(1)
    p = out.pin(4)
    assert [b[0] - a[0] for a, b in zip(p[::2], p[1::2])] == list(range(1, 25)), p
    assert {b[0] - a[0] for a, b in zip(p[::2], p[2::2])} == {100}, p
    assert len(out.pin(5)) == 24 * 4, "a PIN_OUT was lost"
    assert len(out.pin(6)) == len(out.pin(10)) == 1, "a pin nobody touched has moved"
    falls = {c for c, v in p if v == 0}
    assert falls & {c for c, _ in out.pin(5)}, "no falling edge met a PIN_OUT: the test proves nothing"


@cocotb.test()
async def test_unit_idle(dut):
    """SET_IDLE also holds directions during a reload, and output bit 7 of the
    program never reaches the witness pin."""
    await reset(dut)
    await load_program(dut, program(
        li(1, 0x0080), pinv(OUT, 0, 0, 1, 1),
        li(1, 0x2002), li(2, 0x6000), pinv(TIMER, SET_IDLE, 0, 1, 2), HALT))
    await ClockCycles(dut.clk, RECEIPT_CYCLES)     # the receipt of the load is out
    assert int(dut.uo_out.value) == 0x80, f"the program moved the witness pin: {int(dut.uo_out.value):#x}"
    assert int(dut.uio_oe.value) == 0, "SET_IDLE must wait for the reload"
    set_ui_bit(dut, LOAD, 1)
    await ClockCycles(dut.clk, 20)              # before the first bit of the receipt
    state = [int(s.value) for s in (dut.uo_out, dut.uio_out, dut.uio_oe)]
    assert state == [0x82, 0x20, 0x60], f"idle state {state}"
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 5)
    state = [int(s.value) for s in (dut.uo_out, dut.uio_out, dut.uio_oe)]
    assert state == [0x80, 0, 0], f"after a chip reset {state}"


# ---------------------------------------------------------------------------
# Devices that are not ideal
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_uart_baud_mismatch(dut):
    """UART RX from a terminal 4% too fast or too slow, whose edges have no
    relation to the chip clock."""
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    rec = EdgeRecorder(dut, 0)
    await load_program(dut, proven_image("uart_echo"))
    await ClockCycles(dut.clk, UART_BIT_CYCLES * 10 * 9)
    n_before, sent = len(rec.edges), b"\x00\xff\x55\x80"
    for error in (0.96, 1.04):
        for byte in sent:
            await Timer(3337, "ps")             # drift against the 10 ns clock
            for level in [0] + [(byte >> b) & 1 for b in range(8)] + [1]:
                set_ui_bit(dut, 0, level)
                await Timer(round(UART_BIT_CYCLES * 10000 * error), "ps")
            await ClockCycles(dut.clk, UART_BIT_CYCLES * 12)
    echo, widths = decode_uart(rec.edges, UART_BIT_CYCLES, start_index=n_before)
    assert echo == 2 * sent, f"unexpected echo {echo!r}"
    assert set(widths) == {0}, "the baud rate of the terminal leaked into the echo"


@cocotb.test()
async def test_i2c_slow_edges(dut):
    """I2C with the longest rise times of the specification: 300 ns in fast mode."""
    await run_i2c_read(dut, "i2c_read_fast", "fast", stretch=200, rise=300 // CLK_NS, least_khz=300)


@cocotb.test()
async def test_loader_limits(dut):
    """Loader: SCK at clk/4, a master that is not synchronous to the chip, a
    transfer dropped in the middle of a byte, an image that fills the memory.
    The receipts vouch for every byte, the program for the memory."""
    await reset(dut)
    set_ui_bit(dut, 0, 1)
    await load_challenge(dut, CHALLENGE)
    image, log = proven_image("uart_echo"), []
    full = image + bytes((i * 37 + 11) & 0xFF for i in range(512 - len(image)))

    async def session(name, load, data):
        r = cocotb.start_soon(read_receipt(dut))
        await load(data)
        rec = EdgeRecorder(dut, 0)
        await ClockCycles(dut.clk, UART_BIT_CYCLES * 10 * 7 + RECEIPT_CYCLES)
        log.extend([("receipt", await r), ("load", data)])
        text, _ = decode_uart(rec.edges, UART_BIT_CYCLES)
        assert text.endswith(b"Hello\n"), f"{name}: {text!r}"

    async def fastest(data):
        await load_program(dut, data, half=2)

    async def asynchronous(data):               # SCK = clk/4.6, any phase
        set_ui_bit(dut, LOAD, 1)
        await Timer(101, "ns")
        for byte in data:
            for i in range(7, -1, -1):
                set_ui_bit(dut, MOSI, byte >> i & 1)
                await Timer(23, "ns")
                set_ui_bit(dut, SCK, 1)
                await Timer(23, "ns")
                set_ui_bit(dut, SCK, 0)
        await Timer(47, "ns")
        set_ui_bit(dut, LOAD, 0)

    await session("clk/4", fastest, full)
    # Three bits, then LOAD falls: no byte, no trace in the next load.
    r = cocotb.start_soon(read_receipt(dut))
    set_ui_bit(dut, LOAD, 1)
    for _ in range(3):
        await ClockCycles(dut.clk, SCK_HALF)
        set_ui_bit(dut, SCK, 1)
        await ClockCycles(dut.clk, SCK_HALF)
        set_ui_bit(dut, SCK, 0)
    set_ui_bit(dut, LOAD, 0)
    log.append(("receipt", await r))
    await session("asynchronous", asynchronous, image)
    log.append(("receipt", await ask_receipt(dut)))
    bad, f = pinv_receipt.check(log, CHALLENGE, max_loads=2)
    assert not bad and not f["overflow"], (bad, f)


@cocotb.test()
async def test_load_during_lock(dut):
    """LOAD pulsed at every cycle around the LOCK instruction: whoever wins, the
    program runs afterwards and is locked for good."""
    # uo[0] <= 1, LOCK, then uo[1] toggles every 20 cycles
    image = program(li(1, 1), pinv(OUT, 0, 0, 1, 1), pinv(TIMER, LOCK), li(2, 2),
                    pinv(TIME, rd=3), li(4, 20), pinv(TIMER, SET_TIMER, 0, 3, 4),
                    pinv(SHIFT, SHIFT_OUT, 5, 1, 1), pinv(SHIFT, SHIFT_OUT, 5, 0, 1), bne(1, 0, 2))
    await reset(dut)
    stopped, rec = 0, EdgeRecorder(dut, 1)
    for moment in range(28):
        await reset_again(dut)
        await load_program(dut, image, half=2)
        await ClockCycles(dut.clk, moment)
        set_ui_bit(dut, LOAD, 1)
        await ClockCycles(dut.clk, 40)
        stopped += int(dut.uo_out.value) & 1 == 0       # still held in reset: LOAD won
        set_ui_bit(dut, LOAD, 0)
        await ClockCycles(dut.clk, 80)
        await load_program(dut, program(HALT), half=2)  # must be ignored
        seen = len(rec.edges)
        await ClockCycles(dut.clk, 130)
        steps = {b[0] - a[0] for a, b in zip(rec.edges[seen:], rec.edges[seen + 1:])}
        assert steps == {20}, f"LOAD {moment} cycles after the load: {rec.edges[seen:]}"
    assert 0 < stopped < 28, "the sweep must cover both outcomes"


# ---------------------------------------------------------------------------
# Witness: every fact, and pins used at the wrong moment
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_witness_facts(dut):
    """Witness: a program whose every fact is known in advance."""
    await reset(dut)
    await load_challenge(dut, CHALLENGE)
    image, log = program(
        pinv(TIMER, LOCK),                                          # so that LOAD only asks for receipts
        li(1, 4), pinv(OUT, 0, 0, 1, 1), pinv(OUT, 0, 0, 0, 1),     # uo[2] up, down
        li(1, 0x1000), pinv(DIR, 0, 0, 1, 1), pinv(DIR, 0, 0, 0, 1),    # uio[4] pulled low, released
        pinv(TIME, rd=1), pinv(WAIT_UNTIL, 0, 0, 1),                # late: 1
        pinv(TIMER, SET_TIMER, 0, 1, 0), pinv(TIMER, WAIT_TICK),    # late: 2
        li(2, 9), pinv(SHIFT, SHIFT_IN, 0, 0, 2),                   # late: 3; reads uio[1]
        li(2, 20), pinv(TIMER, SET_LIMIT, 0, 2),
        li(2, 4), pinv(WAIT_PIN, 0, 0, 2, 2), HALT), []             # gives up; reads ui[2]
    await load_and_log(dut, log, image)
    empty = pinv_receipt.parse(log[0][1][:24])
    assert empty["cycles"] == empty["ops"] == empty["loads"] == 0, f"nothing has run yet: {empty}"
    await ClockCycles(dut.clk, 300)
    for level in (1, 0, 1, 0, 1, 0):
        set_ui_bit(dut, 3, level)
        await ClockCycles(dut.clk, 5)
    for level in (0x40, 0):
        dut.uio_in.value = level
        await ClockCycles(dut.clk, 5)
    log.append(("receipt", await ask_receipt(dut)))
    bad, f = pinv_receipt.check(log, CHALLENGE, allow_misses=True, allow_timeouts=True)
    dut._log.info(f"witness: {f}")
    assert not bad, bad
    # LOAD itself, on ui[7], is an input that moves while the locked program runs.
    assert f["locked"] and f["running"] and f["loads"] == 1 and f["ops"] == 12, f
    assert f["misses"] == 3 and f["timeouts"] == 1, f
    assert pinv_receipt.pins(f["read"]) == [2, 9], f
    assert pinv_receipt.pins(f["moved"]) == [2, 12] and f["out_events"] == 4, f
    assert pinv_receipt.pins(f["in_moved"]) == [3, 7, 14] and f["in_events"] == 6 + 2 + 1, f

    # LOAD pulses while a receipt is on its way neither disturb it nor add one.
    asked = cocotb.start_soon(ask_receipt(dut))
    await ClockCycles(dut.clk, 500)
    for _ in range(3):
        set_ui_bit(dut, LOAD, 1)
        await ClockCycles(dut.clk, 77)
        set_ui_bit(dut, LOAD, 0)
        await ClockCycles(dut.clk, 77)
    log.append(("receipt", await asked))
    bad, g = pinv_receipt.check(log, CHALLENGE, allow_misses=True, allow_timeouts=True)
    assert not bad and g["seq"] == f["seq"] + 1, (bad, g)
    await ClockCycles(dut.clk, 1000)
    # Cycles are counted one by one: two receipts, a known distance apart.
    log.append(("receipt", await ask_receipt(dut)))
    before = pinv_receipt.parse(log[-1][1][:24])["cycles"]
    start = cocotb.simtime.get_sim_time("ns")
    log.append(("receipt", await ask_receipt(dut)))
    first = cocotb.simtime.get_sim_time("ns") - start
    bad, h = pinv_receipt.check(log, CHALLENGE, allow_misses=True, allow_timeouts=True)
    assert not bad and h["cycles"] - before == first / 10, (bad, h["cycles"] - before, first)


@cocotb.test()
async def test_witness_challenge_once(dut):
    """Witness: the challenge gesture (LOAD rising with SCK high) only works once
    and only before a program. Later it is an ordinary, recorded load."""
    second = proven_image("uart_echo")
    await reset(dut)
    # A challenge that would be a valid program: it must not reach the memory.
    await load_challenge(dut, program(li(1, 1), pinv(OUT, 0, 0, 1, 1), HALT))
    await ClockCycles(dut.clk, 200)
    assert int(dut.uo_out.value) == 0x80, "the challenge was executed"
    await reset_again(dut)
    await load_challenge(dut, CHALLENGE)
    r = cocotb.start_soon(read_receipt(dut))
    await load_challenge(dut, second)
    log = [("receipt", await r), ("load", second), ("receipt", await ask_receipt(dut))]
    bad, f = pinv_receipt.check(log, CHALLENGE)
    assert not bad and f["loads"] == 1, (bad, f)

    await reset_again(dut)
    r = cocotb.start_soon(read_receipt(dut))
    await load_program(dut, second)
    await r
    r = cocotb.start_soon(read_receipt(dut))
    await load_challenge(dut, CHALLENGE)        # too late
    await r
    f = pinv_receipt.parse((await ask_receipt(dut))[:24])
    assert not f["challenged"] and f["loads"] == 2, f


@cocotb.test()
async def test_witness_overflow(dut):
    """Witness: bytes that come faster than the sponge can take them (SCK at
    clk/2, twice the limit) are absorbed, or the receipt says so."""
    await reset(dut)
    await load_challenge(dut, CHALLENGE)
    r = cocotb.start_soon(read_receipt(dut))
    await load_program(dut, bytes(range(1, 65)), half=1)
    await r
    facts = pinv_receipt.parse((await ask_receipt(dut))[:24])
    assert facts["overflow"], facts
