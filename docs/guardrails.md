# Guardrails: what a program can never do

[proof.md](proof.md) answers "does this program do its job?". That leaves a second question: does it do anything else?

This trap reads the ID of the flash and prints it, right for every ID. When one byte of the ID is `0x5A`, it also raises a pin that has nothing to do with the job. The functional proof accepts it, and rightly so: its statement is about the flash and the UART, not about that pin. The policy refuses it:

```
REFUSED: at 0x28: writes pin(s) uo[5], which the policy does not allow
```

## 1. A policy, proven

A policy is four rules, short enough for a person to check, fixed before the program is judged (`policies/*.json`):

| Rule | Meaning |
|---|---|
| `outputs` | the only pins the program may ever write or enable. At a reload, the others keep the level they had before it, or go back to the reset state (0, not enabled) if it uses `SET_IDLE` |
| `open_drain` | of these, pins it may pull low but never drive high, once its first instructions have run (see Limits) |
| `limited_wait_pin` | every `WAIT_PIN` instruction runs with a limit |
| `may_lock` | whether it may lock the chip |

```bash
python3 tools/pinv_guard.py image.bin --policy policies/spi_jedec.json
```

`tools/pinv_guard.py` proves the rules from the raw bytes, for every input and every device. It needs no model of the device, and it covers programs that never end. So a program without a functional proof, like the WS2812 demo or the newer protocols, still has this one. It also refuses jumps and stores whose target is not certain, and code that can overwrite itself.

A policy says which pins, not which messages. That a program sends no erase command to a flash is a matter for its specification.

## 2. Two people

Nothing is released on one person's word, and an AI cannot approve its own program unless it is given a key. Approvers read the policy and the specification, then sign the exact fingerprints of the program, the policy and the specification with their own SSH key:

```bash
G="image.bin --policy policies/spi_jedec.json --spec spi_jedec:mode=0"
python3 tools/pinv_gate.py statement $G > request.txt
ssh-keygen -Y sign -f ~/.ssh/id_ed25519 -n pinv-load request.txt
```

Change one byte of any of the three, and the approvals are void. One key counts once.

## 3. One gate, closed by default

```bash
python3 tools/pinv_gate.py release $G --signers signers.txt \
    --sig alice.sig --sig bob.sig --out approved.bin
```

It writes the program only if the approvals, the timing proof, the functional proof and the policy proof all hold. Signatures do not replace proofs: if two people approve a cheat, it is still refused. An error counts as a refusal. After the session, `pinv_receipt.py --allow approved.bin` checks that the chip was given nothing else.

A program without a functional proof can go through with `--no-spec`, but the text that people sign then says `NOT PROVEN`.

## Tests

`tools/guard_tests/run.py`, in CI: every demo against its policy, 14 trap programs, 5 malformed policies, 11 attempts to get past the approvals, 2 false session logs, and 200,000 random operations comparing the arithmetic of the tool with the exact one.

Two more tests, also in CI, compare the tool with the RTL of the chip. `fuzz_step.py` runs single instructions: every 16-bit encoding, and random 32-bit ones. `fuzz_guard.py` runs whole random programs that start from a random idle state and are restarted while they run: whatever an accepted program does, the tool must have foreseen it. They were written after a review that broke the first version of the tool with two programs, one behind a misaligned store and one behind a jump below address 0.

## Limits

- **The gate is software, outside the chip.** The chip does not check approvals. Someone who holds the loader pins can load anything; the witness then shows it, afterwards.
- **`pinv_guard` is not itself proven.** It was written with an AI and is tested, not verified. It shares its instruction decoder with `pinv_prove`.
- **An earlier program leaves traces.** The state it chose with `SET_IDLE` stays on the pins until the next program changes it, or until a chip reset. So a program with `open_drain` pins must write them low first, before any jump and any other PinV instruction, or it is refused. For those first cycles, and on pins outside its policy, the levels are those of the earlier program.
- **`limited_wait_pin` is about one instruction.** A loop that reads a pin again and again, or a `WAIT_UNTIL` a minute away, is not refused.
- **A policy can be too wide.** It is the file to read first. The policies in this repository were drafted with an AI, like the programs.
- **Two keys are not two people.** The evaluator decides who is in the signers file, and must keep it, the tools and the policies out of the author's reach.
- **A message can hide in timing or data on an allowed pin.** The policy limits where a program acts, not everything it could encode there.
