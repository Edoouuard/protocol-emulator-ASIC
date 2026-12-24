#!/usr/bin/env python3
"""
pinv_prove: prove that a program does its job, for every possible input.
SPDX-License-Identifier: Apache-2.0

No test, no score, no model of the author's intentions: the verdict is a
theorem or a counterexample. The input is the raw image, the bytes that the
loader writes. Nothing the author says about it is used.

  1. Timing. pinv_check proves from these bytes that no deadline is missed.
  2. Function. The program runs symbolically: what the outside world answers is
     not a value but an unknown. Every path is followed. The specification
     (specs/*.py) holds a model of the device and a statement about the output.
  3. Judgement. For each path, "the path is possible and the statement is false"
     goes to two independent solvers, Z3 and Yices. Both must answer that no
     such case exists. If one exists, it is printed: these input values make
     this program wrong.

Anything the tool does not understand (an unknown instruction, a branch it
cannot bound, a jump it cannot resolve) is a refusal, never a pass.

    pinv_prove.py image.bin --spec spi_jedec [--param mode=0] [--param bit=64]

Exit code: 0 = PROVEN, 1 = REFUSED. What has to be trusted: docs/proof.md.
"""
import argparse
import hashlib
import io
import pathlib
import subprocess
import sys
import tempfile
import types
from contextlib import redirect_stdout

import z3

HERE = pathlib.Path(__file__).resolve().parent
M32, MEM = 0xFFFFFFFF, 512


class Refused(Exception):
    pass


# --------------------------------------------------------------------------
# Values: a Python int when known, a 32-bit Z3 term otherwise
# --------------------------------------------------------------------------
def norm(x):
    if isinstance(x, int):
        return x & M32
    x = z3.simplify(x)
    return x.as_long() if z3.is_bv_value(x) else x


def bv(x):
    return z3.BitVecVal(x, 32) if isinstance(x, int) else x


def bit(x, i):
    """Bit i of a value: 0, 1 or a 1-bit term."""
    if isinstance(x, int):
        return x >> i & 1
    b = z3.simplify(z3.Extract(i, i, x))
    return b.as_long() if z3.is_bv_value(b) else b


def b1(b):
    return z3.BitVecVal(b, 1) if isinstance(b, int) else b


def word(bits):
    """32-bit value from bits, least significant first."""
    if all(isinstance(b, int) for b in bits):
        return sum(b << i for i, b in enumerate(bits))
    bits = list(bits) + [0] * (32 - len(bits))
    return norm(z3.Concat(*[b1(b) for b in reversed(bits)]))


def bnot(b):
    return 1 - b if isinstance(b, int) else z3.simplify(~b)


def band(a, b):
    if isinstance(a, int):
        return b if a else 0
    if isinstance(b, int):
        return a if b else 0
    return z3.simplify(a & b)


def bor(a, b):
    return bnot(band(bnot(a), bnot(b)))


def ite(c, a, b):
    """c, a, b: bits."""
    if isinstance(c, int):
        return a if c else b
    return bor(band(c, a), band(bnot(c), b))


def same(a, b):
    """Two bits (or 32-bit values) are equal, as a formula."""
    if isinstance(a, int) and isinstance(b, int):
        return z3.BoolVal(a == b)
    if isinstance(a, int):
        a = z3.BitVecVal(a, b.size())
    if isinstance(b, int):
        b = z3.BitVecVal(b, a.size())
    return z3.simplify(a == b)


def signed(x, n):
    x &= (1 << n) - 1
    return x - (1 << n) if x >> (n - 1) else x


def touched(addr, n):
    """The bytes of memory that a load or a store of n bytes uses. The chip does not
    trap on a misaligned address: it ignores the low bits. Addresses wrap at 512."""
    return [((addr & -n) + k) % MEM for k in range(n)]


# --------------------------------------------------------------------------
# Decoder: RV32EC and the PinV instructions, from the bytes.
# Result: (size, name, rd, rs1, rs2, imm)
# --------------------------------------------------------------------------
ALU = {0: "add", 1: "sll", 2: "slt", 3: "sltu", 4: "xor", 5: "srl", 6: "or", 7: "and"}
BR = {0: "beq", 1: "bne", 4: "blt", 5: "bge", 6: "bltu", 7: "bgeu"}
LD = {0: "lb", 1: "lh", 2: "lw", 4: "lbu", 5: "lhu"}
ST = {0: "sb", 1: "sh", 2: "sw"}
IO = {0: "PIN_OUT", 1: "PIN_IN", 2: "PIN_DIR", 3: "TIME", 4: "WAIT_UNTIL", 5: "WAIT_PIN"}
TIMER = {0: "SET_TIMER", 1: "WAIT_TICK", 2: "SET_LIMIT", 3: "LOCK", 5: "SET_IDLE"}
SHIFT = {0: "SHIFT_OUT", 1: "SHIFT_IN", 2: "SHIFT_OUTM", 3: "SHIFT_INM"}


def decode(h, pc):
    """h: the 32 bits at pc."""
    def bad():
        raise Refused(f"instruction {h:#010x} at {pc:#x} is not supported")

    def ok(*r):
        if any(x > 15 for x in r[2:5]):
            bad()               # RV32E has 16 registers
        return r

    if h & 3 != 3:
        return decode_c(h & 0xFFFF, bad, ok)
    op, rd, f3, rs1, rs2, f7 = h & 127, h >> 7 & 31, h >> 12 & 7, h >> 15 & 31, h >> 20 & 31, h >> 25
    imm = signed(h >> 20, 12)
    if op == 0x37:
        return ok(4, "li", rd, 0, 0, h & 0xFFFFF000)
    if op == 0x17:
        return ok(4, "li", rd, 0, 0, pc + (h & 0xFFFFF000) & M32)
    if op == 0x6F:
        j = (h >> 31 << 20) | (h >> 12 & 0xFF) << 12 | (h >> 20 & 1) << 11 | (h >> 21 & 0x3FF) << 1
        return ok(4, "jal", rd, 0, 0, signed(j, 21))
    if op == 0x67 and f3 == 0:
        return ok(4, "jalr", rd, rs1, 0, imm)
    if op == 0x63 and f3 in BR:
        b = (h >> 31 << 12) | (h >> 7 & 1) << 11 | (h >> 25 & 0x3F) << 5 | (h >> 8 & 15) << 1
        return ok(4, BR[f3], 0, rs1, rs2, signed(b, 13))
    if op == 0x03 and f3 in LD:
        return ok(4, LD[f3], rd, rs1, 0, imm)
    if op == 0x23 and f3 in ST:
        return ok(4, ST[f3], 0, rs1, rs2, signed(f7 << 5 | rd, 12))
    if op == 0x13:
        if f3 in (1, 5):
            if f7 not in ((0,) if f3 == 1 else (0, 0x20)):
                bad()
            return ok(4, ("sra" if f7 else ALU[f3]) + "i", rd, rs1, 0, rs2)
        return ok(4, ALU[f3] + "i", rd, rs1, 0, imm)
    if op == 0x33:
        if f7 == 0:
            return ok(4, ALU[f3], rd, rs1, rs2, 0)
        if f7 == 0x20 and f3 in (0, 5):
            return ok(4, "sub" if f3 == 0 else "sra", rd, rs1, rs2, 0)
    if op == 0x0B:
        if f3 <= 5 and f7 == 0:
            return ok(4, IO[f3], rd, rs1, rs2, 0)
        table = {6: TIMER, 7: SHIFT}.get(f3, {})
        if f7 in table:
            return ok(4, table[f7], rd, rs1, rs2, 0)
    bad()


def decode_c(h, bad, ok):
    q, f3 = h & 3, h >> 13
    r, r2, p1, p2 = h >> 7 & 31, h >> 2 & 31, 8 + (h >> 7 & 7), 8 + (h >> 2 & 7)
    i6 = signed((h >> 12 & 1) << 5 | r2, 6)
    sh = (h >> 12 & 1) << 5 | r2
    if q == 0:
        if f3 == 0 and h >> 5 & 0xFF:
            return ok(2, "addi", p2, 2, 0, (h >> 7 & 15) << 6 | (h >> 11 & 3) << 4 | (h >> 5 & 1) << 3 | (h >> 6 & 1) << 2)
        off = (h >> 10 & 7) << 3 | (h >> 6 & 1) << 2 | (h >> 5 & 1) << 6
        if f3 == 2:
            return ok(2, "lw", p2, p1, 0, off)
        if f3 == 6:
            return ok(2, "sw", 0, p1, p2, off)
    if q == 1:
        if f3 == 0:
            return ok(2, "addi", r, r, 0, i6)
        if f3 in (1, 5):
            j = ((h >> 12 & 1) << 11 | (h >> 11 & 1) << 4 | (h >> 9 & 3) << 8 | (h >> 8 & 1) << 10 | (h >> 7 & 1) << 6
                 | (h >> 6 & 1) << 7 | (h >> 3 & 7) << 1 | (h >> 2 & 1) << 5)
            return ok(2, "jal", 1 if f3 == 1 else 0, 0, 0, signed(j, 12))
        if f3 == 2:
            return ok(2, "li", r, 0, 0, i6 & M32)
        if f3 == 3 and i6:
            if r == 2:
                n = ((h >> 12 & 1) << 9 | (h >> 6 & 1) << 4 | (h >> 5 & 1) << 6 | (h >> 3 & 3) << 7 | (h >> 2 & 1) << 5)
                return ok(2, "addi", 2, 2, 0, signed(n, 10))
            return ok(2, "li", r, 0, 0, i6 << 12 & M32)
        if f3 == 4:
            k = h >> 10 & 3
            if k < 2 and sh < 32:
                return ok(2, ("srli", "srai")[k], p1, p1, 0, sh)
            if k == 2:
                return ok(2, "andi", p1, p1, 0, i6)
            if k == 3 and not h >> 12 & 1:
                return ok(2, ("sub", "xor", "or", "and")[h >> 5 & 3], p1, p1, p2, 0)
        if f3 in (6, 7):
            b = ((h >> 12 & 1) << 8 | (h >> 10 & 3) << 3 | (h >> 5 & 3) << 6 | (h >> 3 & 3) << 1 | (h >> 2 & 1) << 5)
            return ok(2, "beq" if f3 == 6 else "bne", 0, p1, 0, signed(b, 9))
    if q == 2:
        if f3 == 0 and sh < 32:
            return ok(2, "slli", r, r, 0, sh)
        if f3 == 2 and r:
            return ok(2, "lw", r, 2, 0, (h >> 12 & 1) << 5 | (h >> 4 & 7) << 2 | (h >> 2 & 3) << 6)
        if f3 == 4:
            if not h >> 12 & 1:
                if r2:
                    return ok(2, "add", r, 0, r2, 0)
                if r:
                    return ok(2, "jalr", 0, r, 0, 0)
            elif r2:
                return ok(2, "add", r, r, r2, 0)
            elif r:
                return ok(2, "jalr", 1, r, 0, 0)
        if f3 == 6:
            return ok(2, "sw", 0, 2, r2, (h >> 9 & 15) << 2 | (h >> 7 & 3) << 6)
    bad()


def alu(op, a, b):
    if isinstance(a, int) and isinstance(b, int):
        k, sa, sb = b & 31, signed(a, 32), signed(b, 32)
        return {"add": a + b, "sub": a - b, "xor": a ^ b, "or": a | b, "and": a & b, "sll": a << k, "srl": a >> k,
                "sra": sa >> k, "slt": int(sa < sb), "sltu": int(a < b)}[op] & M32
    # Bit by bit where possible, so that known bits stay known.
    if op in ("and", "or", "xor"):
        f = {"and": band, "or": bor, "xor": lambda x, y: ite(x, bnot(y), y)}[op]
        return word([f(bit(a, i), bit(b, i)) for i in range(32)])
    if op in ("sll", "srl", "sra") and isinstance(b, int):
        k, bits = b & 31, [bit(a, i) for i in range(32)]
        return word([0] * k + bits[:32 - k] if op == "sll" else bits[k:] + [0 if op == "srl" else bits[31]] * k)
    a, b = bv(a), bv(b)
    k = b & 31
    if op in ("slt", "sltu"):
        c = a < b if op == "slt" else z3.ULT(a, b)
        return norm(z3.If(c, z3.BitVecVal(1, 32), z3.BitVecVal(0, 32)))
    return norm({"add": lambda: a + b, "sub": lambda: a - b, "xor": lambda: a ^ b, "or": lambda: a | b,
                 "and": lambda: a & b, "sll": lambda: a << k, "srl": lambda: z3.LShR(a, k),
                 "sra": lambda: a >> k}[op]())


# --------------------------------------------------------------------------
# Machine: one path of the program, with the device it talks to
# --------------------------------------------------------------------------
class Path:
    count = 0

    def __init__(self, image, device):
        self.mem = list(image) + [None] * (MEM - len(image))    # None = never written
        self.size = len(image)
        self.regs = [0] + [self.fresh(f"x{i}") for i in range(1, 16)]   # not reset by the chip
        self.pc = 0
        # Not known either: SET_IDLE of an earlier program survives a reload.
        self.out = [self.fresh(f"out{i}", 1) for i in range(16)]
        self.oe = [self.fresh(f"oe{i}", 1) for i in range(8)]
        self.deadline, self.step, self.limit = 0, 0, 0
        self.locked, self.idle_state = False, None               # LOCK, SET_IDLE
        self.gave_up = 0                                         # the sticky flag of the unit
        self.cond = []                                           # what this path assumes
        self.dev = device
        device.begin(self.levels())
        self.steps = 0

    @classmethod
    def fresh(cls, name, size=32):
        cls.count += 1
        return z3.BitVec(f"{name}!{cls.count}", size)

    def copy(self):
        p = object.__new__(Path)
        p.__dict__.update(self.__dict__)
        p.mem, p.regs, p.out, p.oe, p.cond = self.mem[:], self.regs[:], self.out[:], self.oe[:], self.cond[:]
        p.dev = self.dev.copy()
        return p

    def possible(self, c):
        c = z3.simplify(c)
        if z3.is_true(c) or z3.is_false(c):
            return z3.is_true(c)
        s = z3.Solver()
        s.add(*self.cond, c)
        r = s.check()
        if r == z3.unknown:
            raise Refused("the solver could not decide a branch")
        return r == z3.sat

    def known(self, x, what):
        if not isinstance(x, int):
            raise Refused(f"{what} depends on the input at {self.pc:#x}")
        return x

    def levels(self):
        """What the chip drives: outputs, then uio pins (None = released, "?" = the program
        has not set the direction yet, or it depends on the input)."""
        up = []
        for v, e in zip(self.out[8:], self.oe):
            up.append("?" if not isinstance(e, int) else v if e else None)
        return self.out[:7] + [None] + up       # uo[7] belongs to the witness

    def load(self, addr, n):
        out = []
        for k in touched(addr, n):
            b = self.mem[k]
            if b is None:
                raise Refused(f"reads memory that was never written ({addr:#x}) at {self.pc:#x}")
            out += [bit(b, i) for i in range(8)]
        return out

    def run_step(self):
        """One instruction. Returns the paths that continue ([] at the end)."""
        pc, r = self.pc, self.regs
        if pc >= self.size or pc % 2:
            raise Refused(f"runs outside the program, at {pc:#x}")
        self.steps += 1
        h = sum((self.mem[pc + k] or 0) << 8 * k if pc + k < self.size else 0 for k in range(4))
        size, op, rd, rs1, rs2, imm = decode(h, pc)
        if pc + size > self.size:
            raise Refused("the last instruction is cut")
        a, b, val, nxt = r[rs1], r[rs2], None, pc + size
        others = []
        if op == "li":
            val = imm
        elif op == "jal":
            val, nxt = nxt, (pc + imm) % (1 << 32)
            if nxt == pc:
                return []                       # `j .`: the program is over
        elif op == "jalr":
            val, nxt = nxt, (self.known(a, "a jump") + imm) & 0xFFFFFFFE
        elif op in BR.values():
            a, b = bv(a), bv(b)
            c = {"beq": lambda: a == b, "bne": lambda: a != b, "blt": lambda: a < b, "bge": lambda: a >= b,
                 "bltu": lambda: z3.ULT(a, b), "bgeu": lambda: z3.UGE(a, b)}[op]()
            c = z3.simplify(c)
            yes, no = self.possible(c), self.possible(z3.Not(c))
            if yes and no:
                q = self.copy()
                q.cond.append(z3.Not(c))
                q.pc = nxt
                others.append(q)
                self.cond.append(c)
            if yes:
                nxt = pc + imm & M32
        elif op in LD.values():
            n = {"b": 1, "h": 2, "w": 4}[op[1]]
            bits = self.load(self.known(a, "an address") + imm & M32, n)
            val = word(bits + [0 if op.endswith("u") else bits[-1]] * (32 - len(bits)))
        elif op in ST.values():
            addr = self.known(a, "an address") + imm & M32
            for k, at in enumerate(touched(addr, {"b": 1, "h": 2, "w": 4}[op[1]])):
                if at < self.size:
                    raise Refused(f"writes over the program at {pc:#x}")
                self.mem[at] = word([bit(b, 8 * k + i) for i in range(8)])
        elif op.endswith("i") and op[:-1] in (*ALU.values(), "sra"):
            val = alu(op[:-1], a, imm & M32)
        elif op in (*ALU.values(), "sub", "sra"):
            val = alu(op, a, b)
        else:
            val, more = self.io(op, a, b, nxt, rd)
            others += more
        if rd and val is not None:
            r[rd] = norm(val)
        self.pc = nxt
        return [self] + others

    # The PinV instructions. The timing proof has shown that no deadline is
    # missed, so every deadline wait ends exactly on its deadline.
    def io(self, op, a, b, nxt, rd):
        if op == "PIN_OUT":
            m = self.known(b, "a pin mask")
            self.out = [bit(a, i) if m >> i & 1 else v for i, v in enumerate(self.out)]
            self.dev.pins(self, self.levels(), None)
            return word(self.out), []
        if op == "PIN_DIR":
            m = self.known(b, "a pin mask")
            self.oe = [bit(a, i + 8) if m >> (i + 8) & 1 else v for i, v in enumerate(self.oe)]
            self.dev.pins(self, self.levels(), None)
            return word(self.oe), []
        if op == "PIN_IN":
            flag, self.gave_up = self.gave_up, 0
            val, others = word(self.dev.read(self, None) + [flag]), []
            if self.dev.can_move():                 # the world may change after this look
                q = self.copy()
                q.dev.move()
                if rd:
                    q.regs[rd] = val
                q.pc = nxt
                others.append(q)
            return val, others
        if op == "TIME":
            return self.fresh("time"), []
        if op == "WAIT_UNTIL":
            self.dev.waited(a)
            return a, []
        if op == "WAIT_PIN":
            m, v = self.known(a, "a pin mask") & 0xFFFF, self.known(b, "a pin level") & 0xFFFF
            t = self.fresh("edge")
            others = []
            if self.limit:
                late = self.dev.can_give_up(self)       # True, False, or an unknown bit
                if late is True:
                    q = self.copy()                     # the wait gives up: another path
                    q.gave_up = 1
                    q.dev.gave_up()
                    if rd:
                        q.regs[rd] = t
                    q.pc = nxt
                    others.append(q)
                elif late is not False:
                    self.gave_up = bor(self.gave_up, late)
            self.dev.wait_pin(self, m, v, t)
            return t, others
        if op == "SET_TIMER":
            self.deadline, self.step = a, alu("and", b, 0xFFFF)
            return a, []
        if op == "SET_LIMIT":
            self.limit = self.known(a, "a wait limit") & 0xFFFFFF
            return a, []
        if op == "LOCK":
            self.locked = True
            return 0, []
        if op == "SET_IDLE":
            self.idle_state = ([bit(a, i) for i in range(16)], [bit(b, i) for i in range(8, 16)])
            return a, []
        when, self.deadline = self.deadline, alu("add", self.deadline, self.step)
        if op == "WAIT_TICK":
            self.dev.waited(when)
            return when, []
        i, msb = self.known(b, "a pin number") & 15, op.endswith("M")
        if op.startswith("SHIFT_OUT"):
            self.out = self.out[:]
            self.out[i] = bit(a, 31 if msb else 0)
            self.dev.pins(self, self.levels(), when, i)
            return alu("sll" if msb else "srl", a, 1), []
        x = self.dev.read(self, when)[i]
        bits = [bit(a, k) for k in range(32)]
        return word([x] + bits[:31] if msb else bits[1:] + [x]), []


# --------------------------------------------------------------------------
# What every device model shares: a UART receiver on uo[0]
# --------------------------------------------------------------------------
class Device:
    """Base of the models in specs/. A model sees the pins and decides what the
    chip reads. Unknown answers are fresh terms: they stand for every value."""

    def __init__(self, period):
        self.period = period            # UART bit period, in cycles
        self.uart = []                  # finished bytes, as lists of 8 bits
        self.frame = None               # (start time, bits so far)
        self.idle = False               # the line has gone high once
        self.unknown = {}               # what the proof ranges over: name -> bits, least significant first
        self.must = []                  # formulas that must hold on this path

    def copy(self):
        d = object.__new__(type(self))
        d.__dict__.update({k: v[:] if isinstance(v, list) else v for k, v in self.__dict__.items()})
        return d

    def begin(self, levels):
        """The levels before the first instruction, left by the chip reset or by an
        earlier program: unknown bits."""
        self.level = levels[0]

    # ---- to override
    def moved(self, path, new):
        pass

    def read(self, path, when):
        return [path.fresh("pin", 1) for _ in range(16)]

    def wait_pin(self, path, mask, level, time):
        raise Refused("WAIT_PIN is not expected here")

    def can_give_up(self, path):
        raise Refused("a bounded wait is not expected here")

    def can_move(self):
        return False

    def move(self):
        pass

    # ---- UART: 8N1, every bit exactly one period after the last
    def pins(self, path, new, when, only=None):
        tx = new[0]
        if only == 0 or (only is None and self.last(tx)):
            self.tx(tx, when)
        self.moved(path, new)

    def last(self, tx):
        before, self.level = self.level, tx
        return not z3.is_true(same(tx, before))

    def tx(self, b, when):
        self.level = b
        if self.frame is None:
            if isinstance(b, int) and b == 1:
                self.idle = True
                return                  # the line rests high
            if when is None or not self.idle:
                raise Refused("the UART line moves outside a frame")
            self.must.append(same(b, 0))            # start bit
            self.frame = (when, [])
            return
        start, bits = self.frame
        if when is None or len(bits) == 9:
            raise Refused("the UART line moves at an unknown time")
        self.must.append(same(when, alu("add", start, self.period * (len(bits) + 1))))
        self.frame = (start, bits + [b])

    def waited(self, when):
        """The program let time pass until `when`: does that end a frame?"""
        if self.frame and len(self.frame[1]) == 9:
            start, bits = self.frame
            self.must.append(same(bits[8], 1))      # stop bit, held for a whole period
            self.must.append(same(when, alu("add", start, self.period * 10)))
            self.uart.append(bits[:8])
            self.frame = None

    def printed(self, *expected):
        """The UART output is exactly these bytes (ints, or lists of 8 bits)."""
        if self.frame is not None or len(self.uart) != len(expected):
            return z3.BoolVal(False)
        want = [[e >> i & 1 for i in range(8)] if isinstance(e, int) else e for e in expected]
        return z3.And(*[same(a, b) for g, w in zip(self.uart, want) for a, b in zip(g, w)], z3.BoolVal(True))


# --------------------------------------------------------------------------
# Judgement
# --------------------------------------------------------------------------
def yices(smt):
    r = subprocess.run(["yices-smt2"], input="(set-logic QF_BV)\n" + smt, capture_output=True, text=True)
    return r.stdout.strip().splitlines()[0] if r.stdout.strip() else f"error: {r.stderr.strip()[:100]}"


def judge(path, goal):
    """None if `goal` holds whenever this path is taken, else a counterexample."""
    s = z3.Solver()
    s.add(*path.cond, z3.Not(z3.And(goal, *path.dev.must)))
    first, second = str(s.check()), yices(s.to_smt2())
    if first == second == "unsat":
        return None
    if first == second == "sat":
        return s.model()
    raise Refused(f"the two solvers do not agree: Z3 says {first}, Yices says {second}")


def explore(start, stop=None, limit=200000, seen=None):
    """Every path from `start` to the end of the program, or to `stop`.
    `seen(path)` is true for a state that was already explored."""
    todo, done, steps = [start], [], 0
    while todo:
        p = todo.pop()
        while p is not None:
            if stop and stop(p):
                done.append(p)
                break
            if seen and seen(p):
                break
            steps += 1
            if steps > limit:
                raise Refused("the program does not end within the bound")
            live = p.run_step()
            if not live:
                done.append(p)
                break
            p = live[0]
            todo += live[1:]
    return done, steps


def forever(start, cut, device, explore=explore):
    """Induction for a program that never ends. `cut(path)` names the places where
    a round ends (None elsewhere). At each one, everything two visits do not have
    in common is forgotten: it becomes an unknown. When nothing new has to be
    forgotten, every visit, after any number of rounds, is covered by that state.
    `device(name)` is the model at the start of a round.
    Returns the rounds of the last pass, [(from, path, to)], a function that gives
    the state at a place, and the number of steps."""
    ends, total = explore(start, cut)
    first, states = [(None, p, cut(p)) for p in ends], {}

    def begin(name, dev=None):
        ref, forget = states[name]
        p = ref.copy()
        p.dev, p.cond, p.deadline, p.step = dev or device(name), [], Path.fresh("deadline"), Path.fresh("step")
        for i in forget:
            if i < 16:
                p.regs[i] = Path.fresh(f"x{i}")
            elif i < 32:
                p.out[i - 16] = Path.fresh(f"out{i - 16}", 1)
            else:
                p.gave_up = Path.fresh("flag", 1)
        p.dev.level = p.out[0]
        return p

    def visit(p, name):
        if name is None:
            raise Refused("the program stops")
        if name not in states:
            states[name] = (p.copy(), set())
            return True
        ref, forget = states[name]
        if (p.pc, p.oe, p.mem, p.limit, p.locked, p.idle_state) != \
                (ref.pc, ref.oe, ref.mem, ref.limit, ref.locked, ref.idle_state):
            raise Refused(f"a round does not come back to the same state ({name})")
        old = ref.regs + ref.out + [ref.gave_up]
        new = {i for i, v in enumerate(p.regs + p.out + [p.gave_up]) if not z3.is_true(same(v, old[i]))} - forget
        forget |= new
        return bool(new)

    more = any([visit(p, name) for _, p, name in first])
    while more:
        more, rounds = False, []
        for name in list(states):
            for q in begin(name).run_step():
                ends, n = explore(q, cut)
                total += n
                for p in ends:
                    rounds.append((name, p, cut(p)))
                    more |= visit(p, cut(p))
    return first + rounds, begin, total


def prove_timing(image):
    """pinv_check on the bytes alone: no symbols, no declared budget."""
    import pinv_check
    with tempfile.TemporaryDirectory() as t:
        (pathlib.Path(t) / "i.bin").write_bytes(image)
        (pathlib.Path(t) / "i.S").write_text(f'.section .text\n.globl _start\n_start:\n.incbin "{t}/i.bin"\n')
        cc = "riscv64-unknown-elf-"
        subprocess.run([cc + "gcc", "-march=rv32ec", "-mabi=ilp32e", "-nostdlib", "-nostartfiles",
                        "-Wl,--no-warn-rwx-segments", "-Wl,-Ttext=0", "-o", f"{t}/i.elf", f"{t}/i.S"], check=True)
        subprocess.run([cc + "strip", f"{t}/i.elf"], check=True)
        built = pinv_check.loaded_image(f"{t}/i.elf")       # the linker may add padding
        if built[:len(image)] != image or any(built[len(image):]):
            raise Refused("could not rebuild the image")
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                good = pinv_check.check(f"{t}/i.elf")
        except (SystemExit, KeyError, ValueError) as e:
            raise Refused(f"timing: {e}")
    if not good or " PROVEN: all" not in out.getvalue():
        why = [x.strip() for x in out.getvalue().splitlines() if "ERROR" in x]
        raise Refused("timing not proven. " + (why[0] if why else "no deadline to prove"))


def prove(image, spec, params, say=print):
    """Raises Refused, or returns the number of paths proven."""
    if not image or len(image) > MEM:
        raise Refused("an image has 1 to 512 bytes")
    prove_timing(image)
    say("  timing: every deadline met, on every path")
    paths, steps = spec.run(image, explore, Path, **params)
    for p, goal, name in paths:
        cex = judge(p, goal)
        if cex is not None:
            values = ", ".join(f"{k} = {cex.eval(z3.Concat(*reversed(v)) if len(v) > 1 else v[0], True).as_long():#x}"
                               for k, v in p.dev.unknown.items())
            printed = [z3.simplify(z3.Concat(*[b1(x) for x in reversed(g)])) if g else g for g in p.dev.uart]
            printed = [cex.eval(x, model_completion=True).as_long() for x in printed]
            raise Refused(f"COUNTEREXAMPLE ({name}): with {values or 'any input'}, "
                          f"the program prints {bytes(printed)!r}")
    if not paths:
        raise Refused("no path reaches the end")
    say(f"  function: {len(paths)} paths, {steps} instructions, no counterexample (Z3 and Yices agree)")
    return len(paths)


def load_spec(name):
    f = HERE.parent / "specs" / f"{name}.py"
    if not f.exists():
        raise SystemExit(f"no specification {f}")
    # Run the text of the file itself, never the compiled copy that Python may keep
    # in __pycache__: people read and sign the text.
    mod = types.ModuleType(name)
    mod.source = f.read_bytes()
    exec(compile(mod.source, str(f), "exec"), mod.__dict__)
    return mod


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image")
    ap.add_argument("--spec", required=True)
    ap.add_argument("--param", action="append", default=[], metavar="NAME=INT")
    a = ap.parse_args()
    spec, image = load_spec(a.spec), open(a.image, "rb").read()
    params = {k: int(v, 0) for k, v in (p.split("=") for p in a.param)}
    print(f"{a.image}: {len(image)} bytes, SHA-256 {hashlib.sha256(image).hexdigest()}")
    print("  statement: " + " ".join(spec.__doc__.split()))
    try:
        prove(image, spec, params)
    except Refused as e:
        print(f"  REFUSED: {e}")
        sys.exit(1)
    print("  PROVEN")


if __name__ == "__main__":
    sys.modules["pinv_prove"] = sys.modules["__main__"]
    main()
