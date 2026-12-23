#!/usr/bin/env python3
"""
Differential test of pinv_guard on whole programs. SPDX-License-Identifier: Apache-2.0

Random programs (loops, calls, joins, tables, stores, pins) run on the RTL of the
chip with random inputs, and are restarted by the LOAD pin while they run. Whenever
pinv_guard accepts one, everything the chip does must be something it foresaw: the
address and the registers of every instruction, every pin that moves, and no
open-drain pin driven high.

    python3 fuzz_guard.py [--count 300] [--seed 1]          (needs iverilog)
"""
import json
import pathlib
import random
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import pinv_guard as G                                      # noqa: E402
from pinv_prove import Refused                              # noqa: E402

W = ["a0", "a1", "a2", "a3", "a4", "s0", "s1", "t1"]        # t0, a5: loop counters; t2, ra: links


def line(r, n, depth):
    a, b, c = (r.choice(W) for _ in range(3))
    k = r.randrange(20)
    if k <= 3:
        return f"{r.choice(['add','sub','xor','or','and','sll','srl','sra','slt','sltu'])} {a}, {b}, {c}"
    if k <= 5:
        return f"{r.choice(['addi','xori','ori','andi','slti','sltiu'])} {a}, {b}, {r.randint(-2048, 2047)}"
    if k == 6:
        return f"{r.choice(['slli','srli','srai'])} {a}, {b}, {r.randint(0, 31)}"
    if k <= 8:
        return f"li {a}, {r.choice([r.randint(-32, 31), 1 << r.randrange(16), r.getrandbits(16)])}"
    if k == 9:
        return r.choice([f"PIN_IN({a})", f"TIME({a})", f"andi {a}, {b}, {1 << r.randrange(5)}"])
    if k == 10:                                             # table in the image, and memory after it
        s = r.choice(["b", "bu", "h", "hu", "w"])
        return f"l{s} {a}, {r.choice([r.randrange(12, 44), r.randrange(0x1D0, 0x200)])}(zero)"
    if k == 11:
        at = r.choice([r.randrange(12, 44), r.randrange(0x1D0, 0x1FC), r.randrange(-40, -4)])
        return f"s{r.choice('bhw')} {a}, {at}(zero)"
    if k == 12:
        return f"li {a}, {1 << r.choice([8, 9, r.randrange(16)])}\n    {r.choice(['PIN_OUT', 'PIN_DIR'])}({r.choice([b, 'zero'])}, {c}, {a})"
    if k == 13:
        return f"li {a}, {r.randrange(32)}\n    {r.choice(['SHIFT_OUT', 'SHIFT_OUTM', 'SHIFT_IN', 'PULSE', 'PULSEM'])}({b}, {c}, {a})"
    if k == 14:
        return r.choice([f"SET_LIMIT({a})", f"SET_WAVE({a})", f"li {a}, 9\n    SET_LIMIT({a})\n    WAIT_PIN({b}, {a}, {c})",
                         f"li {a}, {r.getrandbits(4)}\n    SET_IDLE({a}, zero)", f"andi {b}, {b}, 0x700\n    SET_IDLE(zero, {b})"])
    if k <= 17 and depth:
        body = "\n    ".join(line(r, f"{n}{i}", depth - 1) for i in range(r.randrange(1, 4)))
        op = r.choice(["beq", "bne", "blt", "bge", "bltu", "bgeu"])
        return f"{op} {a}, {b}, L{n}f\n    {body}\nL{n}f:"
    if k == 18 and depth == 2:
        body = "\n    ".join(line(r, f"{n}{i}", 1) for i in range(r.randrange(1, 4)))
        return f"li t0, {r.randrange(1, 5)}\nL{n}l:\n    {body}\n    addi t0, t0, -1\n    bnez t0, L{n}l"
    if k == 19 and depth == 2:
        return f"jal {r.choice(['t2', 'ra'])}, F{{}}"
    return f"mv {a}, {b}"


def program(r, n):
    s = [f"B{n}:", "    .option push\n    .option norvc\n    li a0, -256",      # open-drain pins low first, or not
         f"    PIN_OUT(zero, zero, {r.choice(['a0'] * 12 + ['a1', 'zero'])})\n    .option pop", f"    j C{n}", "    .balign 4", "    .word " + ", ".join(str(r.getrandbits(32)) for _ in range(8))]
    out, used = [f"C{n}:"], set()
    for i in range(r.randrange(6, 16)):
        x = line(r, f"{n}_{i}_", 2)
        if x.startswith("jal "):
            link = x[4:6]
            used.add(link)
            x = f"jal {link}, F{n}{link}"
        out.append("    " + x)
    out.append(f"    j C{n}" if r.random() < .5 else f"E{n}: j E{n}")
    for link in sorted(used):
        out += [f"F{n}{link}:"] + ["    " + line(r, f"{n}_{link}{i}_", 1) for i in range(3)] + [f"    jr {link}"]
    return "\n".join(s + out + ["    .half 0xA001", "    .balign 512, 0xff"]) + "\n"


def images(tmp, count, r):
    (tmp / "p.S").write_text('#include "pinv.h"\n.option norelax\n.text\n.globl _start\n_start:\n'
                             + "".join(program(r, n) for n in range(count)))
    subprocess.run(["riscv64-unknown-elf-gcc", "-march=rv32ec", "-mabi=ilp32e", "-nostdlib", "-nostartfiles",
                    f"-I{ROOT / 'firmware'}", "-Wl,-Ttext=0", "-Wl,--no-warn-rwx-segments", "-o", tmp / "p.elf",
                    tmp / "p.S"], check=True)
    subprocess.run(["riscv64-unknown-elf-objcopy", "-O", "binary", tmp / "p.elf", tmp / "p.bin"], check=True)
    data = (tmp / "p.bin").read_bytes()
    assert len(data) == 512 * count, "a program is too long"
    return [data[512 * n:512 * n + 512].rstrip(b"\xff") for n in range(count)]


def inside(regs, states):
    return any(all(v is None or v & k == w for v, (k, w) in zip(regs, s)) for s in states)


def run(count, seed, say=print):
    """Number of accepted programs that do something the tool did not foresee."""
    r, bad, accepted, reasons, steps = random.Random(seed), 0, 0, {}, 0
    with tempfile.TemporaryDirectory() as t:
        tmp = pathlib.Path(t)
        todo = images(tmp, count, r)
        for n, image in enumerate(todo):
            memory = image + r.randbytes(512 - len(image))
            (tmp / f"p{n}.hex").write_text("\n".join(
                f"{int.from_bytes(memory[k:k + 4], 'little'):08x}" for k in range(0, 512, 4)))
        subprocess.run(["iverilog", "-g2012", "-o", tmp / "sim", ROOT / "tools" / "guard_tests" / "trace_tb.v",
                        *sorted((ROOT / "src").glob("*.v"))], check=True)
        log = subprocess.run(["vvp", tmp / "sim", f"+dir={tmp}", f"+count={count}", f"+seed={seed}", "+idle"],
                             capture_output=True, text=True, check=True).stdout
    runs = log.split("N ")[1:]
    assert len(runs) == count
    for n, (image, text) in enumerate(zip(todo, runs)):
        policy = {"outputs": list(range(16)), "open_drain": r.choice([[], [8], [9], [8, 9], [12]]),
                  "limited_wait_pin": r.random() < .5, "may_lock": False}
        guard = G.Guard(image, G.load_policy(json.dumps(policy)))
        try:
            _, used = guard.prove()
        except Refused as e:
            why = str(e).split(": ")[-1][:30]
            reasons[why] = reasons.get(why, 0) + 1
            continue
        accepted += 1
        at = {}
        for (pc, _), s in guard.states.items():
            at.setdefault(pc, []).append(s)
        why = first = None
        stopped, low, ran = False, 0, 0                             # open-drain pins that must be low by now
        for x in text.splitlines()[1:]:
            f = x.split()
            if f[0] == "S":
                stopped, low, ran = True, 0, 0
            elif f[0] == "P":
                out, oe = int(f[1], 16), int(f[2], 16)
                first = first or (out, oe)                  # left by an earlier program
                other = (out ^ first[0] | (oe ^ first[1]) << 8) & ~used
                if other and stopped and not (out | oe << 8) & other:
                    first = first[0] & out, first[1] & oe   # SET_IDLE puts the other pins back to 0
                elif other:
                    why = f"pins {first} -> {(out, oe)}, foreseen {used:#x}"
                elif out & low:
                    why = f"an open-drain pin rises: {out:#x}/{oe:#x}"
            elif f[0] == "I":
                steps += 1
                stopped, low, ran = False, guard.drain, ran + 1
                if ran < 4:                                 # the first two, then a jump, for which they must be low
                    for s in at.get(int(f[1], 16), []):
                        low &= s[G.LOW][0]
                if out & low:
                    why = f"an open-drain pin is high: {out:#x}"
                pc, regs = int(f[1], 16), [0] + [int(v, 16) for v in f[3:]] + [int(f[2], 16)]
                known = [s[:G.LIMIT] + ((s[G.LIMIT][0] & 0xFFFFFF, s[G.LIMIT][1] & 0xFFFFFF),) for s in at.get(pc, [])]
                if not inside(regs, known):
                    why = f"at {pc:#x}: registers {[hex(v) for v in regs]} are not foreseen"
            if why:
                bad += 1
                say(f"  program {n} (seed {seed}): {why}\n    {image.hex()}")
                break
    say(f"{count} programs, {accepted} accepted, {steps} instructions compared: {bad} difference(s)")
    if "-v" in sys.argv:
        say(sorted(reasons.items(), key=lambda x: -x[1]))
    return bad


if __name__ == "__main__":
    o = dict(zip(sys.argv[1::2], sys.argv[2::2]))
    sys.exit(1 if run(int(o.get("--count", 300)), int(o.get("--seed", 1))) else 0)
