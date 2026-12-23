#!/usr/bin/env python3
"""
Differential test of the deadlines of pinv_check. SPDX-License-Identifier: Apache-2.0

fuzz_cost.py tests how long the code takes. This one tests how far away the tool
thinks a deadline is: random programs with several anchors, timers, branches, calls
and arithmetic on times that can wrap around the counter. Whenever the timing of a
program is PROVEN, it must not miss one deadline on the RTL.

    python3 fuzz_deadline.py [--count 200] [--seed 1]      (needs iverilog)
"""
import pathlib
import random
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE.parent / "guard_tests")]
from fuzz_guard import ROOT                                 # noqa: E402
from pinv_prove import Refused, prove_timing                # noqa: E402

W = ["a0", "a1", "a2", "a3", "s0"]                          # s1: a time, t0: the deadline, t1: a constant
BIG = 0x7FFFFFFF


def work(r, n):
    a, b, c = (r.choice(W) for _ in range(3))
    k = r.randrange(9)
    if k <= 2:
        return f"{r.choice(['add', 'sub', 'xor', 'or', 'sll', 'srl', 'sra', 'slt'])} {a}, {b}, {c}"
    if k == 3:
        return f"slli {a}, {b}, {r.randrange(32)}"
    if k == 4:
        return f"PIN_IN({a})\n    andi {a}, {a}, 1\n    beqz {a}, W{n}\n    srai {b}, {b}, {r.randrange(32)}\nW{n}:"
    if k == 5:
        return f"lbu {a}, {r.randrange(4, 36)}(zero)"
    if k == 6:
        return f"sw {a}, {r.randrange(0x1D0, 0x1F0) & ~3}(zero)"
    if k == 7:
        return f"call F{n.split('_')[0]}"
    return f"li {a}, {r.getrandbits(16)}"


def move(r, off):
    """Add `off` to t0, sometimes the long way round the counter."""
    k = r.randrange(6)
    if k <= 2:
        return [f"addi t0, t0, {off}"]
    if k == 3:                                              # off + 2^32, or off + 2^32 - something
        return [f"li t1, {BIG}", "add t0, t0, t1", "add t0, t0, t1", f"addi t0, t0, {off + r.choice([2, 2, 1, 0])}"]
    if k == 4:
        return [f"li t1, {-off & 0xFFFFFFFF}", "sub t0, t0, t1"]
    return [f"li t1, {off}", f"PIN_IN(a0)\n    andi a0, a0, 2\n    beqz a0, 9f\n    li t1, {r.randrange(20, 300)}\n9:  add t0, t0, t1"]


def segment(r, n):
    off, pre, post = r.randrange(15, 350), [], []
    for i in range(r.randrange(0, 7)):
        (pre if r.random() < .5 else post).append(work(r, f"{n}{i}"))
    k = r.randrange(5)
    start = r.choice([["TIME(t0)"], ["TIME(t0)"], ["li t1, 99", "SET_LIMIT(t1)", "li t1, 4", "WAIT_PIN(t0, t1, t1)"], []])
    out = start + pre + move(r, off) + post
    if k <= 1:
        return out + [f"WAIT_UNTIL({r.choice(['zero', 't0', 's1'])}, t0)"]
    step = r.randrange(6, 200)
    out += [f"li t1, {step + r.choice([0, 0x10000])}", "SET_TIMER(t0, t1)"]
    out += [r.choice(["WAIT_TICK(t0)", "WAIT_TICK(zero)", "SHIFT_OUT(a0, a0, zero)", "SHIFT_INM(a1, a1, zero)",
                      "PULSE(a0, a0, zero)"])]
    if k == 2:
        out += [f"li t2, {r.randrange(1, 6)}", f"L{n}:", "SHIFT_OUT(a0, a0, zero)", "addi t2, t2, -1", f"bnez t2, L{n}"]
    return out + [work(r, f"{n}x") for _ in range(r.randrange(2))] + r.choice([[], ["WAIT_TICK(zero)"]])


def program(r, n):
    s = [f"B{n}: j C{n}", ".balign 4", ".word 1, 2, 3, 4, 5, 6, 7, 8", f"C{n}:"]
    for i in range(r.randrange(1, 4)):
        s += segment(r, f"{n}_{i}_")
    s += [f"j C{n}", f"F{n}: " + r.choice(["nop", "xor a0, a0, a1", "srl a2, a2, a3"]), "ret", ".balign 512, 0xff"]
    return "\n    ".join(s) + "\n"


def run(count, seed, say=print):
    r, bad, proven = random.Random(seed), 0, 0
    with tempfile.TemporaryDirectory() as t:
        t = pathlib.Path(t)
        (t / "p.S").write_text('#include "pinv.h"\n.option norelax\n.text\n.globl _start\n_start:\n'
                               + "".join(program(r, n) for n in range(count)))
        subprocess.run(["riscv64-unknown-elf-gcc", "-march=rv32ec", "-mabi=ilp32e", "-nostdlib", "-nostartfiles",
                        f"-I{ROOT / 'firmware'}", "-Wl,-Ttext=0", "-Wl,--no-warn-rwx-segments", "-o", t / "p.elf",
                        t / "p.S"], check=True)
        subprocess.run(["riscv64-unknown-elf-objcopy", "-O", "binary", t / "p.elf", t / "p.bin"], check=True)
        data = (t / "p.bin").read_bytes()
        assert len(data) == 512 * count
        todo = [data[512 * n:512 * n + 512].rstrip(b"\xff") for n in range(count)]
        for n, image in enumerate(todo):
            m = image + bytes(512 - len(image))
            (t / f"p{n}.hex").write_text("\n".join(f"{int.from_bytes(m[k:k + 4], 'little'):08x}" for k in range(0, 512, 4)))
        subprocess.run(["iverilog", "-g2012", "-o", t / "sim", ROOT / "tools" / "guard_tests" / "trace_tb.v",
                        *sorted((ROOT / "src").glob("*.v"))], check=True)
        log = subprocess.run(["vvp", t / "sim", f"+dir={t}", f"+count={count}", f"+seed={seed}"],
                             capture_output=True, text=True, check=True).stdout
    late = 0
    for n, (image, text) in enumerate(zip(todo, log.split("N ")[1:])):
        missed = [x for x in text.splitlines() if x.startswith("M")]
        late += bool(missed)
        try:
            prove_timing(image)
        except Refused:
            continue
        proven += 1
        if missed:
            bad += 1
            say(f"  program {n} (seed {seed}) is PROVEN and misses {len(missed)} deadline(s), {missed[0]}\n    {image.hex()}")
    say(f"{count} programs, {proven} proven, {late} miss a deadline on the chip: {bad} of them proven")
    return bad


if __name__ == "__main__":
    o = dict(zip(sys.argv[1::2], sys.argv[2::2]))
    sys.exit(1 if run(int(o.get("--count", 200)), int(o.get("--seed", 1))) else 0)
