#!/usr/bin/env python3
"""
Differential test of the instruction semantics of pinv_guard and pinv_prove.
SPDX-License-Identifier: Apache-2.0

One instruction, random registers, random memory: the RTL of the chip runs it,
and both tools interpret it. Every instruction that a tool accepts must do on
the chip exactly what the tool thinks: registers, next address, memory, pins.
It covers every 16-bit encoding, then random 32-bit ones, legal or not.

    python3 fuzz_step.py [--count 20000] [--seed 1] [--all16 1]    (needs iverilog)
"""
import pathlib
import random
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import pinv_guard as G                                      # noqa: E402
from pinv_prove import Device, Path, Refused, norm, word    # noqa: E402

ALL = '{"outputs": [0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15], "open_drain": [], "limited_wait_pin": false, "may_lock": true}'
SPECIAL = (0, 1, 2, 3, 31, 0x1F0, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFF, 0xFFFFFFFE)


def random32(rnd):
    h = rnd.getrandbits(32) | 3
    if rnd.random() < .9:
        op = rnd.choice([0x37, 0x17, 0x6F, 0x67, 0x63, 0x03, 0x23, 0x13, 0x33, 0x0B, 0x0B, 0x0B])
        h = h & ~127 | op
        if rnd.random() < .9:                               # registers that exist
            h &= ~(1 << 11 | 1 << 19) & (~(1 << 24) if op in (0x63, 0x23, 0x33, 0x0B) else -1)
        if op in (0x0B, 0x33, 0x13) and rnd.random() < .9:
            f7 = rnd.randrange(8) if op == 0x0B else rnd.choice((0, 0x20))
            if op != 0x13 or h >> 12 & 3 == 1:
                h = h & 0x01FFFFFF | f7 << 25
    return h


def cases(rnd, count, all16):
    enc = [h for h in range(65536) if h & 3 != 3] if all16 else []
    enc += [random32(rnd) for _ in range(count)]
    for h in enc:
        at = rnd.randrange(2, 126) * 2
        mem = bytearray(rnd.randbytes(512))
        mem[0:4] = (0x6F | at << 20).to_bytes(4, "little")  # jal x0, at     (at < 2048, bits 10:1)
        mem[at:at + 4] = (h if h & 3 == 3 else rnd.getrandbits(16) << 16 | h).to_bytes(4, "little")
        regs = [0] + [rnd.choice([rnd.getrandbits(32), rnd.getrandbits(9), rnd.choice(SPECIAL)]) for _ in range(15)]
        yield at, h, bytes(mem), regs, rnd.getrandbits(16) & 0xFF7F


def compare(case, line):
    """What is wrong, or None. Second result: accepted by (guard, prove)."""
    at, h, mem, regs, pins = case
    chip = None
    if line[0] == "R":
        f = line.replace("x", "f").split()                  # x: a register that does not exist was read
        chip = dict(pc=int(f[2], 16), out=int(f[3], 16), oe=int(f[4], 16), lock=int(f[5], 16),
                    regs=[0] + [int(x, 16) for x in f[6:21]], mem=bytearray(mem))
        for x in f[21:]:
            i, v = x[1:].split(":")
            chip["mem"][4 * int(i):4 * int(i) + 4] = int(v, 16).to_bytes(4, "little")
    # pinv_guard, with every register known
    guard, ok = G.Guard(mem, G.load_policy(ALL)), [False, False]
    guard.code, guard.used = set(), 0
    try:
        after = guard.step((at, ()), [G.const(v) for v in regs] + [G.const(0), G.TOP])
        ok[0] = True
        if chip and after:                                  # an endless `j .` has no successor
            if len(after) != 1:
                return "guard: several successors", ok
            (pc, _), r = after[0]
            if pc & 0xFFFFFFFF != chip["pc"]:
                return f"guard: next address {pc:#x}, chip {chip['pc']:#x}", ok
            for i in range(16):
                if chip["regs"][i] & r[i][0] != r[i][1]:
                    return f"guard: x{i} {r[i][1]:#x}/{r[i][0]:#x}, chip {chip['regs'][i]:#x}", ok
        if chip:
            for i in range(512):
                if chip["mem"][i] != mem[i] and i not in guard.dirty:
                    return f"guard: does not know that byte {i:#x} was written", ok
            if (chip["out"] | chip["oe"] << 8) & ~guard.used:
                return f"guard: pins {chip['out']:#x}/{chip['oe']:#x}, foreseen {guard.used:#x}", ok
    except Refused:
        pass
    # pinv_prove, on the same values
    p = Path(mem, Device(64))
    p.out, p.oe = [0] * 16, [0] * 8                        # the test starts from a chip reset
    p.regs, p.pc, p.size = list(regs), at, at + (4 if h & 3 == 3 else 2)
    try:
        live = p.run_step()
        ok[1] = True
        if chip and live:
            if p.pc & 0xFFFFFFFF != chip["pc"]:
                return f"prove: next address {p.pc:#x}, chip {chip['pc']:#x}", ok
            # A deadline wait gives the deadline: true when it is met, which the timing proof
            # guarantees. Here deadlines are random, so the result of a wait is not compared.
            wait = h & 127 == 0x0B and (h >> 12 & 7 == 4 or h >> 12 & 7 == 6 and h >> 25 == 1)
            for i in range(16):
                if not wait and isinstance(norm(p.regs[i]), int) and norm(p.regs[i]) != chip["regs"][i]:
                    return f"prove: x{i} {norm(p.regs[i]):#x}, chip {chip['regs'][i]:#x}", ok
            for i in range(512):
                if p.mem[i] != chip["mem"][i]:
                    return f"prove: byte {i:#x} is {p.mem[i]}, chip {chip['mem'][i]}", ok
            out, oe = word(p.out + [0] * 16), word(p.oe + [0] * 24)
            if (out, oe) != (chip["out"], chip["oe"]):
                return f"prove: pins {out:#x}/{oe:#x}, chip {chip['out']:#x}/{chip['oe']:#x}", ok
    except Refused:
        pass
    # An instruction that a tool accepts may wait for ever only if it is a wait.
    if chip is None and any(ok) and not (h & 127 == 0x0B and h >> 12 & 7 >= 4):
        return "accepted, but the chip hangs on it", ok
    return None, ok


def run(count, seed, all16, say=print):
    """Number of instructions that the chip and a tool see differently."""
    todo = list(cases(random.Random(seed), count, all16))
    with tempfile.TemporaryDirectory() as t:
        t = pathlib.Path(t)
        with open(t / "in", "wb") as f:
            for at, h, mem, regs, pins in todo:
                for k in range(0, 512, 4):
                    f.write(mem[k:k + 4][::-1])             # $fread is big-endian
                f.write(b"".join(v.to_bytes(4, "big") for v in [*regs, pins]))
        subprocess.run(["iverilog", "-g2012", "-o", t / "sim", ROOT / "tools" / "guard_tests" / "step_tb.v",
                        *sorted((ROOT / "src").glob("*.v"))], check=True)
        log = subprocess.run(["vvp", t / "sim", f"+in={t}/in"], capture_output=True, text=True, check=True).stdout
    lines = [x for x in log.splitlines() if x[:2] in ("R ", "H ")]
    assert len(lines) == len(todo), f"{len(lines)} results for {len(todo)} instructions"
    bad, seen = 0, [0, 0]
    for case, line in zip(todo, lines):
        why, ok = compare(case, line)
        seen = [a + b for a, b in zip(seen, ok)]
        if why:
            bad += 1
            if bad <= 10:
                say(f"  {case[1]:#010x} at {case[0]:#x}: {why}")
    say(f"{len(todo)} instructions, accepted by guard {seen[0]}, by prove {seen[1]}: {bad} difference(s)")
    return bad


if __name__ == "__main__":
    o = dict(zip(sys.argv[1::2], sys.argv[2::2]))
    sys.exit(1 if run(int(o.get("--count", 20000)), int(o.get("--seed", 1)), int(o.get("--all16", 1))) else 0)
