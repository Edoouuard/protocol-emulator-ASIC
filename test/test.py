# SPDX-FileCopyrightText: © 2026 Edouard Guillermain
# SPDX-License-Identifier: Apache-2.0
#
# End-to-end tests for PinV: load a RISC-V program through the SPI loader,
# run it, and check the protocol it produces on the pins, cycle by cycle.

import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge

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
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)


async def load_program(dut, image: bytes):
    """Shift the program in through the loader (SPI mode 0, MSB first)."""
    set_ui_bit(dut, LOAD, 1)
    await ClockCycles(dut.clk, 8)
    for byte in image:
        for i in range(7, -1, -1):
            set_ui_bit(dut, MOSI, (byte >> i) & 1)
            await ClockCycles(dut.clk, SCK_HALF)
            set_ui_bit(dut, SCK, 1)
            await ClockCycles(dut.clk, SCK_HALF)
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

    def check(self, mode):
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
        assert khz >= 0.95 * spec["khz"], f"SCL only reaches {khz:.1f} kHz"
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


async def run_i2c_read(dut, image, mode, stretch):
    await reset(dut)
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
    worst, khz = bus.check(mode)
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
