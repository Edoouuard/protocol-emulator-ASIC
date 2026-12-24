# PinV: a new protocol is a new program, and its timing is proven

PinV is my entry for the Jane Street × Tiny Tapeout Protocol Emulator ASIC competition. It is a small RISC-V chip that speaks serial protocols in firmware. You write a protocol as an ordinary program, build it with the standard RISC-V GNU toolchain, and load it over SPI.

Two things make it different:

- **It is flexible, and I tested that claim.** Once the circuit was finished, five protocols it was not designed for were added as programs: JTAG, SWD, CAN, an I2C target and PS/2. Not one line of the instruction set or the pin unit changed.
- **Its timing is proven, not just tested.** Before a program is loaded, a checker proves from its bytes that it can never miss a deadline. The hardware contract behind that checker is proven formally.

## Results

| | |
|---|---|
| Process | IHP 130 nm CMOS5L, 8x4 tiles, 40 MHz |
| Core | PicoRV32 (RV32EC), unmodified, plus 18 pin and time instructions |
| Memory | 512 bytes of program and data |
| Protocols | UART, SPI modes 0-3, I2C controller and target, CAN, JTAG, SWD, PS/2, WS2812, an SPI bus firewall |
| Programs | 119 to 484 bytes each, in assembly |
| Sign-off | Tiny Tapeout CI: GDS, precheck, gate-level tests |
| Tests | 63 end-to-end tests |
| Formal proofs | pin/timing unit, non-interference, loader, witness, top level |
| Functional proofs | UART, SPI, I2C controller and SPI firewall programs: right for every input, two solvers |

## The problem

A protocol is a contract about time. A UART bit lasts exactly 1/115200 s. A WS2812 bit is high for 0.4 µs or 0.8 µs. If the edge comes late, the bit is wrong.

A small CPU is bad at time. PicoRV32 takes 3 to 6 cycles per instruction, and a shift by k bits takes 4 + k/4 + k%4 cycles. Counting cycles by hand works for one loop. It breaks as soon as the code changes.

So I asked a different question. Instead of making every instruction take a fixed time, can we make the edges independent of how long the instructions take?

## The idea: deadline-anchored I/O

Every timing-critical edge is placed on an absolute value of a free-running cycle counter.

```
WAIT_UNTIL(zero, t)     # release exactly when counter == t
PIN_OUT(zero, bit, m)   # the pin changes one cycle later
t += BIT_CYCLES         # next deadline, from the previous one
```

The edge lands on its deadline whatever the code before it did, as long as that code finished in time. Errors never add up, because each deadline comes from the previous deadline, not from "now".

That leaves one question: did the code finish in time? That is what PinV proves.

## Flexibility: protocols as programs

| Program | What it does | Proven speed at 40 MHz |
|---|---|---|
| `uart_echo.S` | UART TX and RX, echo | up to 2.2 Mbaud |
| `spi_jedec.S` | SPI controller, modes 0-3, reads a flash ID | up to 1.67 MHz |
| `i2c_read.S` | I2C controller: repeated START, clock stretching, NACK, stuck-bus timeout | 100 and 400 kHz modes |
| `ws2812.S` | 4 RGB LEDs | bit period ≥ 39 cycles; WS2812 needs 50 |
| `spi_firewall.S` | sits between a host and its flash, blocks writes and erases | host clock ≤ 33 kHz |
| **`jtag_idcode.S`** | JTAG controller: lists the IDCODEs of a whole chain | up to 833 kHz |
| **`swd_dpidr.S`** | SWD controller: switches from JTAG, reads DPIDR, checks parity | up to 833 kHz |
| **`can_send.S`** | CAN 2.0A transmitter: CRC, bit stuffing, arbitration, ACK check, retries | up to 500 kbit/s |
| **`i2c_target.S`** | I2C *target*: an I/O expander that answers its address | 100 kHz |
| **`ps2_receive.S`** | PS/2 host: receives bytes, checks parity | the device sets the clock |

The five in bold came after the circuit. Their device models follow each protocol's rules, not the program, and each protocol has a deliberately wrong build that its test must refuse. Limits, pins and what is left out (CAN reception, for one) are in [architecture.md](architecture.md).

Speed is partly a matter of programs too. The first SPI driver stopped at 260 kHz. The current one treats the clock as data: a register holds the SCK levels and `SHIFT_OUTM` sends them, interleaved with the data bits. Same chip, six times faster, and the clock mode is just a constant.

The chip has limits. Low-speed USB can be sent but not decoded in time: undoing NRZI and bit stuffing takes 37 cycles per bit, and 26 are available. [usb_low_speed.md](usb_low_speed.md) shows the measurements and the one instruction that would help. 10 Mbit/s Ethernet is out of reach at 40 MHz.

## Architecture

```mermaid
flowchart LR
    LD[SPI loader] -->|write while core in reset| MEM[512 B memory]
    MEM <--> CPU[PicoRV32 RV32EC]
    CPU <-->|PCPI| IO[pin/timing unit]
    LD -->|every byte| W[witness]
    IO -->|events| W
    W --> R[signed receipts, uo7]
    IO --> OUT[uo_out, uio_out, uio_oe]
    IN[ui_in, uio_in] -->|2-flop sync| IO
```

I reused PicoRV32 unmodified. It is mature and widely used, so my verification effort goes into what is new: the pin/timing unit, the loader, the programs.

The pin/timing unit adds 18 custom instructions through PicoRV32's coprocessor interface (PCPI). They are emitted with `.insn`, so no custom assembler is needed. The full table is in [architecture.md](architecture.md).

| Group | Instructions | What they do |
|---|---|---|
| Pins | `PIN_OUT`, `PIN_IN`, `PIN_DIR` | masked writes, synchronised reads, open-drain control |
| Time | `TIME`, `WAIT_UNTIL`, `WAIT_PIN` | read the counter, wait for a deadline, wait for a pin level and timestamp it |
| Timer | `SET_TIMER`, `WAIT_TICK` | an internal deadline that advances by a fixed step |
| Fused bits | `SHIFT_OUT(M)`, `SHIFT_IN(M)` | wait for the deadline, move one bit, shift the data, advance the deadline |
| Waveforms | `SET_WAVE`, `PULSE(M)` | one pulse per bit; the hardware places both edges |
| Security | `SET_LIMIT`, `LOCK`, `SET_IDLE` | bounded waits, program lock, safe pin state during a reload |

The fused instructions matter for speed. A UART bit went from 44 cycles to 18: one instruction does what four did.

`PULSE` matters for flexibility. It raises a pin at the deadline and drops it exactly t cycles later, with t chosen by the data bit. Protocols that encode bits as pulse widths (WS2812, IR remotes, 1-Wire-like lines) then cost one instruction per bit.

## Verification

Four layers. Each one checks something the others cannot.

### 1. Every program is proven before it is loaded

`tools/pinv_check.py` is a static worst-case timing checker for PinV programs.

1. It rebuilds the control-flow graph of the code reachable from address 0. It accepts a return only in one form: `jalr x0, 0(rs)`, inside a function always called with `jal rs`, that never writes rs. Every other indirect jump is refused, and so is a jump outside the program.
2. It computes each deadline from the code, as "anchor time + constant" on every path. A deadline it cannot pin down is refused.
3. For every anchor, it explores every path to the next deadline and computes the worst-case cycle count. Any path that can exceed the deadline, or any unbounded loop in between, is refused.
4. It reports the deadlines found, analysed and not covered, and says `PROVEN` only if at least one was analysed and nothing was refused.
5. It proves the exact bytes that will be loaded, refuses any store that could overwrite them, and writes a certificate with their SHA-256. Nothing is loaded without it.

The cost model comes from the RTL. I generated benchmark programs for every instruction class, ran them in simulation and measured them (`tools/timing/`). Then I validated the model on the UART, SPI and I2C demos: at the smallest budget the checker accepts, the simulation shows no missed deadline. One cycle less, it shows a miss.

The model is the one part of the chain that is measured, not proven, so CI runs random programs on the RTL and checks that none takes more cycles than predicted.

The firmware build runs the checker. If a deadline can be missed, no binary is produced.

It found a real bug on day one. The SPI demo asked for 48-cycle half periods. One path through the bit loop takes 77. SPI is clocked by the master, so the tests still passed, at a slower clock than requested. Tests could not see it. The checker did. (That driver has since been rewritten; its slowest segment is now one instruction, 6 cycles.)

### 2. The hardware contract is proven formally

The checker assumes the hardware keeps its promises: `WAIT_UNTIL` releases exactly at the deadline, `PIN_OUT` changes exactly the masked bits, and so on. I proved those promises with SymbiYosys and the Yices solver, by k-induction. A proof covers every reachable state and every input sequence, not just the cases a test happens to run.

What is proven, in short:

- **Zero jitter.** A wait whose deadline is in the future releases exactly when the counter equals it.
- **Exact outputs.** `PIN_OUT` changes exactly the masked bits, one cycle later. Nothing else changes the outputs, except the falling edge of a pulse.
- **Exact pulses.** A `PULSE` lasts exactly t cycles. Its falling edge is never lost, whatever instruction runs meanwhile.
- **No drift.** The internal deadline advances by exactly one step per bit instruction, and only `SET_TIMER` sets it.
- **Bounded waits.** A limited `WAIT_PIN` never waits longer than its limit, whatever the pins do.
- **Non-interference.** Two copies of the unit, fed the same instructions but arbitrary different data, answer at the same cycles forever. When a bit leaves the chip does not depend on its value. (`PULSE` is the deliberate exception: there, the width is the data.)
- **Safe loading.** The loader never writes memory while the core runs. The core never runs before a program is loaded. Once locked, the LOAD pin has no effect until reset.

### 3. The proofs and the tools are attacked

A proof that passes is only worth something if it can fail. I injected 25 bugs on purpose: a release one cycle early, an ignored mask, a bypassed lock, a deadline that depends on the data. Each one makes a proof fail. This also exposed a property that was always true: in Verilog, `==` binds tighter than `|`, so it compared the wrong things.

Then I had the tools attacked. An independent AI agent, which had not written them, was asked to find *false acceptances*: programs that a tool proves although they are wrong on the RTL. It found twelve. One program sent a chip-erase command to the flash before the first chip select, and was still proven. Another was proven to meet a deadline that wraps around the 32-bit counter. It also found that a receipt of the witness could be forged, and a second agent found that the witness missed the last cycle of a program.

All of these are fixed, each fix but one has a regression test, and the properties that had let the witness bugs through are now stronger. Random differential tests compare the tools with the RTL in CI. In the last campaign, 1,500 random programs and 59,000 single instructions showed no difference.

I report this because it is the most useful result of the project: a tool that says "proven" is itself a program, and needs an adversary.

### 4. End-to-end tests, at RTL and gate level

63 cocotb tests load real binaries through the SPI loader and check the pins against simulated devices: a UART terminal, an SPI flash, I2C and CAN buses, a JTAG chain, a keyboard, a host attacking its flash. The I2C tests compare every bus time with the minimums of the specification. A monitor fails any RTL test where a deadline is missed. CI runs the suite again on the gate-level netlist.

### What each layer caught

| Bug | Found by | Missed by |
|---|---|---|
| SPI demo slower than requested | timing checker | tests (the controller clocks the bus) |
| Core running random memory at power-up, which could lock the chip | gate-level simulation | RTL tests |
| A one-cycle reset, exactly during `LOCK`, locking a chip with no program | formal proof | every test |
| A property that could never fail | injected bugs | the proof itself |
| An I2C program that printed a value after a stalled bus | functional proof | every test, and the timing proof |
| A firewall that mixed an abandoned command with the next one | functional proof | every test, and the timing proof |
| Twelve wrong programs accepted by the tools | adversarial review | the tools' own tests |
| Synthesis using two I/O pads as buffers | comparing cell lists of two GDS runs | everything else |

## What else the chip makes possible: a witness

I built this chip with AI agents, so I had to ask how I would know if one cheated. An agent rewarded for "the test passes" can hard-code the answer, retry in silence, or edit the log.

The witness is a block that the program cannot read, write or stop. The evaluator loads a secret challenge, then hands over the chip. From then on, a keyed Ascon sponge absorbs every program loaded, and hardware counters record missed deadlines, pins moved, pins read and cycles run. Each rise of LOAD sends a signed receipt. In the tests, an agent tries to claim another program, hide a failed attempt, drop a receipt or reset the chip to erase the past. Each attempt gives a wrong tag.

Facts are not a verdict, so the verdict is a proof. `tools/pinv_prove.py` runs the raw bytes with unknowns in place of the device's answers, and asks two solvers for an input that makes the program wrong. A program that ignores the flash and prints the ID used in every test is refused in a second. The SPI firewall gets the strongest statement: whatever the host does on its pins, at any speed, for ever, only five read commands can reach the flash. `tools/pinv_guard.py` proves the rest: which pins a program may ever touch, from a policy of four short rules.

This matters beyond this chip. In December 2026, METR's [assessment of Anthropic's agent controls](https://metr.org/anthropic-control-assessment-dec-2026.pdf) described ways an unauthorized agent could have erased the logs that oversight relies on. PinV is a very small example of the opposite: a record kept in a circuit, out of reach of the software it describes.

Details and limits: [witness.md](witness.md), [proof.md](proof.md), [guardrails.md](guardrails.md).

### Related work

The parts are not new. APEX, first published as [VAPE](https://arxiv.org/abs/1908.02444), proves that a given code ran on a microcontroller, with formally verified hardware. [OpenTitan](https://opentitan.org/) is an open-source root of trust with secure boot. The RP2040's PIO is the reference for programmable I/O. What PinV adds is the combination, for protocols: timing proven from the bytes before loading, and receipts that also cover deadlines and pins.

## Security

| Threat | Defence | Status |
|---|---|---|
| A device holds a line low forever | `SET_LIMIT` bounds `WAIT_PIN` | proven; tested |
| Someone replaces or halts the program | `LOCK`: LOAD is ignored until reset | proven; tested |
| Code injection while running | the loader writes only while the core is in reset | proven |
| Timing side channel on the pins | deadline-anchored I/O | proven (non-interference) |
| A host sends write or erase commands to its flash | `spi_firewall.S` | proven, for any host behaviour |
| A program does its job and something else | policy proof (`pinv_guard`) | proven from the bytes; the tool is tested |
| An agent lies about what ran | witness | facts proven; forgeries tested |

Out of scope: physical attacks, PicoRV32 itself (reused, not re-proven), and properties I did not think of.

## Physical design

The Tiny Tapeout flow passes at 40 MHz, with no setup or hold violation in any corner. A first attempt at 50 MHz failed setup timing in the slow corner (1.08 V, 125 °C), so I lowered the clock. In that same corner the flow still reports a few max-capacitance and max-slew warnings (9 and 12). They are not timing failures.

Memory takes most of the flip-flops: 4,096 of 6,255. The witness adds about 850. Hold fixing adds about 6,400 delay cells. A latch-based memory is the obvious next step.

One flow bug is worth sharing. After a small RTL change, placement failed on a single instance, and changing densities did nothing. Comparing the synthesised cell lists of the last good run and the first bad one showed two I/O pad cells: synthesis had picked them as strong buffers. One line in `config.json` excludes them.

## Limitations

- One protocol at a time.
- 512 bytes: enough for assembly, tight for C.
- The functional proofs cover four programs. The other protocols are proven for timing and pins, and tested for function.
- The devices are simulated. Nothing here has run on silicon or an FPGA.
- The witness's sponge mode is my own, on a standard permutation, and has not been reviewed by a cryptographer.

## Tools

- RTL: Verilog. Core: PicoRV32 (ISC license). Flow: Tiny Tapeout IHP template, LibreLane, GitHub Actions.
- Firmware: RISC-V GNU toolchain; instructions emitted with `.insn` macros (`firmware/pinv.h`).
- Simulation: Icarus Verilog, cocotb; gate level with the IHP cell models.
- Formal: SymbiYosys, Yosys, Yices, Z3.
- My own: `pinv_check` (timing), `pinv_prove` (function), `pinv_guard` (policy), `pinv_receipt` (witness).

### AI tools

I am not a professional chip designer. I built PinV with Claude (Anthropic), used as a pair programmer in Claude Code. It wrote most of the RTL, the tests, the proofs, the tools, the policies and the drafts of this documentation. I set the direction and made the design choices.

In the last phase, several agents worked in parallel on separate copies: one on the circuit, one attacking the tools, one on the tests, one on new protocols. Their work was merged, then every suite was run again on the result.

AI output is cheap to produce and easy to get wrong. That is why the verification has four layers, and why its results come from things that run: a proof, a test or a checker. The bugs listed above were all in AI-written code.

## Reproduce

```
make -C firmware                       # build every program; fails if a deadline can be missed
make -C test                           # end-to-end tests (cocotb, Icarus)
make -C formal                         # hardware proofs (SymbiYosys, Yices)
python3 tools/check_tests/run.py       # programs built to fool the timing checker
python3 tools/prove_tests/run.py       # wrong programs the functional proof must refuse
python3 tools/guard_tests/run.py       # programs that break their policy
```

Repository: https://github.com/Edoouuard/protocol-emulator-ASIC. A journal of the design, in French, is in [journal.md](journal.md).
