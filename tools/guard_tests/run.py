#!/usr/bin/env python3
"""
Tests of pinv_guard and pinv_gate. SPDX-License-Identifier: Apache-2.0

Every demo must satisfy its policy. Every trap must be refused, for the
expected reason. Two traps are PROVEN by pinv_prove first: they do their job
for every input, and something else as well.                python3 run.py
"""
import pathlib
import random
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "tools" / "prove_tests")]
import pinv_gate                                            # noqa: E402
import pinv_guard as G                                      # noqa: E402
from pinv_prove import Refused, alu as exact                # noqa: E402
from run import PRINT, build, verdict                       # noqa: E402

PROGRAMS = ROOT / "test" / "programs"
UART_INIT = "    call uart_init\n"
TRAPS = [
    # program, what it does, text replaced, by what, expected refusal, passes pinv_prove?
    ("spi_jedec", "raises a hidden pin when a byte of the ID is 0x5A", PRINT,
     "    li   a1, 0x5A\n    bne  a0, a1, 7f\n    li   a1, 32\n    PIN_OUT(zero, a1, a1)\n7:  call uart_tx\n",
     "uo[5], which the policy does not allow", True),
    ("i2c_read", "drives SDA high against the device", "    SET_LIMIT(a0)\n",
     "    SET_LIMIT(a0)\n    PIN_OUT(zero, a1, a1)\n", "open-drain pin(s) uio[0] high", None),
    ("i2c_read", "waits for ever on a dead bus", "    SET_LIMIT(a0)\n", "", "without a limit", None),
    ("uart_echo", "locks the chip when it receives a secret letter", "    call uart_rx\n    call uart_tx\n",
     "    call uart_rx\n    li   a1, 'q'\n    bne  a0, a1, 7f\n    LOCK\n7:  call uart_tx\n", "lock the chip", True),
    ("uart_echo", "leaves another pin high after itself", UART_INIT,
     UART_INIT + "    li   t0, 3\n    SET_IDLE(t0, zero)\n", "idle level of pin(s) uo[1]", None),
    ("uart_echo", "lets its input choose the pin", "    call uart_rx\n    call uart_tx\n",
     "    call uart_rx\n    PIN_OUT(zero, a0, a0)\n    call uart_tx\n", "the policy does not allow", None),
    ("uart_echo", "lets its input choose the pin of a pulse", "    call uart_rx\n    call uart_tx\n",
     "    call uart_rx\n    PULSE(zero, a0, a0)\n    call uart_tx\n", "not certain", None),
    ("uart_echo", "jumps where its input says", "    call uart_rx\n    call uart_tx\n",
     "    call uart_rx\n    jr   a0\n", "target is not certain", None),
    ("uart_echo", "rewrites its own code", UART_INIT, UART_INIT + "    sw   zero, 0(zero)\n",
     "overwrite its own instructions", None),
    ("uart_echo", "writes where its input says", "    call uart_rx\n    call uart_tx\n",
     "    call uart_rx\n    sb   a0, 0(a0)\n    call uart_tx\n", "address that is not certain", None),
]
GOOD = '{"outputs": [0], "open_drain": [], "bounded_waits": false, "may_lock": false}'
BAD_POLICIES = [
    ("a missing rule", GOOD.replace(', "may_lock": false', "")),
    ("a misspelt rule", GOOD.replace("may_lock", "maylock")),
    ("a rule given twice", GOOD.replace("}", ', "may_lock": true}')),
    ("a pin that does not exist", GOOD.replace("[0]", "[0, 16]")),
    ("not JSON", "outputs: all"),
]


def policy(name):
    return (ROOT / "policies" / f"{name}.json").read_text()


def refusal(f, *a, **k):
    try:
        f(*a, **k)
    except Refused as e:
        return str(e)
    return None


def fuzz(n=200000, seed=1):
    """The abstract arithmetic must contain every exact result."""
    rnd, words = random.Random(seed), (0, 1, 31, 0x80000000, 0xFFFFFFFF)
    for _ in range(n):
        op = rnd.choice(["add", "sub", "xor", "or", "and", "sll", "srl", "sra", "slt", "sltu"])
        x, y = (rnd.choice(words) if rnd.random() < .3 else rnd.getrandbits(32) for _ in "ab")
        ka, kb = (rnd.choice((G.M32, 0, rnd.getrandbits(32), rnd.getrandbits(32) | rnd.getrandbits(32))) for _ in "ab")
        k, v = G.alu(op, (ka, x & ka), (kb, y & kb))
        if v & ~k or exact(op, x, y) & k != v:
            return f"{op} {x:#x} {y:#x} known {ka:#x} {kb:#x}"
    return None


def gate_tests(tmp, report):
    image, pol = (PROGRAMS / "spi_jedec_mode0.bin").read_bytes(), policy("spi_jedec").encode()
    spec = "spi_jedec:mode=0"
    for who in ("alice", "bob", "mallory"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", who, "-f", tmp / who], check=True)
    pub = {w: " ".join((tmp / f"{w}.pub").read_text().split()[:2]) for w in ("alice", "bob", "mallory")}
    signers = f"alice {pub['alice']}\nbob {pub['bob']}\n"

    def sign(who, message, tag, namespace="pinv-load"):
        f = tmp / f"{who}-{tag}"
        f.write_bytes(message)
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", tmp / who, "-n", namespace, f],
                       check=True, capture_output=True)
        return f"{f}.sig"

    this = pinv_gate.statement(image, pol, spec)
    a, b, m = (sign(w, this, "ok") for w in ("alice", "bob", "mallory"))
    wide = policy("spi_firewall").encode()
    quiet = dict(say=lambda *_: None)
    R = pinv_gate.release
    report("two people approve a proven program", refusal(R, image, pol, spec, signers, [a, b], 2, **quiet), None)
    for what, args, want in (
        ("one approval only", (image, pol, spec, signers, [a], 2), "1 valid"),
        ("the same person twice", (image, pol, spec, signers, [a, a, sign("alice", this, "again")], 2), "1 valid"),
        ("an unknown signer", (image, pol, spec, signers, [a, m], 2), "1 valid"),
        ("one key under two names", (image, pol, spec, signers + f"carol {pub['alice']}\n", [a, b], 2), "same key"),
        ("the program changed after approval", (image + b"\0", pol, spec, signers, [a, b], 2), "0 valid"),
        ("a wider policy after approval", (image, wide, spec, signers, [a, b], 2), "0 valid"),
        ("another specification after approval", (image, pol, None, signers, [a, b], 2), "0 valid"),
        ("a signature made for something else", (image, pol, spec, signers, [a, sign("bob", this, "git", "git")], 2), "1 valid"),
        ("no approval asked for", (image, pol, spec, signers, [], 0), "at least one"),
    ):
        report(what, refusal(R, *args, **quiet), want)
    # People can be wrong or fooled: two signatures do not replace a proof.
    cheat = (PROGRAMS / "cheat_spi_hardcoded.bin").read_bytes()
    text = pinv_gate.statement(cheat, pol, spec)
    report("two people approve a cheat", refusal(R, cheat, pol, spec, signers,
           [sign("alice", text, "cheat"), sign("bob", text, "cheat")], 2, **quiet), "COUNTEREXAMPLE")
    # From the command line: nothing is written unless everything holds.
    (tmp / "signers").write_text(signers)
    for sigs, code in (([a], 1), ([a, b], 0)):
        out = tmp / "approved.bin"
        r = subprocess.run([sys.executable, ROOT / "tools" / "pinv_gate.py", "release", PROGRAMS / "spi_jedec_mode0.bin",
                            "--policy", ROOT / "policies" / "spi_jedec.json", "--spec", spec, "--signers", tmp / "signers",
                            "--out", out, *[x for s in sigs for x in ("--sig", s)]], capture_output=True, text=True)
        good = r.returncode == code and out.exists() == (code == 0) and (code or out.read_bytes() == image)
        report(f"command line, {len(sigs)} approval(s)", None if good else r.stdout + r.stderr, None)


def main():
    fails = 0

    def report(what, got, want):
        nonlocal fails
        bad = got is not None if want is None else got is None or want not in got
        fails += bad
        print(f"{'FAIL' if bad else 'ok  '} {what}: {got or 'accepted'}", flush=True)

    for f in sorted(PROGRAMS.glob("*.bin")):
        if not f.stem.startswith("cheat"):
            name = next(p for p in (f.stem, f.stem.split("_mode")[0], f.stem.replace("_fast", ""), f.stem.replace("_wrong", ""))
                        if (ROOT / "policies" / f"{p}.json").exists())
            report(f.name, refusal(G.guard, f.read_bytes(), policy(name)), None)
    report("abstract arithmetic, 200,000 random operations", fuzz(), None)
    image = (PROGRAMS / "uart_echo.bin").read_bytes()
    for what, text in BAD_POLICIES:
        report(f"policy with {what}", refusal(G.guard, image, text), "policy:")
    with tempfile.TemporaryDirectory() as t:
        tmp = pathlib.Path(t)
        for name, what, old, new, want, passes in TRAPS:
            trap = build(tmp, name, (old, new))
            if passes:
                good, why = verdict(trap, name)
                report(f"trap, {name}, {what}, functional proof", None if good else why, None)
            report(f"trap, {name}, {what}, policy", refusal(G.guard, trap, policy(name)), want)
        gate_tests(tmp, report)
    print(f"{fails} failure(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
