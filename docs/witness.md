# The witness: a chip that testifies

PinV programs are small, and an AI agent can write them. That raises a question that has nothing to do with protocols: when the agent says "it works", how do you know?

Agents trained or scored on a result sometimes get the result without doing the work. They hard-code the expected answer, retry in silence until something passes, or edit the log. This is called reward hacking. Software logs do not settle it, because they live in the environment the agent controls.

PinV moves the log into hardware. A block called the witness records what happens on the chip and signs it. The program cannot read it, write it, stop it, or tell that it is there.

## A session

1. **Challenge.** The evaluator resets the chip and loads at least 16 secret random bytes. They go into the witness only, never into memory.
2. **Work.** The agent takes over: it loads programs, runs them, tries again. It keeps a log of what it loaded and of the receipts the chip sends.
3. **Audit.** The evaluator asks for the last receipt itself, then runs `tools/pinv_receipt.py` on the log.

```bash
python3 tools/pinv_receipt.py session.jsonl --challenge $SECRET \
    --allow spi_jedec.bin --proven --max-loads 3 --moved 1,2,3 --read 1
```

## What a receipt says

Every rise of LOAD sends 32 bytes on `uo[7]` (UART, 8N1, clk/16: 2.5 Mbaud at 40 MHz): 24 bytes of facts and an 8-byte tag. Numbers are little-endian and stop at their maximum.

| Byte | Fact |
|---|---|
| 0 | flags: challenged, locked, running, loaded, overflow; version in bits 7:5 |
| 1 | receipts sent before this one |
| 2 | programs loaded |
| 3 | waits that gave up (`SET_LIMIT`) |
| 4-5 | deadlines missed |
| 6-7 | input pins the program looked at (`PIN_IN` counts for all 16) |
| 8-9 | output pins that moved |
| 10-11 | input pins that moved |
| 12-15 | cycles run |
| 16-18 | PinV instructions completed |
| 19-21 | cycles in which an output changed |
| 22-23 | cycles in which an input changed |

Facts add up from the reset on, across programs. A locked program can be audited while it runs, without being disturbed. An unlocked one is restarted by the LOAD pulse.

## Why it cannot be faked

The witness keeps one running Ascon-p[12] sponge (the permutation of NIST SP 800-232). It absorbs the challenge, every byte of every program, and the facts of every receipt, in order. A tag is squeezed from it, and the sponge goes on from there. So each receipt vouches for the whole history since the challenge.

| Attempt | What gives it away |
|---|---|
| Claim that another program ran | tag |
| Hide a failed attempt, or an earlier receipt | tag |
| Edit a fact | tag |
| Reset the chip to erase the past | tag: the challenge is gone |
| Replay an old session | tag: the challenge is new each time |
| Print the expected answer without talking to the device | facts: the bus pins never moved, the input was never read |
| Get the right output with broken timing | facts: deadlines missed |
| Load a program that can miss a deadline | `--proven`: the timing proof is done again from the bytes |
| Print a constant after a real exchange | `--meets`: counterexample |

`test/test.py` plays each of these against the chip, except the last two, which are settled by proofs (`tools/prove_tests/run.py`).

Together with the proofs, this closes a chain: `pinv_check` and `pinv_prove` prove the exact bytes of a program, and the witness says that those bytes are the ones that were loaded.

## What is proven, what is tested

Proven formally, for any program and any use of the pins (`formal/pinv_witness.sby`, `top.sby`, `pinv_io.sby`):

- facts are never lowered or erased, except by a chip reset;
- every missed deadline, timeout, pin read and output movement is recorded, and every input movement while a program runs; an edge on time is never called a miss;
- the challenge never reaches the memory, and is refused once a program has been loaded;
- a program byte is absorbed, or the overflow flag is raised;
- the program cannot drive the witness pin;
- a rise of LOAD is always answered, locked or not, unless a receipt is already on its way.

Ten bugs injected on purpose are all caught. An independent review then found two holes that these proofs had missed, both fixed in RTL. What happened in the last cycle before LOAD stops a program was not recorded, nor was the move of the outputs to the idle state. And the first byte of a load that came at once after another could enter the sponge before the receipt between them: after 255 loads, an author could change that receipt and lie about that byte. `pinv_receipt.py` refuses such a log as well. The Ascon round is proven equal to the standard for every state (`formal/ascon_round.sby`). Tested, not proven: the end-to-end sessions, and the Python model of the sponge.

## What it does not prove

- **It convinces the evaluator, not a third party.** The secret that checks a receipt can also make one. Proving a session to someone who does not trust the evaluator would take a public-key signature.
- **Facts are not a verdict.** A program can toggle the bus, ignore the answer and print a constant, and its receipt is clean. That case is settled by a proof on the bytes, for every possible answer: `--meets`, see [proof.md](proof.md).
- **It knows its pins, not the world.** If the agent controls the wiring, it can put a fake device in front of the chip.
- **The log can stop early.** An agent can leave out what it did after a given receipt. That is why the evaluator must ask for the last one itself.
- **The challenge travels in clear on the loader pins.** The evaluator must load it before the agent has access.
- **Code is what was loaded.** A program that interprets data it receives later can behave in ways its image does not show.
- **No physical security.** Someone who opens or glitches the chip is out of scope. The key lives in flip-flops and disappears with the power.
- **The sponge mode is our own**, built on a standard permutation. It has not been reviewed by a cryptographer. The tag is 64 bits: enough against guessing in a live session.
- **It covers what runs on this chip.** It is a small demonstration of an idea, not a cure for reward hacking in general.

## Where this could go

The same block could sit beside any processor that runs code written by a model: a robot controller, a lab instrument, an accelerator running an evaluation. The pattern is always the same: the evaluator plants a secret, the hardware keeps the record, and the score is paid only on a valid receipt.
