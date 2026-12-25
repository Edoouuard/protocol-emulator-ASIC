#!/usr/bin/env python3
"""
Differential test of pinv_prove's processor model. SPDX-License-Identifier: Apache-2.0

pinv_prove has its own decoder and its own idea of what each instruction does.
Random programs run on the RTL of the chip and in the model; each one folds
every register into one word of memory, and the two words must be equal.

    python3 fuzz_isa.py --count 1000 --seed 1       (needs iverilog)
"""
import pathlib
import random
import re
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
R = [f"x{i}" for i in range(1, 16)]
C = [f"x{i}" for i in range(8, 16)]         # registers of the compressed instructions
RESULT, SCRATCH = 0x1F0, 0x1D0


def line(rnd, n):
    a, b, c = (rnd.choice(R) for _ in range(3))
    p, q = rnd.choice(C), rnd.choice(C)
    k = rnd.randrange(12)
    if k <= 2:
        return f"{rnd.choice(['add','sub','xor','or','and','sll','srl','sra','slt','sltu'])} {a}, {b}, {c}"
    if k <= 4:
        return f"{rnd.choice(['addi','xori','ori','andi','slti','sltiu'])} {a}, {b}, {rnd.randint(-2048, 2047)}"
    if k == 5:
        return f"{rnd.choice(['slli','srli','srai'])} {a}, {b}, {rnd.randint(0, 31)}"
    if k == 6:
        return f"{rnd.choice(['sub','xor','or','and'])} {p}, {p}, {q}"
    if k == 7:
        return rnd.choice([f"andi {p}, {p}, {rnd.randint(-32, 31)}", f"srli {p}, {p}, {rnd.randint(1, 31)}",
                           f"srai {p}, {p}, {rnd.randint(1, 31)}", f"addi {a}, {a}, {rnd.randint(-32, 31)}",
                           f"mv {a}, {b}", f"li {a}, {rnd.randint(-32, 31)}", f"lui {a}, {rnd.randint(1, 0xFFFFF)}",
                           f"auipc {a}, {rnd.randint(0, 0xFFFFF)}"])
    if k <= 9:
        size = rnd.choice(["b", "h", "w"])
        off = SCRATCH + rnd.randrange(0, 16, {"b": 1, "h": 2, "w": 4}[size])
        return f"s{size} {b}, {off}(x0)\n    l{size}{rnd.choice(['', 'u']) if size != 'w' else ''} {a}, {off}(x0)"
    if k == 10:
        op = rnd.choice(["beq", "bne", "blt", "bge", "bltu", "bgeu"])
        return f"{op} {a}, {rnd.choice([a, b])}, 8{n}f\n    addi {c}, {c}, 77\n8{n}:"
    return rnd.choice([f"beqz {p}, 8{n}f\n    xori {a}, {b}, 5\n8{n}:", f"bnez {p}, 8{n}f\n    xori {a}, {b}, 6\n8{n}:",
                       f"jal {a}, 8{n}f\n    li {b}, 1\n8{n}:", f"j 8{n}f\n    li {b}, 2\n8{n}:"])


def gen(out, count, seed):
    out = pathlib.Path(out)
    out.mkdir(parents=True, exist_ok=True)
    rnd = random.Random(seed)
    i = 0
    while i < count:
        s = ["    .globl _start", "_start:"]
        s += [f"    li {r}, {rnd.choice([rnd.getrandbits(32), rnd.getrandbits(5), 0xFFFFFFFF, 0x80000000])}" for r in R]
        s += [f"    sw x0, {SCRATCH + 4 * k}(x0)" for k in range(4)]
        s += ["    " + line(rnd, n) for n in range(20)]
        # fold: x1 = rotate(x1, 5) ^ x2, and so on; x2 is folded first, then used as a temporary
        s += [f"    sw x2, {SCRATCH}(x0)", "    slli x2, x1, 5", "    srli x1, x1, 27", "    or x1, x1, x2",
              f"    lw x2, {SCRATCH}(x0)", "    xor x1, x1, x2"]
        for r in R[2:]:
            s += ["    slli x2, x1, 5", "    srli x1, x1, 27", "    or x1, x1, x2", f"    xor x1, x1, {r}"]
        s += ["    ori x1, x1, 1", f"    sw x1, {RESULT}(x0)", "9:  j 9b"]
        f = out / f"p{i}"
        f.with_suffix(".S").write_text("\n".join(s) + "\n")
        subprocess.run(["riscv64-unknown-elf-gcc", "-march=rv32ec", "-mabi=ilp32e", "-nostdlib", "-nostartfiles",
                        "-Wl,-Ttext=0", "-Wl,--no-warn-rwx-segments", "-o", f.with_suffix(".elf"),
                        f.with_suffix(".S")], check=True)
        subprocess.run(["riscv64-unknown-elf-objcopy", "-O", "binary", f.with_suffix(".elf"), f.with_suffix(".bin")],
                       check=True)
        image = f.with_suffix(".bin").read_bytes()
        if len(image) > SCRATCH:                # rare: draw this program again
            continue
        i += 1
        image += bytes(512 - len(image))
        f.with_suffix(".hex").write_text("\n".join(
            f"{int.from_bytes(image[k:k + 4], 'little'):08x}" for k in range(0, 512, 4)))


def run_rtl(out, count):
    src = HERE.parent.parent / "src"
    subprocess.run(["iverilog", "-g2012", "-o", out / "sim", HERE / "isa_tb.v", *sorted(src.glob("*.v"))], check=True)
    log = subprocess.run(["vvp", out / "sim", f"+dir={out}", f"+count={count}"], capture_output=True, text=True).stdout
    return {int(n): v for n, v in re.findall(r"RESULT (\d+) (\w+)", log)}


def main():
    from pinv_prove import Device, Path, explore, word, bit
    o = dict(zip(sys.argv[1::2], sys.argv[2::2]))
    count, seed = int(o.get("--count", 1000)), int(o.get("--seed", 1))
    bad, ops = 0, 0
    with tempfile.TemporaryDirectory() as t:
        out = pathlib.Path(t)
        gen(out, count, seed)
        chip = run_rtl(out, count)
        for n in range(count):
            done, steps = explore(Path((out / f"p{n}.bin").read_bytes(), Device(64)))
            ops += steps
            model = word([bit(b, i) for b in done[0].mem[RESULT:RESULT + 4] for i in range(8)])
            if len(done) != 1 or chip.get(n) != f"{model:08x}":
                bad += 1
                print(f"FAIL program {n} (seed {seed}): chip {chip.get(n)}, model {model:08x}")
    print(f"{count} programs, {ops} instructions, {bad} difference(s)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
