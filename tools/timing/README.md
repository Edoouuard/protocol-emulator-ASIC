# Instruction timing calibration

`tools/pinv_check.py` needs the cost of every instruction in cycles. These numbers are not taken from documentation: they are measured on the RTL of PinV itself (PicoRV32 as configured in `src/project.v`, plus the pin/timing unit).

```bash
python3 gen_bench.py /tmp/bench          # builds ~170 micro-benchmark programs
make BENCH_DIR=/tmp/bench                 # runs them on the RTL (Icarus + cocotb)
```

Each program reads the cycle counter (`TIME`), runs 16 copies of one instruction, reads the counter again and stores the difference. Every case is measured with the code aligned and misaligned on 4 bytes. `measured.json` holds the raw results (cycles for 16 instructions plus a fixed overhead of 6, or 7 when misaligned).

## Model derived from the measurements

| Class | Cycles |
|---|---|
| ALU with immediate, `lui`, `c.li`, `c.addi`… | 3 |
| ALU register-register, `c.mv`, `c.add`… | 4 |
| Load | 5 |
| Store | 6 |
| Branch not taken / taken | 4 / 6 |
| `jal`, `c.j`, `c.jal` | 3 |
| `jalr`, `c.jr` (return) | 6 |
| PinV custom instruction (no wait), including `SET_TIMER`, `WAIT_TICK`, `SHIFT_*` | 6 |
| Shift by k ≥ 1 (immediate) | 4 + k/4 + k mod 4 |
| Shift by a register | immediate shift by the same amount + 1; amount = rs2 & 31, taken from the register analysis when it knows it, else 31 (15 cycles) |
| 32-bit instruction at an address not multiple of 4 | +1 |
| Taken branch or jump to such an instruction | +1 |

## Validation against the RTL

`test/deadline_monitor.py` measures, in every cocotb test, the real number of cycles between each timing anchor and the next `WAIT_UNTIL`, and flags any missed deadline. Results:

| Demo | Checker: smallest proven budget | RTL: at that budget | RTL: one cycle less |
|---|---|---|---|
| UART (`SHIFT_OUT`/`SHIFT_IN`) | 18 cycles per bit | no deadline missed | missed by 1 cycle, at the instruction the checker pointed to |
| UART (separate `WAIT_UNTIL` + `PIN_OUT`, earlier version) | 44 cycles per bit | no deadline missed | missed |
| SPI (mode 0, first driver) | 77 cycles per half period | no deadline missed | missed |
| I2C (first driver) | 54 cycles per quarter period | no deadline missed | missed |

The SPI and I2C drivers have been rewritten since; their current limits (12 cycles per half period, 52 cycles of SCL low) are checked by `tools/check_tests/run.py`.

Per deadline, the worst segment the RTL showed equals the checker's prediction (UART: 30, 28 and 44 cycles; SPI and I2C: predicted lateness 29 and 22 cycles at the old settings, measured 29 and 22).

## Differential test on random programs

The demos exercise a small part of the instruction set. `fuzz_cost.py` tests the model on random programs: random register values, then an anchor (`TIME`), then random code (ALU, compressed and 32-bit, shifts by an immediate or a register, loads, stores, forward branches taken or not, jumps, calls to leaf functions, PinV instructions, misaligned code), then a `WAIT_UNTIL` whose deadline is the anchor itself. That wait is always late, so it decides on arrival and returns that time: the program stores the real cycle count of the path it took. The checker analyses the same binary.

```bash
python3 fuzz_cost.py gen /tmp/fuzz --count 300 --seed 1
make BENCH_DIR=/tmp/fuzz
python3 fuzz_cost.py compare /tmp/fuzz      # fails if measured > predicted
```

Results on the RTL (two seeds, 600 programs):

| | |
|---|---|
| Programs where the processor took more cycles than predicted | **0 / 600** |
| Straight-line programs without a register shift: exact prediction | **100 %** (every one, to the cycle) |
| Straight-line programs, all (seed 2) | 72 / 100 exact; the 28 others all shift by a register whose amount the checker cannot know (read from memory or a pin), so it assumes the worst |
| Programs with branches: mean over-estimate | 11.8 cycles (the checker takes the worst path; the program ran one path) |

The first run also found an imprecision in the checker: a leaf function called twice in one segment looked like a loop, because a return went back to every call site. Calls to functions without anchors, deadlines or loops are now summarised by their worst-case cost and return to their own call site. A second imprecision: every register shift was counted at k = 31; the amount now comes from the register analysis when it is known.

CI runs 150 new random programs on every push (`.github/workflows/costmodel.yml`, seed = run number).
