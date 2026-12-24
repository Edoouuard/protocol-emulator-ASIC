# The judge is a proof

PinV programs can be written by an AI agent. An AI can be wrong, can cheat, and can hide its reasoning. So no AI has a say in the verdict here, and neither does anything the author claims, logs or explains. The input of the judge is the program itself, byte for byte. Its output is a theorem or a counterexample.

```bash
python3 tools/pinv_prove.py image.bin --spec spi_jedec --param mode=0
```

## Why tests are not enough

This program talks to the flash correctly, throws the answer away, and prints the ID everyone uses in tests. Its timing is perfect. It passes the end-to-end test. Its receipt from the witness is clean, because it did move the pins and did read the input (`test_cheat_needs_a_proof`).

The proof refuses it in a second:

```
REFUSED: COUNTEREXAMPLE (every ID): with id = 0xef4010, the program prints b'\xef@\x18'
```

A test asks "is it right for this ID?". The proof asks "is there any ID for which it is wrong?", over all 16,777,216 of them at once.

## How it works

1. **Timing.** `pinv_check` proves from the bytes that no deadline is missed. Certificates supplied by the author are not used.
2. **Function.** The program runs with unknowns in place of the answers of the outside world. Every path is followed. What an earlier program left in the registers and on the pins is unknown too.
3. **Verdict.** For each path, the question "can this path be taken with a wrong output?" goes to two independent solvers, Z3 and Yices. Both must answer that it is impossible.

What the tool does not understand, it refuses.

## What is proven

| Specification | Statement | Programs |
|---|---|---|
| [`specs/spi_jedec.py`](../specs/spi_jedec.py) | For every flash ID, the program sends the right command in one selection and prints exactly the ID received | SPI modes 0 to 3 |
| [`specs/i2c_read.py`](../specs/i2c_read.py) | For every register value, device present or not, and a clock wait giving up at any moment: prints the value, `!` or `#`, as it should | standard and fast mode, 96 paths each |
| [`specs/uart_echo.py`](../specs/uart_echo.py) | Prints the greeting, then echoes every byte for ever, if the terminal waits for the echo before it sends the next one: the program cannot listen while it sends. By induction: one more byte is echoed after any number of others | normal and locked |

Not covered: `ws2812.S` and `spi_firewall.S`. They have a timing proof and tests, no functional proof yet.

## It found a bug that the tests had missed

The I2C program was meant to print `#` if the bus stalled. Every bit read the pins with `PIN_IN`, which also clears the timeout flag. So if a device held the clock past the limit and then let go, the program forgot about it. All the tests passed. The proof answered with a counterexample. It was then reproduced on the RTL (`test_i2c_bus_stall`), fixed, and proven.

## With the witness

The proof is about bytes. The witness ([witness.md](witness.md)) says which bytes the chip was given. One command joins them:

```bash
python3 tools/pinv_receipt.py session.jsonl --challenge $SECRET --proven --meets spi_jedec:mode=0
```

It accepts only if the receipts are authentic, every program loaded has proven timing, and the last one is proven to do its job for every input.

## What you still have to trust

A proof moves trust, it does not remove it. Here is what is left, and what was done about it.

| Trusted | Why it is reasonable, and what is missing |
|---|---|
| **The specification** | It must say what you want. This is the one file a person has to read: 60 to 95 lines each. If it is wrong, the proof proves the wrong thing |
| The judge itself, `pinv_prove.py` | Written with an AI, like the rest. So it is tested against things that do not lie: 1,000 random programs (108,281 instructions) give the same result in its model and on the RTL of the chip, and 19 cheating or broken programs are all refused. CI repeats this with new programs. It is evidence, not a proof of the judge |
| The cost model of `pinv_check` | Measured on the RTL, not proven. Random programs never took longer than predicted |
| The two solvers | Independent of each other and widely used. They must agree. Their answers are not exported as separately checkable certificates |
| The device model | The device answers before the chip samples, and behaves as the specification says. Minimum bus times (set-up, hold, clock rate) are not checked: a program too fast for a real device can be proven. The I2C bus is taken as free when the program has released both lines |
| PicoRV32, the synthesis tools, the foundry | The core is reused, not re-proven. Gate-level tests run on the final netlist |

The hardware side has its own proofs (`make -C formal`): the timing contract of the pin unit, the witness, and its Ascon round, which is proven equal to the tables of NIST SP 800-232 for every state.

You do not have to believe the person or the AI that wrote this page. Run the commands.
