#!/usr/bin/env python3
"""
Differential test of pinv_check's cost model against the RTL.
SPDX-License-Identifier: Apache-2.0

The checker's guarantee rests on one claim it cannot prove by itself: the
worst-case cycle count it computes for a segment is never below what the
processor really takes. This script tests that claim on random programs.

Each program:
    random register values
    TIME(t0)                          anchor
    <random code>                     ALU, compressed and 32-bit, shifts by an
                                      immediate or a register, loads, stores,
                                      forward branches taken or not, jumps,
                                      calls to leaf functions, PinV
                                      instructions, misaligned code
    WAIT_UNTIL(t1, t0)                deadline = anchor + 0: always late, so it
                                      decides on arrival and returns that time
    store t1 - t0 at 0x1F0            the real cycle count of the path taken

The checker analyses the same binary and gives its worst case for that
deadline. Soundness requires measured <= predicted on every program. For
programs with no branch (one path), the model is exact if they are equal.

    python3 fuzz_cost.py gen /tmp/fuzz [--count 300] [--seed 1]
    make BENCH_DIR=/tmp/fuzz              # runs them on the RTL
    python3 fuzz_cost.py compare /tmp/fuzz
"""
import argparse
import json
import os
import random
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FW = os.path.join(HERE, "..", "..", "firmware")
CHECK = os.path.join(HERE, "..", "pinv_check.py")
CC = "riscv64-unknown-elf-gcc"

WORK = ["t1", "t2", "s0", "s1", "a0", "a1", "a2", "a3"]   # t0 = anchor, a4 = data base, a5 = result
R32 = ".option push\n.option norvc\n{}\n.option pop"


def rnd_op(r, depth_ok=True):
    """One random straight-line instruction (or a short group)."""
    d, s1, s2 = r.choice(WORK), r.choice(WORK), r.choice(WORK)
    k = r.randrange(0, 32)
    imm = r.randrange(-2048, 2048)
    opts = [
        f"addi {d}, {s1}, {imm}", f"c.addi {d}, {r.randrange(1, 31)}" if d in ("s0", "s1", "a0", "a1", "a2", "a3") else f"addi {d}, {d}, 1",
        R32.format(f"addi {d}, {s1}, {imm}"),
        f"add {d}, {s1}, {s2}", f"sub {d}, {s1}, {s2}", f"xor {d}, {s1}, {s2}", f"and {d}, {s1}, {s2}",
        f"or {d}, {s1}, {s2}", f"slt {d}, {s1}, {s2}", f"sltu {d}, {s1}, {s2}",
        f"andi {d}, {s1}, {imm}", f"ori {d}, {s1}, {imm}", f"xori {d}, {s1}, {imm}", f"slti {d}, {s1}, {imm}",
        f"lui {d}, {r.randrange(1, 1 << 20)}", f"mv {d}, {s1}",
        R32.format(f"add {d}, {s1}, {s2}"),
        f"slli {d}, {s1}, {k}", f"srli {d}, {s1}, {k}", f"srai {d}, {s1}, {k}",
        R32.format(f"slli {d}, {s1}, {k}"),
        f"sll {d}, {s1}, {s2}", f"srl {d}, {s1}, {s2}", f"sra {d}, {s1}, {s2}",
        f"lw {d}, {4 * r.randrange(0, 12)}(a4)", f"lbu {d}, {r.randrange(0, 48)}(a4)",
        f"lh {d}, {2 * r.randrange(0, 24)}(a4)",
        f"sw {s1}, {4 * r.randrange(0, 12)}(a4)", f"sb {s1}, {r.randrange(0, 48)}(a4)",
        f"sh {s1}, {2 * r.randrange(0, 24)}(a4)",
        "PIN_OUT(zero, zero, zero)", f"PIN_IN({d})", "PIN_DIR(zero, zero, zero)",
        f"SET_WAVE({s1})",
    ]
    return r.choice(opts)


def rnd_block(r, n, labels, leaves, allow_branch=True):
    out = []
    i = 0
    while i < n:
        x = r.random()
        if allow_branch and x < 0.12 and i < n - 2:
            # forward branch over a few instructions, taken or not depending on data
            lab = f"L{next(labels)}"
            br = r.choice(["beq", "bne", "blt", "bge", "bltu", "bgeu"])
            a, b = r.choice(WORK), r.choice(WORK + ["zero"])
            out.append(R32.format(f"{br} {a}, {b}, {lab}") if r.random() < 0.5 else f"{br} {a}, {b}, {lab}")
            m = r.randrange(1, 5)
            out += [rnd_op(r) for _ in range(m)]
            out.append(f"{lab}:")
            i += m + 1
        elif allow_branch and x < 0.16 and i < n - 2:
            lab = f"L{next(labels)}"
            out.append(R32.format(f"jal zero, {lab}") if r.random() < 0.5 else f"j {lab}")
            out += [rnd_op(r) for _ in range(r.randrange(0, 3))]   # skipped code
            out.append(f"{lab}:")
            i += 1
        elif leaves and x < 0.20:
            out.append(R32.format(f"jal ra, {r.choice(leaves)}") if r.random() < 0.5 else f"call {r.choice(leaves)}")
            i += 1
        else:
            out.append(rnd_op(r))
            i += 1
        if r.random() < 0.08:
            out.append("c.nop")                       # shifts the alignment of what follows
    return out


def gen_program(r, branchy):
    counter = iter(range(10 ** 6))
    leaves = [f"leaf{j}" for j in range(r.randrange(0, 3))] if branchy else []
    lines = ['#include "pinv.h"', ".section .text.start", ".globl _start", "_start:",
             "li a4, 0x1C0"]
    lines += [f"li {w}, {r.randrange(-(1 << 31), 1 << 31)}" for w in WORK]
    if r.random() < 0.5:
        lines.append("c.nop")
    lines.append("TIME(t0)")
    lines += rnd_block(r, r.randrange(4, 28), counter, leaves, allow_branch=branchy)
    lines += ["WAIT_UNTIL(t1, t0)", "sub t1, t1, t0", "li a5, 0x1F0", "sw t1, 0(a5)", "1: j 1b"]
    for lf in leaves:
        lines.append(f"{lf}:")
        lines += rnd_block(r, r.randrange(1, 6), counter, [], allow_branch=True)
        lines.append("ret" if r.random() < 0.5 else R32.format("jalr zero, 0(ra)"))
    return "\n".join(lines) + "\n"


def gen(d, count, seed):
    os.makedirs(d, exist_ok=True)
    r = random.Random(seed)
    jobs = []
    while len(jobs) < count:
        n = len(jobs)
        branchy = n % 3 != 0                         # a third straight-line, to test exactness
        src, elf, bin_ = (os.path.join(d, f"f{n}.{e}") for e in ("S", "elf", "bin"))
        open(src, "w").write(gen_program(r, branchy))
        cc = subprocess.run([CC, "-march=rv32ec", "-mabi=ilp32e", "-nostdlib", "-nostartfiles",
                             f"-I{FW}", "-T", os.path.join(FW, "link.ld"), "-Wl,--no-warn-rwx-segments",
                             "-o", elf, src], capture_output=True, text=True)
        if cc.returncode:
            sys.exit(cc.stderr)
        subprocess.run(["riscv64-unknown-elf-objcopy", "-O", "binary", elf, bin_], check=True)
        if os.path.getsize(bin_) > 0x1C0:
            continue
        rep = os.path.join(d, f"f{n}.json")
        subprocess.run([sys.executable, CHECK, elf, "--json", rep], capture_output=True)
        res = json.load(open(rep))[elf]
        lst = res["deadlines"]["list"]
        others = [e for e in res["errors"] if "can be missed" not in e]
        if len(lst) != 1 or others:
            sys.exit(f"{src}: checker could not analyse it: {others or res['deadlines']}")
        jobs.append({"name": f"f{n}", "bin": bin_, "predicted": lst[0]["worst"], "branchy": branchy})
    json.dump(jobs, open(os.path.join(d, "jobs.json"), "w"), indent=1)
    print(f"{len(jobs)} programs in {d}")


def compare(d):
    jobs = json.load(open(os.path.join(d, "jobs.json")))
    meas = json.load(open(os.path.join(d, "results.json")))
    unsound, exact, total_slack, lines = [], 0, 0, 0
    straight = [j for j in jobs if not j["branchy"]]
    for j in jobs:
        m, p = meas[j["name"]], j["predicted"]
        if not m:
            sys.exit(f"{j['name']}: no measurement")
        if m > p:
            unsound.append((j["name"], m, p))
        if not j["branchy"]:
            exact += m == p
        total_slack += p - m
    print(f"{len(jobs)} programs: measured <= predicted on {len(jobs) - len(unsound)}")
    print(f"straight-line programs: {exact}/{len(straight)} exact (measured == predicted)")
    print(f"mean over-estimate on programs with branches: "
          f"{sum(j['predicted'] - meas[j['name']] for j in jobs if j['branchy']) / max(1, len(jobs) - len(straight)):.1f} cycles")
    for name, m, p in unsound:
        print(f"UNSOUND {name}: measured {m} > predicted {p}")
    for j in straight:
        if meas[j["name"]] != j["predicted"]:
            print(f"inexact {j['name']}: measured {meas[j['name']]}, predicted {j['predicted']}")
    sys.exit(1 if unsound else 0)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["gen", "compare"])
    ap.add_argument("dir")
    ap.add_argument("--count", type=int, default=300)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    gen(a.dir, a.count, a.seed) if a.cmd == "gen" else compare(a.dir)
