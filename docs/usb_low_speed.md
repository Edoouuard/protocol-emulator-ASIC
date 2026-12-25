# Low-speed USB on PinV: what works, what is missing

Short answer: PinV can transmit low-speed USB packets and record incoming ones. It cannot be a compliant device, because it cannot decode a packet and check its CRC in time to answer. No USB program is shipped. The step sizes below come from scratch loops given to `pinv_check`, not from a tested USB program; the USB figures are quoted from the USB 2.0 specification from memory and should be checked before anyone builds on them.

**Bit rate.** 1.5 Mbit/s is 26.7 cycles per bit at 40 MHz. A step of 27 is 1.2 % slow, inside the 1.5 % a low-speed device may be off, with little left for the clock itself. At 39 MHz a step of 26 is exact, and the chip clock comes from the demo board, so it can be chosen.

**What works on the current circuit**

| Part | How | Smallest step proven |
|---|---|---|
| Both lines change in the same cycle | one `PIN_OUT` with a two-bit mask | |
| Send a packet, stuffed and NRZI-encoded in advance (2 bits per symbol, SE0 included) | `WAIT_TICK`, `PIN_OUT`, shift; loop unrolled by 5 | 24 cycles, so 26 fits (loading the next word not included; it takes the place of a shift) |
| Record one line, raw | `SHIFT_IN` in a loop | 15 cycles |

**What does not**

| Part | Smallest step proven |
|---|---|
| Record, undo NRZI and count ones, bit by bit | 37 cycles |
| The same with a CRC step | 54 cycles |

These loops do not even remove the stuffed bits or detect the end of packet, and 26 cycles are available. Decoding afterwards does not work either: a device must start its answer about 7 bit times after the end of a packet, some 180 cycles, and a data packet has about 100 bits to decode.

There is a partial way out. The raw form of a token for a given address is fixed, so it could be computed in advance and compared as a whole. Data packets would then be acknowledged before their CRC is checked, which is not compliant. The descriptors would also have to fit in 512 bytes with the program.

**The smallest addition.** One instruction: a `SHIFT_IN` that compares the line with its previous level (NRZI), drops the bit that follows six ones, and leaves a marker so the program can tell when it has 8 bits. That is about four flip-flops of state and one funct7 code. It leaves about 88 of the 208 cycles of a byte for everything else. A CRC-16 step by table, 4 bits at a time, should take about 60. This is an estimate, not a proof. A second instruction, one CRC step on a byte, would give a real margin.

**10 Mbit/s Ethernet** is out of reach by a wide margin: a bit lasts 4 cycles, and one PinV instruction takes 6.
