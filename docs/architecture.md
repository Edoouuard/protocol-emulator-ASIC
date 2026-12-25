# PinV architecture (v0.2)

> Status: full Tiny Tapeout flow passes at 40 MHz on IHP SG13CMOS5L (GDS, precheck, gate-level tests).

## Idea in one sentence

A small open-source RISC-V core with a few **pin and deadline instructions**, so any serial protocol can be written as an ordinary program — and built with the standard RISC-V GNU toolchain, without a custom assembler.

## Building blocks

| Block | Source | Role |
|---|---|---|
| Core | [PicoRV32](https://github.com/YosysHQ/picorv32) (ISC license), unmodified, commit `ef203c2` | RV32EC: 16 registers, compressed instructions |
| Pin/timing unit | `src/pinv_io.v` | Custom instructions through PicoRV32's co-processor interface (PCPI) |
| Memory | `src/project.v` | 512 bytes of program + data, single-cycle, byte-writable |
| Witness | `src/pinv_witness.v` | Flight recorder: signs what was loaded and what happened, out of reach of the program. See [witness.md](witness.md) |
| Loader | `src/pinv_loader.v` | Write-only SPI slave; the demo board's RP2350 loads the program |

PicoRV32 configuration: RV32E (`ENABLE_REGS_16_31=0`), compressed ISA on, counters off, single-port register file, PCPI on, illegal-instruction and misalignment traps off (area).

Reusing a mature, widely used core means verification effort goes into the part that is new — the pin unit, the loader and the protocol programs.

## Pin and timing instructions

R-type, opcode custom-0 (`0x0B`), selected by funct3. Emitted with `.insn` through the macros in `firmware/pinv.h`.

| funct3 | Instruction | Effect |
|---|---|---|
| 0 | `PIN_OUT rd, val, mask` | out ← (out & ~mask) \| (val & mask); rd ← new out |
| 1 | `PIN_IN rd` | rd ← {uio_in, ui_in} (synchronised) |
| 2 | `PIN_DIR rd, val, mask` | uio_oe ← (oe & ~mask) \| (val & mask), bits 15:8 |
| 3 | `TIME rd` | rd ← free-running cycle counter |
| 4 | `WAIT_UNTIL rd, deadline` | stall until counter reaches deadline; rd ← counter |
| 5 | `WAIT_PIN rd, mask, level` | stall until (pins & mask) == (level & mask); rd ← counter (timestamp) |

Timer and fused shift instructions (funct3 = 6 and 7, variant in funct7). The unit keeps an internal deadline and step, so a periodic signal costs one instruction per bit:

| funct3/funct7 | Instruction | Effect |
|---|---|---|
| 6/0 | `SET_TIMER start, step` | deadline ← start; step ← step[15:0] |
| 6/1 | `WAIT_TICK rd` | stall until the deadline; deadline += step; rd ← counter |
| 7/0 | `SHIFT_OUT rd, data, idx` | at the deadline, output pin idx ← data[0]; rd ← data >> 1; deadline += step |
| 7/2 | `SHIFT_OUTM rd, data, idx` | same, MSB first: pin ← data[31]; rd ← data << 1 |
| 7/1 | `SHIFT_IN rd, data, idx` | at the deadline, rd ← {pin idx, data[31:1]}; deadline += step |
| 7/3 | `SHIFT_INM rd, data, idx` | same, MSB first: rd ← {data[30:0], pin idx} |
| 6/2 | `SET_LIMIT cycles` | a `WAIT_PIN` gives up after `cycles` cycles (24 bits; 0 = wait forever, the reset value) |
| 6/3 | `LOCK` | lock the program: the LOAD pin is ignored until the chip is reset |
| 6/4 | `SET_WAVE widths` | pulse widths for `PULSE`: t0 ← widths[15:0], t1 ← widths[31:16] |
| 6/5 | `SET_IDLE out, oe` | idle state: outputs ← out[15:0] and directions ← oe[15:8] whenever the core is held in reset (program reload); cleared only by a chip reset |
| 7/4 | `PULSE rd, data, idx` | at the deadline, pin idx ← 1; the unit drives it back to 0 by itself after t = data[0] ? t1 : t0 cycles; rd ← data >> 1; deadline += step |
| 7/6 | `PULSEM rd, data, idx` | same, MSB first: t from data[31]; rd ← data << 1 |

`PULSE` is a waveform serializer. Both edges of a bit are placed by the hardware: the rising edge at the deadline, the falling edge exactly t cycles later, whatever the core does in between. One instruction per bit is enough for pulse-width codes (WS2812 LEDs, 1-Wire-like lines, IR remotes). One pulse is in flight at a time: a new `PULSE` first ends the previous one.

`PIN_IN` returns `{15'b0, timed_out, pins}`: `timed_out` (bit 16, `PIN_TIMED_OUT` in `pinv.h`) is set when a `WAIT_PIN` gave up and cleared when `PIN_IN` reads it.

`uo_out[7]` belongs to the witness: programs can write output bit 7, but it does not reach a pin.

Bit map: outputs [7:0] = `uo_out`, [15:8] = `uio_out`; inputs [7:0] = `ui_in`, [15:8] = `uio_in`.

## Timing model: deadline-anchored I/O

PicoRV32 is a multi-cycle core: instructions take several cycles, and shifts take a number of cycles that depends on the shift amount. PinV does not try to make every instruction take a fixed time. Instead, every timing-critical edge is anchored on an **absolute deadline** of the cycle counter:

```
WAIT_UNTIL(zero, t)     # release exactly one cycle after counter == t
PIN_OUT(zero, bit, m)   # pin changes a fixed number of cycles later
t += BIT_CYCLES         # next deadline, computed from the previous one
```

The edge lands at a fixed offset from the deadline whatever the code in between did, as long as it finished before the deadline. Errors never accumulate, because each deadline is derived from the previous deadline, not from "now". `WAIT_PIN` returns the time of the input edge, so receivers can sample in the middle of each bit by adding offsets to that timestamp.

Measured in simulation (UART demo): every TX edge falls exactly on a multiple of the bit period. With the fused `SHIFT_OUT`/`SHIFT_IN` instructions, the timing checker proves the demo for any bit period of at least 18 cycles (about 2.2 Mbaud at 40 MHz), against 44 cycles with separate wait, output and shift instructions.

## Proven timing: pinv_check

A deadline-anchored program is only correct if the code between an anchor and the next `WAIT_UNTIL` always finishes before the deadline. Tests can show that it did on the paths they ran. `tools/pinv_check.py` proves that it does on every path, before the program is loaded:

1. **Control flow.** It rebuilds the control-flow graph of the code reachable from address 0. A return is accepted only as `jalr x0, 0(rs)` inside a function that every caller enters with `jal rs`, and whose body never writes rs. Any other indirect jump, a jump to an address that is not an instruction, and code that runs off the end of the program are refused.
2. **Deadlines, from the code.** An abstract interpretation of the registers computes each deadline as "anchor time + constant" on every path. `TIME`, `WAIT_UNTIL` and `WAIT_PIN` return the counter at the cycle they decide, and a met deadline is the next anchor, so this is exact. When a deadline can take several values (the first bit of `uart_rx` is 1.5 periods away, the next ones 1 period), the smallest is used. A deadline that is not anchor + constants is refused. `PINV_BUDGET(cycles)` is only an assertion: the program is refused if the real deadline is shorter.
3. **Worst case.** For every anchor it explores every path to each deadline reachable without another anchor, and computes the worst-case cycle count with a cost model of PinV's PicoRV32 calibrated on the RTL (`tools/timing/`). A loop without a bound between an anchor and a deadline is refused.
4. **Coverage.** A deadline reachable from the start without any anchor is refused. The report gives the deadlines found, analysed and not covered. `PROVEN` is printed only when at least one deadline was analysed and nothing was refused; a program without deadlines gets `NO DEADLINE`.
5. **The loaded image.** It proves the exact bytes the loader writes, refuses any store that could overwrite the code (including through the 512-byte address alias), and writes a certificate with the image's SHA-256. The tests load nothing without a matching certificate.

The firmware build runs it on every program: if a deadline can be missed, no binary is produced. CI does the same.

`tools/check_tests/` holds programs built to fool a checker: a computed jump into slow code, a return with an offset, a clobbered return register, a wrong link register, code that runs off the end, a budget that lies, a deadline loaded from memory, a timer started without an anchor, a store that overwrites the code, a program with no deadline, a deadline that wraps around the 32-bit counter, a register that the chip does not have. Each must be refused (or reported as making no claim). The first version of the checker accepted nine of the first ten. The last two come from a later review, and were accepted until then. The current one refuses all of them. `tools/timing/fuzz_deadline.py` looks for more: random programs with proven timing must not miss a deadline on the RTL.

What it found on the demos: the SPI demo asked for 48-cycle half periods, but one path through the bit loop takes 77 cycles. SPI is clocked by the master, so the tests still passed, at a slower SCK than requested. That driver has since been rewritten around `SHIFT_OUTM`: its slowest segment is one instruction, 6 cycles.

The limits quoted in this document are tested: CI proves each demo at its limit and checks that one step below is refused (`tools/check_tests/run.py`).

Validation on the RTL: at the smallest budget the checker proves for the UART, SPI and I2C demos (first versions), the simulation shows no missed deadline; one cycle less, it shows a miss. On 600 random programs (`tools/timing/fuzz_cost.py`), the processor never took more cycles than predicted, and straight-line code without a register shift is predicted exactly. Details in `tools/timing/README.md`.

Scope and assumptions: the cost model holds for PinV's configuration (single-cycle memory, no interrupts) and is validated on the RTL, not proven; `WAIT_PIN` waits for an input and has no deadline; indirect calls, computed jumps and stack-saved return addresses are refused, which is stricter than needed but sound.

## Formal proof of the hardware

`pinv_check` assumes the hardware keeps its contract (for instance, that `WAIT_UNTIL` releases the core exactly at the deadline). That contract is proven with SymbiYosys and Yices (`formal/`, `make -C formal`), by k-induction, for every reachable state and every input sequence:

| Module | Proven |
|---|---|
| `pinv_io` | internal deadline advances by exactly one step at each `WAIT_TICK`/`SHIFT_*`, is set only by `SET_TIMER`, never drifts; `SHIFT_OUT` drives exactly the selected pin with the outgoing bit; shift results move exactly one bit and sample the selected pin; counter advances by exactly 1 per cycle; exactly one answer per instruction; every instruction completes in the cycle right after its condition holds; **zero jitter**: a `WAIT_UNTIL`, `WAIT_TICK` or `SHIFT_*` whose deadline is in the future releases when the counter equals the deadline; `WAIT_*`/`TIME` return the release cycle; `PIN_OUT` changes exactly the masked bits one cycle later, and nothing else changes the outputs except the falling edge of a pulse; only `PIN_DIR` changes directions; **exact pulse width**: a `PULSE` raises the selected pin and ends exactly t cycles later, with t chosen by the data bit, and its falling edge is never lost whatever instruction runs meanwhile; the widths change only by `SET_WAVE`; reset state: the idle state during a reload, all zero after a chip reset; the idle state is set only by `SET_IDLE` and survives reloads |
| `pinv_io` (bounded group) | a `WAIT_PIN` with a limit never waits longer than it; without a limit it only ends on a match; the limit changes only by `SET_LIMIT`; `timed_out` is set exactly when a wait gives up, reported and cleared by `PIN_IN`; `LOCK` raises the lock request for exactly one cycle |
| `pinv_io` × 2 (non-interference) | same instructions and timing operands, arbitrary different data: identical timing state and answer cycles forever |
| `pinv_loader` | writes only in load mode after the 8th SCK edge; each load starts at address 0; addresses advance by exactly one per byte; the written byte is the one shifted in |
| `pinv_witness` | facts are never lowered or erased; every miss, timeout, pin read and output movement is recorded, and every input movement while a program runs; the challenge is taken once, before any program; every loaded byte is absorbed or the overflow flag is raised; every rise of LOAD is answered |
| top level | the challenge never reaches the memory; the program cannot drive the witness pin; the core never runs before a program has been loaded; a lock can only come from a running program; the loader never writes memory while the core runs; the core is held in reset while LOAD is high and released when it falls; once locked, stays locked until reset, LOAD has no effect (no loader write, core never stopped) |

The PicoRV32 side of the PCPI handshake is modelled by assumptions (operands stable while waiting, request kept while told to wait, dropped after the answer). For the top level, PicoRV32 and the pin/timing unit are replaced by stand-ins with completely free outputs (`formal/picorv32_free.v`, `formal/pinv_io_free.v`), which over-approximate any behaviour of both; the unit is proven on its own.

Covers show that the key situations are reachable (no vacuous proof). Mutation check: fifteen injected bugs — a pulse that falls one cycle early, a countdown that skips, swapped widths, a pulse in flight that is never ended, an idle state ignored on reload — plus ten earlier ones — the six below plus a limit that is ignored, a wait that gives up one cycle too late, a deadline that depends on the data bit, and a bypassed lock — each make the proof fail with a concrete counterexample. The first six: (release one cycle early, ignore the `PIN_OUT` mask, answer twice, a `SHIFT` that does not advance the deadline, `SHIFT_OUT` on the wrong pin, a tick released one cycle early) each make the proof fail on the expected property, with a concrete counterexample from bounded model checking.

Together: the formal proof establishes the hardware timing contract; `pinv_check` proves each program respects it.

## Security properties

| Threat | Mechanism | Guarantee |
|---|---|---|
| A device holds a line forever (denial of service) | `SET_LIMIT` bounds `WAIT_PIN`; sticky `timed_out` flag | **proven**: a limited `WAIT_PIN` never waits longer than its limit, whatever the pins do; without a limit it only ends on a match. Tested: the I2C demo reports `#` when SCL is held low forever |
| Replacing or halting the program from outside | `LOCK`; LOAD ignored until reset | **proven** at top level (any core behaviour, any pin sequence): once locked, the loader never writes and the core is never held in reset; unlocked only by reset. Tested |
| Code injection while running | loader writes only while the core is held in reset | **proven** |
| Rogue commands on a bus PinV guards | `spi_firewall.S`: allowlist of SPI flash opcodes | **proven** for any host behaviour ([proof.md](proof.md)): only five read commands can reach the flash. Write enable, page program and erase from the host never do (it does not see one bit) and are logged on the UART; reads still pass. The firewall locks itself, so the host cannot reload PinV to remove it |
| Glitches on control lines during a reload | `SET_IDLE` | **proven**: while the core is held in reset, outputs and directions hold the idle state chosen by the program (for example, a flash chip select kept high), not zero |
| Timing side channel on the pins | deadline-anchored I/O | **proven** by self-composition (`formal/pinv_io_ni.sv`): two copies of the unit fed the same instructions and timing operands but arbitrary different data keep identical timing state (counter, deadline, step, limits) and answer at the same cycles, so when a bit leaves does not depend on its value. `PULSE` is the one deliberate exception: the width of a pulse is the data, by design. For a whole program, `pinv_check` proves no deadline is missed, so every edge sits on its deadline whatever the data |

Out of scope, stated plainly: physical attacks (voltage or clock glitching, laser fault injection, power and electromagnetic side channels, probing); PicoRV32 itself, used unmodified and not re-proven here; properties nobody wrote down; protocol-level loss (the UART echo cannot receive while it transmits).

Assumption of the top-level proof: the chip is reset for at least 3 cycles at power-up (the Tiny Tapeout board holds reset far longer).

Solver note: the proofs run with Yices (`pip install yices-solver`). Z3 4.8.12, from Ubuntu 24.04, did not finish on the unit once the timeout logic was added.

## Demo programs

All are in `firmware/` and are tested end to end against simulated devices (`test/test.py`, `test/test_protocols.py`). The first five were written with the circuit.

| Program | Pins | What it does | Measured in simulation |
|---|---|---|---|
| `uart_echo.S` | TX `uo[0]`, RX `ui[0]` | prints `Hello`, then echoes | timing proven for ≥ 18 cycles per bit (~2.2 Mbaud at 40 MHz), with `SHIFT_OUT`/`SHIFT_IN`; 44 cycles with the separate `WAIT_UNTIL` + `PIN_OUT` version |
| `spi_jedec.S` | SCK `uo[1]`, MOSI `uo[2]`, CS_n `uo[3]`, MISO `ui[1]` | reads a flash JEDEC ID (0x9F), prints it | modes 0-3; four fused instructions per bit, with SCK sent as a bit stream; every SCK half period exact to the cycle; timing proven for `SPI_HALF` ≥ 12 (~1.67 MHz at 40 MHz), default 20 (1 MHz) |
| `ws2812.S` | DIN `uo[1]` | drives 4 WS2812 RGB LEDs, rotates the colours every frame | one `PULSEM` per bit; every pulse 16 or 32 cycles and every period 50 cycles, exact to the cycle; timing proven for a period ≥ 39 cycles |
| `spi_firewall.S` | host SCK/MOSI/CS_n `ui[2..4]`, MISO `uo[4]`; flash SCK/MOSI/CS_n `uo[1..3]`, MISO `ui[1]`; log TX `uo[0]` | SPI bus firewall between a host and its flash: reads pass, writes and erases are dropped and logged | host SCK half period ≥ 600 cycles (33 kHz at 40 MHz): the opcode is checked, then replayed to the flash |
| `i2c_read.S` | SDA `uio[0]`, SCL `uio[1]` (open drain) | reads one register with repeated START, prints it; prints `!` on NACK | clock stretching handled; standard mode 99.8 kHz (default) and fast mode 396 kHz (`I2C_FAST=1`), bus times checked against the I2C specification; timing proven for `I2C_LOW` ≥ 52 with `I2C_HIGH` = 31 |

### Protocols added without touching the circuit

These five programs were written after the circuit was finished: the instruction set and the pin unit did not change. The device models in `test/test_protocols.py` follow each protocol's specification, not the program, and each protocol has a wrong build (`*_wrong.bin`) that its test must refuse. Every program has a policy in `policies/`, proven by `pinv_guard`.

| Program | Size | Pins | What it does | Limits |
|---|---|---|---|---|
| `jtag_idcode.S` | 222 bytes | TCK/TMS/TDI `uo[1..3]`, TDO `ui[1]` | JTAG controller: resets the TAPs from any state, prints the IDCODE of every device of a chain, `-` for a device without one, `!` for an empty chain | timing proven for `CLK_HALF` ≥ 24 (833 kHz at 40 MHz), default 40 (500 kHz) |
| `swd_dpidr.S` | 294 bytes | SWCLK `uo[1]`, SWDIO `uio[0]` | SWD controller: line reset, JTAG-to-SWD switch, reads DPIDR; reports a missing port, WAIT, FAULT and parity errors | same clock routine and limit as JTAG; no wake-up from the dormant state |
| `can_send.S` | 484-490 bytes | TXD `uio[2]`, RXD `ui[1]`, external transceiver | CAN 2.0A transmitter fed by the UART: any 11-bit identifier, 0-8 bytes or RTR; CRC-15, bit stuffing, arbitration, ACK check, error flags, up to 3 attempts | timing proven for `CAN_BIT` ≥ 80 (500 kbit/s at 40 MHz); 1 Mbit/s is out of reach. No reception, no error counters, no resynchronisation inside a frame |
| `i2c_target.S` | 308 bytes | SDA `uio[0]`, SCL `uio[1]`, outputs `uo[0..6]`, inputs `ui[0..6]` | I2C **target** at address 0x27, an I/O expander: a write sets the outputs, a read returns the inputs; repeated START, STOP anywhere, stopped clock | 100 kHz without clock stretching: SDA moves exactly `I2C_HOLD` cycles after the chip sees SCL fall, proven for ≥ 77 (default 80); 2.8 µs after the real edge in simulation, 3.45 µs allowed. Too slow for 400 kHz |
| `ps2_receive.S` | 234 bytes | DATA `uio[0]`, CLK `uio[1]` | PS/2 host: receives bytes, checks start, parity and stop bits, prints them; holds the device while it prints | the device gives the clock; tested at the highest rate of the specification, 16.7 kHz. Receives only |

The sizes are those of the test images, which use a short UART bit. For CAN, `CAN_BIT` = 160 (250 kbit/s) and 320 (125 kbit/s) are also proven; the test suite simulates the frames at 500 kbit/s. CAN TXD is a `uio` pin on purpose: `uio` pins are released during a chip reset, so with a pull-up on TXD an unprogrammed chip leaves the bus recessive. The `uo` pins would hold it dominant.

What low-speed USB would need: [usb_low_speed.md](usb_low_speed.md).

I2C uses `PIN_DIR` for open drain: the output value stays 0 and the pin is either driven low (output enabled) or released (input), with external pull-ups. After releasing SCL the program waits with `WAIT_PIN` until the line is actually high, which handles clock stretching, and re-anchors its deadlines on that moment.

## Loading a program

1. Drive `ui_in[7]` (LOAD) high: the core is held in reset, the byte address returns to 0.
2. Shift the program in on `ui_in[5]` (MOSI) with `ui_in[6]` (SCK), SPI mode 0, MSB first, SCK ≤ clk/4.
3. Drive LOAD low: the core starts at address 0.

SCK must be low when LOAD rises. LOAD rising with SCK high, once, before the first program, loads a challenge for the witness instead ([witness.md](witness.md)). Keep LOAD low for at least 32 cycles between two loads.

When LOAD is low, `ui_in[5]` and `ui_in[6]` are ordinary inputs again. After a reset, the core stays held until a program has been loaded at least once: the memory holds random values at power-up, and running them could, by chance, execute `LOCK` and make the chip impossible to program until the next reset. The chip loses its state when deselected, so the program must be reloaded after reselection, as the competition rules point out.

## Known limitations (v0.1)

- 512 bytes of memory: enough for UART/SPI/I2C routines, tight for C code with a stack.
- Single-threaded: one protocol loop at a time (a program drives one protocol, plus the UART between two frames); the UART echo cannot receive while transmitting.
- Outputs reset to 0 after a chip reset, so an active-low chip select is asserted until the program runs. `SET_IDLE` fixes it for every reload after the first.
- The SPI firewall mirrors the bus in software: the host clock is limited to about 33 kHz at 40 MHz.
- One pulse in flight at a time: `PULSE` drives one pin per bit.
- First GDS run (50 MHz target): full layout completed at about 43% utilisation, but setup timing failed post-route in the slow corner (1.08 V, 125 °C), after about 5,200 hold buffers were inserted, mostly around the flip-flop memory. Target lowered to 40 MHz (`CLOCK_PERIOD` = 25 ns in `src/config.json`, which sets the timing constraint; `clock_hz` in `info.yaml` is documentation only). A latch-based memory would cut area, run time and hold fixing.

## Roadmap

1. Latch-based memory: less area, fewer hold buffers, a shorter flow.
2. `riscv-formal` on the PicoRV32 configuration, and equivalence between the RTL and the netlist.
3. A hardware fast path for the SPI firewall.
