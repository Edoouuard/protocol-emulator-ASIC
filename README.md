![](../../workflows/gds/badge.svg) ![](../../workflows/docs/badge.svg) ![](../../workflows/test/badge.svg)

# PinV: a RISC-V protocol emulator ASIC

Entry for the [Jane Street × Tiny Tapeout Protocol Emulator ASIC Competition](https://blog.janestreet.com/protocol-emulator-asic-competition/) (deadline 18 January 2027).

PinV is the open-source [PicoRV32](https://github.com/YosysHQ/picorv32) RISC-V core (RV32EC) plus pin, deadline and fused shift instructions. Protocols are written as ordinary programs and built with the standard RISC-V GNU toolchain; every edge is anchored on an absolute cycle-counter deadline, so bit timing is exact.

**A new protocol is a new program.** JTAG, SWD, CAN, an I2C target and PS/2 were added after the circuit was finished, without changing it, next to UART, SPI, I2C and WS2812.

**Secure by proof.** A device cannot hang the chip (bounded waits), a locked program cannot be replaced or stopped from outside, and the moment a bit leaves the chip does not depend on its value (timing non-interference): each is proven formally. See the security table in [`docs/architecture.md`](docs/architecture.md).

**The chip testifies.** When an AI agent writes the programs, "it worked" is only a claim. A hardware witness records what was loaded and what really happened, out of reach of the program, and signs it. Faked results, hidden retries and edited logs are caught: [`docs/witness.md`](docs/witness.md).

**The judge is a proof.** Whether a program does its job is decided by two solvers, for every possible input, from its raw bytes. No AI and no score takes part, and nothing the author claims is used: [`docs/proof.md`](docs/proof.md).

**And nothing else.** A policy, four rules short enough for a person to check, says which pins a program may touch. It is proven too, and the release tool asks for two signatures: [`docs/guardrails.md`](docs/guardrails.md).

**Timing is proven, not just tested.** The hardware timing contract (zero-jitter `WAIT_UNTIL`, exact `PIN_OUT`, safe loading) is proven formally with SymbiYosys (`formal/`). On top of it, `tools/pinv_check.py` analyses every path of a program and proves, before it is loaded, that no deadline can be missed. The build refuses a program it cannot prove. Its cost model is calibrated on the RTL and matches the simulation to the cycle.

- Target: IHP 130 nm CMOS5L via Tiny Tapeout, 8x4 tiles.
- **Write-up for the jury: [`docs/writeup.md`](docs/writeup.md)**
- Architecture, instruction set and timing model: [`docs/architecture.md`](docs/architecture.md)
- Datasheet: [`docs/info.md`](docs/info.md)

## Status

| Milestone | Status |
|---|---|
| Template configured (8x4, top module) | ✅ |
| PicoRV32 integrated, pin/timing unit, SPI program loader | ✅ |
| UART TX + RX echo demo, cycle-exact in simulation | ✅ |
| SPI master demo (JEDEC ID read), modes 0-3, up to 1.67 MHz | ✅ |
| I2C master demo, 100 and 400 kHz (register read, repeated START, clock stretching, NACK) | ✅ |
| JTAG, SWD, CAN 2.0A transmit, I2C target, PS/2 receive: programs only, same circuit | ✅ |
| Static timing proof of every program (`pinv_check`), validated on the RTL | ✅ |
| Formal proof of the pin/timing unit, loader and top level (SymbiYosys) | ✅ |
| Fused timer/shift instructions: UART 2.4× faster (proven 18 cycles per bit, was 44) | ✅ |
| Security: bounded waits, program lock, timing non-interference — all proven | ✅ |
| Waveform serializer (`PULSE`): WS2812 LED demo | ✅ |
| Witness: signed receipts against reward hacking, proven and tested | ✅ |
| Functional proof of the SPI, I2C, UART and SPI firewall programs, for every input | ✅ |
| Idle pin state during reloads (`SET_IDLE`) | ✅ |
| SPI bus firewall demo (reads pass, writes and erases blocked) | ✅ |
| GDS + precheck passing (40 MHz) | ✅ |
| Gate-level simulation in CI | ✅ |
| Write-up | ✅ [`docs/writeup.md`](docs/writeup.md) |

## Repository layout

```
src/            RTL: top level, pin/timing unit, loader, PicoRV32 (vendored)
firmware/       pinv.h (instruction macros), demo programs, linker script
policies/       what each program is allowed to do
tools/          pinv_check.py (timing proof); pinv_prove.py (functional proof); pinv_guard.py (policy proof); pinv_gate.py (release gate); pinv_receipt.py (checks the receipts of the witness); timing/ (cost-model calibration on the RTL)
specs/          what each program must do, in a form the prover can use
formal/         SymbiYosys proofs of the hardware (make -C formal)
docs/journal.md step-by-step build log, in French
test/           cocotb tests; test/programs holds prebuilt binaries
docs/           architecture, datasheet
third_party/    licenses of reused code
```

## Running the tests

```bash
cd test
pip install -r requirements.txt
make
```

Requires Icarus Verilog. The repository includes a dev container (GitHub Codespaces) with the Tiny Tapeout tools.

## Building programs

```bash
make -C firmware BIT_CYCLES=347   # e.g. 40 MHz / 115200 baud
make -C firmware I2C_FAST=1       # I2C at 400 kHz
```

Each program is linked, then checked by `tools/pinv_check.py`; the binary is only produced if every deadline is proven, with a proof certificate (`build/<name>.proof.json`, SHA-256 of the image). Deadlines are computed from the code; `PINV_BUDGET(cycles)` is an assertion the checker verifies (see `firmware/pinv.h`). The checker's own tests: `python3 tools/check_tests/run.py`.

Requires `riscv64-unknown-elf-gcc` (any RISC-V GNU toolchain with RV32E support).

## Third-party code

`src/picorv32.v` is [PicoRV32](https://github.com/YosysHQ/picorv32) by Claire Xenia Wolf, ISC license, commit `ef203c2`, unmodified. License: [`third_party/picorv32_COPYING`](third_party/picorv32_COPYING).

## Tools

AI tools are used during development; how they are used is documented in the [write-up](docs/writeup.md#ai-tools), as the competition rules require.

## Resources

- [Tiny Tapeout FAQ](https://tinytapeout.com/faq/) — the GDS action needs [GitHub Pages enabled](https://tinytapeout.com/faq/#my-github-action-is-failing-on-the-pages-part).
- [Local hardening guide](https://www.tinytapeout.com/guides/local-hardening/)

## License

Apache-2.0 for PinV's own code. PicoRV32 keeps its ISC license.
