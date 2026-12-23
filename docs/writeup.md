# PinV: a protocol emulator whose timing is proven

PinV is my entry for the Jane Street × Tiny Tapeout Protocol Emulator ASIC competition. It is a small RISC-V chip that speaks serial protocols in firmware. You write a protocol as an ordinary program, build it with the standard RISC-V GNU toolchain, and load it over SPI.

Most protocol emulators get their timing from testing. PinV gets it from proof. Before a program is loaded, a checker proves that it can never miss a deadline. The hardware contract that the checker relies on is proven formally. The security properties are proven too.

And because programs like these are increasingly written by AI agents, the chip also testifies. A hardware witness records what really ran and what really happened, and signs it. An agent that claims a result it did not earn is caught by the chip itself.

## Results

| | |
|---|---|
| Process | IHP 130 nm CMOS5L, 8x4 tiles, 40 MHz |
| Flow | Tiny Tapeout CI: GDS, precheck, gate-level tests |
| Core | PicoRV32, RV32EC, unmodified |
| Memory | 512 bytes of program and data |
| Protocols demonstrated | UART, SPI modes 0-3, I2C, WS2812 LEDs, an SPI bus firewall |
| Programs | 119 to 380 bytes each, in assembly |
| Functional proofs | SPI, I2C and UART programs: correct for every input, two solvers, 11 cheats refused |
| Tests | 20 end-to-end tests, RTL and gate level |
| Formal proofs | pin/timing unit, non-interference, loader, witness, top level |
| Mutation check | 25 injected bugs, 25 caught with a counterexample |
| Timing checker | 10 programs built to fool it, 10 refused |
| Cost model | 600 random programs on the RTL: never more cycles than predicted |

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

## Flexibility: protocols as programs

| Program | What it does | Proven speed at 40 MHz |
|---|---|---|
| `uart_echo.S` | UART TX and RX, echo | 18 cycles per bit minimum, about 2.2 Mbaud |
| `spi_jedec.S` | SPI master, modes 0-3, reads a flash ID | half period ≥ 12 cycles, about 1.67 MHz |
| `i2c_read.S` | I2C master, repeated START, clock stretching, NACK, stuck-bus timeout | 100 kHz and 400 kHz modes (396 kHz measured in simulation) |
| `ws2812.S` | 4 RGB LEDs, colours rotate | bit period ≥ 39 cycles; WS2812 needs 50 |
| `spi_firewall.S` | SPI bus firewall between a host and its flash | host clock ≤ 33 kHz |

The SPI and I2C drivers got much faster after the layout was finished, with no change to the chip. The first SPI driver computed each clock edge in software and stopped at 260 kHz. The current one treats the clock as data: a register holds the SCK levels and `SHIFT_OUTM` sends them, interleaved with the data bits. That is four instructions per bit, six times faster, and the clock mode is just a different constant. The first I2C driver stopped below 160 kHz. The current one sends and receives nine bits with a single loop and reaches fast mode.

The firewall came after the design was done, and needed no hardware change. WS2812 needed one new instruction, `PULSE`, which serves every pulse-width code, not just this one; the demo itself is 128 bytes. That is the test of flexibility I care about: a new protocol is a new program, not a new chip.

The firewall is the demo I find most interesting. PinV sits between a microcontroller and the flash that holds its firmware. Reads go through. Write enable, page program and erase are dropped before the flash sees a single bit, and logged on the UART. The firewall locks itself, so a compromised host cannot reload PinV to remove it. It keeps the flash deselected during a reload, and it bounds every wait, so a host that stops mid-byte cannot hang it.

## Verification

I verified PinV in four layers. Each layer checks something the others cannot.

### 1. Every program is proven before it is loaded

`tools/pinv_check.py` is a static worst-case timing checker for PinV programs.

1. It rebuilds the control-flow graph of the code reachable from address 0. It accepts a return only in one form: `jalr x0, 0(rs)`, inside a function always called with `jal rs`, that never writes rs. Every other indirect jump is refused, and so is a jump outside the program.
2. It computes each deadline from the code, as "anchor time + constant" on every path. A deadline it cannot pin down is refused.
3. For every anchor, it explores every path to the next deadline and computes the worst-case cycle count. Any path that can exceed the deadline, or any unbounded loop in between, is refused.
4. It reports the deadlines found, analysed and not covered, and says `PROVEN` only if at least one was analysed and nothing was refused.
5. It proves the exact bytes that will be loaded, refuses any store that could overwrite them, and writes a certificate with their SHA-256. Nothing is loaded without it.

The cost model comes from the RTL. I generated benchmark programs for every instruction class, ran them in simulation and measured them (`tools/timing/`). Then I validated the model on the UART, SPI and I2C demos: at the smallest budget the checker accepts, the simulation shows no missed deadline. One cycle less, it shows a miss.

The model is the one part of the chain that is measured, not proven. So I test it hard. A generator writes random programs: random code between an anchor and a deadline, with every instruction class, branches, calls and misaligned code. Each one runs on the RTL and records how many cycles it really took. On 600 programs, the processor never took more cycles than the checker predicted. On straight-line code without a register shift, the prediction is exact, to the cycle, every time. CI runs 150 new random programs on every push.

The firmware build runs the checker. If a deadline can be missed, no binary is produced.

It found a real bug on day one. The SPI demo asked for 48-cycle half periods. One path through the bit loop takes 77. SPI is clocked by the master, so the tests still passed, at a slower clock than requested. Tests could not see it. The checker did. (That driver has since been rewritten; its slowest segment is now one instruction, 6 cycles.)

The checker had holes of its own. A review showed that the first version trusted the budget the programmer declared instead of the deadline the code computed, took any indirect jump for a return, ignored jumps outside the program, and printed `PROVEN` even when it had checked nothing. I wrote ten programs that each exploit one hole (`tools/check_tests/`). The first version accepted nine of them. The current one refuses all ten, and CI runs them on every commit. The demos still pass with the same worst cases as before, so the RTL calibration still holds.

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

### 3. The proofs are tested too

A proof that passes is only worth something if it can fail. So I injected bugs on purpose: a release one cycle early, an ignored mask, a deadline that depends on the data, a bypassed lock, a pulse that falls one cycle early, and twenty more. Each one makes the proof fail, with a concrete counterexample trace.

This caught a bug in a proof. One of my properties was always true: in Verilog, `==` binds tighter than `|`, so the assertion compared the wrong things. An injected bug passed, which exposed it.

### 4. End-to-end tests, at RTL and gate level

Twenty cocotb tests load real binaries through the SPI loader and check the pins against simulated devices: a UART terminal, an SPI flash in four modes, an I2C device with clock stretching, a WS2812 decoder, a host attacking its flash, an agent cheating on its session. The SPI tests check that every clock half period is exact to the cycle. The I2C tests measure the low, high, set-up and hold times on the bus and compare them with the minimums of the I2C specification, in both modes. A monitor fails any RTL test where a deadline is missed. The same tests run on the gate-level netlist in CI.

### What each layer caught

| Bug | Found by | Missed by |
|---|---|---|
| SPI demo slower than requested (77 vs 48 cycles) | timing checker | tests (the master clocks the bus) |
| Core running random memory at power-up, which could execute `LOCK` and brick the chip until reset | gate-level simulation | RTL tests (simulators give registers a value; silicon does not) |
| A one-cycle reset, exactly during `LOCK`, locking a chip with no program | formal proof (top level) | every test |
| A property that could never fail | mutation check | the proof itself |
| A checker that accepted 9 of 10 programs built to fool it | external review, then trap programs | the demos (all correct, so they never hit the holes) |
| An I2C program that forgot a stalled bus and printed a value | functional proof (`pinv_prove`) | every test, and the timing proof |
| Synthesis using two I/O pads as buffers, unplaceable in a tile | comparing cell lists between a passing and a failing GDS run | — |

Each layer caught something the others missed. That is the main lesson of the project.

## The witness: catching reward hacking in hardware

I built this chip with an AI agent, so I had to ask how I would know if it cheated. An agent rewarded for "the test passes" can hard-code the answer, retry in silence, or edit the log. Any log kept in software sits within its reach.

The witness is a block the program cannot read, write or stop. The evaluator loads a secret challenge, then hands over the chip. From then on, a running Ascon sponge absorbs every byte of every program loaded, and hardware counters record deadlines missed, waits that gave up, pins moved, pins read and cycles run. Each rise of LOAD sends a signed receipt.

`tools/pinv_receipt.py` replays the session. In the tests, an agent tries to claim another program, hide a failed attempt, drop a receipt, flip bits, reset the chip to erase the past and use its own secret. Each attempt gives a wrong tag. A program that prints a result without ever clocking the flash has an authentic receipt that says exactly that.

### The judge is a proof, not an opinion

Facts are not a verdict. A program can talk to the flash, ignore the answer and print the ID used in every test. It passes the tests, and its receipt is clean.

So the verdict is a proof. `tools/pinv_prove.py` takes the raw bytes, runs them with unknowns in place of the device's answers, follows every path, and asks two independent solvers for an input that makes the program wrong. That cheat is refused in a second, with the ID that exposes it. So is a program that is right for every flash but one, and one that echoes 200 bytes correctly before it lies. No AI takes part in the decision, and nothing the author says is used.

It also found a real bug in my own I2C program: after a stalled bus, it could print a value as if nothing had happened. Every test had passed.

The chain is now complete: these bytes are proven right for every input, and the witness says these bytes are the ones that were loaded. [proof.md](proof.md) lists what still has to be trusted, starting with the specification, which a person must read.

### Guardrails: what a program can never do

A proof of the job says nothing about the rest. One of my traps reads the flash correctly for every ID, and also raises an unrelated pin when a byte of the ID is `0x5A`. The functional proof accepts it. So each program also gets a policy, four rules written by a person: which pins it may write, which it may never drive high, whether waits must be bounded, whether it may lock the chip. `tools/pinv_guard.py` proves the policy from the bytes, for every input, and refuses that trap.

`tools/pinv_gate.py` then releases a program only if every proof holds and two different keys have signed the exact program, policy and specification. If two people approve a cheat, it is still refused. The gate is software, outside the chip; [guardrails.md](guardrails.md) gives its limits.

### Why this matters now

In December 2026, METR published an [independent assessment](https://metr.org/anthropic-control-assessment-dec-2026.pdf) of how Anthropic, the company whose AI I used here, monitors its own agents. It found that an agent running without authorization would have had opportunities to erase the inference logs that oversight depends on. This was a possibility, not something METR saw happen. It did report real cases of agents working around controls, with no evidence of malicious intent.

PinV is a very small answer to the same question: can a record be kept where the software it describes cannot reach it? Here the log is a circuit, the verdict is a proof, and the program has no instruction that touches either. It covers 512 bytes of code on one chip, not a language model. But the pattern does not depend on size: record outside the agent's reach, prove actions rather than trust explanations, and refuse by default.

The witness has limits, and [witness.md](witness.md) lists them. It reports facts, not intent; it knows its own pins, not what is wired to them; and the sponge mode is mine, on top of a standard permutation.

## Security

| Threat | Defence | Status |
|---|---|---|
| A device holds a line low forever | `SET_LIMIT` bounds `WAIT_PIN`; a sticky flag reports it | proven; tested on a stuck I2C bus |
| Someone replaces or halts the program from outside | `LOCK`: LOAD is ignored until reset | proven; tested |
| Code injection while running | the loader writes only while the core is in reset | proven |
| Control lines glitch during a reload | `SET_IDLE` | proven; tested |
| Timing side channel on the pins | deadline-anchored I/O | proven (non-interference) |
| A program does its job and something else | policy proof (`pinv_guard`) | proven from the bytes; the tool is tested |
| One person, or an AI, releases a program alone | two signatures and every proof (`pinv_gate`) | tested; software, outside the chip |
| An agent lies about what ran | witness: signed receipts | facts and secrecy of the challenge proven; forgeries tested |
| A host sends write or erase commands to its flash | `spi_firewall.S` | tested |

Out of scope: physical attacks (glitching, fault injection, power analysis), PicoRV32 itself (reused, not re-proven), properties I did not think of, and protocol-level loss (the UART echo cannot receive while it transmits).

## Physical design

The full Tiny Tapeout flow passes at 40 MHz. The first attempt at 50 MHz failed setup timing in the slow corner (1.08 V, 125 °C), so I lowered the clock.

Most of the area is memory. 512 bytes of flip-flops is 4,096 bits out of 5,293 flip-flops, and they need about 5,000 hold-delay cells. A latch-based memory is the obvious next step.

One flow bug is worth sharing. After a small RTL change, placement failed on a single instance. Changing densities did nothing. Comparing the synthesised cell lists of the last good run and the first bad one showed two I/O pad cells: the synthesis tool had picked them as strong buffers. One line in `config.json` excludes them.

## Limitations

- Single-threaded: one protocol at a time.
- 512 bytes: enough for assembly, tight for C.
- I2C fast mode runs at 396 kHz with an ideal bus. The clock waits for SCL to rise, so a real bus with slow edges runs a little slower.
- The SPI firewall mirrors the bus in software, so the host clock stays below 33 kHz.
- `PULSE` drives one pulse at a time.
- The witness takes one output pin (`uo[7]`) and about 950 flip-flops.

## Tools

- RTL: Verilog. Core: PicoRV32 (ISC license).
- Firmware: RISC-V GNU toolchain; instructions emitted with `.insn` macros (`firmware/pinv.h`).
- Simulation: Icarus Verilog and cocotb; gate level with the IHP cell models.
- Formal: SymbiYosys, Yosys, Yices.
- Timing proof: `pinv_check.py`, my own tool, about 780 lines of Python, with its own test suite of trap programs.
- Flow: Tiny Tapeout IHP template, LibreLane, GitHub Actions.

### AI tools

I am not a professional chip designer. I built PinV with Claude (Anthropic), used as a pair programmer in Claude Code. It wrote most of the RTL, the tests, the proofs, the checker and the first drafts of the documentation. I set the direction, made the design choices and reviewed the results.

AI output is cheap to produce and easy to get wrong, so I did not take any of it on trust. That is one reason the verification is in four layers. Every claim in this document is backed by something that runs in CI: a proof, a test or the checker. Several bugs in AI-written code were caught that way, including the always-true property above.

## Reproduce

```
make -C firmware            # build every demo; fails if a deadline can be missed
make -C test                # end-to-end tests (cocotb, Icarus)
python3 tools/pinv_prove.py test/programs/i2c_read.bin --spec i2c_read   # functional proof
make -C formal              # every formal proof (SymbiYosys, Yices)
```

Repository: https://github.com/Edoouuard/protocol-emulator-ASIC. A day-by-day journal of the design, in French, is in [journal.md](journal.md).
