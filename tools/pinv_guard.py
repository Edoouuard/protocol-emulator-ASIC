#!/usr/bin/env python3
"""
pinv_guard: prove what a program can never do. SPDX-License-Identifier: Apache-2.0

pinv_prove shows that a program does its job. This tool shows that it does
nothing else to the pins, whatever the outside world answers. The rules are in
a small policy file (policies/*.json) that a person writes and reads:

    {"outputs": [0, 1, 2, 3],     the only pins it may ever write or enable
     "open_drain": [],            of these, pins it may pull low but never drive high
     "limited_wait_pin": true,    every WAIT_PIN instruction runs with a limit (SET_LIMIT)
     "may_lock": false}           it may not lock the chip

limited_wait_pin says nothing of a loop that reads a pin again and again, nor of a
WAIT_UNTIL far away. Before the first write, a pin keeps the level that the chip reset
(0) or SET_IDLE of an earlier program left. So a program with open_drain pins must first
write them all low, before any jump and any other PinV instruction. SET_IDLE sets all
pins at once: at the next reload, those not in outputs go back to the reset state (0,
not enabled), never to another one.

Pins: 0-7 = uo_out, 8-15 = uio. All four keys are required, no other is accepted.

Method: abstract interpretation of the raw image. For each register, the tool
keeps the bits that have the same value on every path; everything read from a
pin or the clock is unknown. It follows both sides of every branch it cannot
decide, until nothing changes. So it covers every execution, endless loops
included. It can refuse a safe program; it is built never to accept an unsafe
one. What it does not understand is a refusal.

    pinv_guard.py image.bin --policy policies/spi_jedec.json

Exit code: 0 = PROVEN, 1 = REFUSED.
"""
import argparse
import json
import sys

from pinv_prove import ALU, BR, LD, M32, MEM, ST, Refused, decode, signed, touched

TOP = (0, 0)                        # (mask of known bits, their values)
KEYS = {"outputs", "open_drain", "limited_wait_pin", "may_lock"}
LIMIT, LOW = 16, 17                 # after the 16 registers: the WAIT_PIN limit, the open-drain outputs known to be low


def const(v):
    return M32, v & M32


def is_const(x):
    return x[0] == M32


def may(x):
    """The bits that can be 1."""
    return (~x[0] | x[1]) & M32


def join(a, b):
    k = a[0] & b[0] & ~(a[1] ^ b[1]) & M32
    return k, a[1] & k


def alu(op, a, b):
    (ka, va), (kb, vb) = a, b
    if op == "and":
        k = ka & kb | ka & ~va | kb & ~vb
        return k & M32, va & vb & k
    if op == "or":
        k = ka & kb | ka & va | kb & vb
        return k & M32, (va | vb) & k
    if op == "xor":
        return ka & kb, (va ^ vb) & ka & kb
    if op in ("add", "sub"):
        both = ~(ka & kb) & M32                 # exact below the first unknown bit
        k = M32 if not both else (both & -both) - 1
        return k, (va + vb if op == "add" else va - vb) & k
    if op in ("sll", "srl", "sra") and kb & 31 == 31:
        n = vb & 31
        if op == "sll":
            return (ka << n | (1 << n) - 1) & M32, va << n & M32
        if op == "srl":
            return ka >> n | ~(M32 >> n) & M32, va >> n
        return signed(ka, 32) >> n & M32, signed(va, 32) >> n & M32
    if op in ("slt", "sltu"):
        if is_const(a) and is_const(b):
            return const(signed(va, 32) < signed(vb, 32) if op == "slt" else va < vb)
        return M32 & ~1, 0
    return TOP


def taken(op, a, b):
    """True, False, or None when it depends on something unknown."""
    if not (is_const(a) and is_const(b)):
        return None
    a, b = a[1], b[1]
    if op in ("blt", "bge"):
        a, b = signed(a, 32), signed(b, 32)
    return {"beq": a == b, "bne": a != b}.get(op, a < b if op.startswith("blt") else a >= b)


def load_policy(text):
    def unique(pairs):
        if len({k for k, _ in pairs}) != len(pairs):
            raise Refused("policy: a key is given twice")
        return dict(pairs)
    try:
        p = json.loads(text, object_pairs_hook=unique)
    except ValueError as e:
        raise Refused(f"policy: {e}")
    if not isinstance(p, dict) or set(p) != KEYS:
        raise Refused(f"policy: the keys must be exactly {', '.join(sorted(KEYS))}")
    for k in ("outputs", "open_drain"):
        if not isinstance(p[k], list) or any(type(i) is not int or not 0 <= i <= 15 for i in p[k]):
            raise Refused(f"policy: {k} is a list of pins from 0 to 15")
    for k in ("limited_wait_pin", "may_lock"):
        if type(p[k]) is not bool:
            raise Refused(f"policy: {k} is true or false")
    if any(i < 8 for i in p["open_drain"]) or not set(p["open_drain"]) <= set(p["outputs"]):
        raise Refused("policy: open_drain pins are uio pins (8-15), also listed in outputs")
    return p


class Guard:
    def __init__(self, image, policy):
        if not image or len(image) > MEM:
            raise Refused("an image has 1 to 512 bytes")
        self.image, self.policy = image, policy
        self.allowed = sum(1 << i for i in set(policy["outputs"]))
        self.drain = sum(1 << i for i in set(policy["open_drain"]))
        self.dirty = set()              # bytes that some path may overwrite

    def prove(self):
        """Raises Refused, or returns (instructions reached, pins it can write)."""
        while True:                     # again, if a new byte turned out to be writable
            before = len(self.dirty)
            self.code, self.used = set(), 0
            self.fixpoint()
            if len(self.dirty) == before:
                break
        if self.code & self.dirty:
            raise Refused("the program can overwrite its own instructions")
        return self.count, self.used

    def fixpoint(self):
        # A state is kept for each place and each chain of callers.
        states = {(0, ()): (const(0),) + (TOP,) * 15 + (const(0), TOP)}
        todo = [(0, ())]
        while todo:
            key = todo.pop()
            for nkey, new in self.step(key, list(states[key])):
                old = states.get(nkey)
                new = tuple(new) if old is None else tuple(map(join, old, new))
                if new != old:
                    states[nkey] = new
                    todo.append(nkey)
        self.states, self.count = states, len({pc for pc, _ in states})

    def no(self, pc, why):
        raise Refused(f"at {pc:#x}: {why}")

    def writes(self, pc, mask, value, what="writes"):
        """The program can put `value` on the pins of `mask`."""
        bad = mask & ~self.allowed
        if bad:
            self.no(pc, f"{what} pin(s) {pins(bad)}, which the policy does not allow")
        high = mask & value & self.drain
        if high:
            self.no(pc, f"can drive open-drain pin(s) {pins(high)} high")
        self.used |= mask

    def drained(self, pc, r):
        """Nothing but straight code runs before the open-drain outputs are written low."""
        left = self.drain & ~r[LOW][0]
        if left:
            self.no(pc, f"open-drain pin(s) {pins(left)} may still be high, from an earlier program: "
                        "write them low first")

    def step(self, key, r):
        pc, calls = key
        size = len(self.image)
        if pc >= size or pc % 2:
            self.no(pc, "runs outside the program")
        h = int.from_bytes(self.image[pc:pc + 4], "little")
        op3, f7 = h >> 12 & 7, h >> 25
        extra = {(6, 4): "SET_WAVE", (7, 4): "PULSE", (7, 6): "PULSEM"}.get((op3, f7)) if h & 127 == 0x0B else None
        if extra:
            n, op, rd, rs1, rs2, imm = 4, extra, h >> 7 & 31, h >> 15 & 31, h >> 20 & 31, 0
            if max(rd, rs1, rs2) > 15:
                self.no(pc, "a register that does not exist")
        else:
            n, op, rd, rs1, rs2, imm = decode(h, pc)
        if pc + n > size:
            self.no(pc, "the last instruction is cut")
        self.code.update(range(pc, pc + n))
        a, b, val, nxt = r[rs1], r[rs2], TOP, pc + n
        if op in BR.values() or op.startswith("jal") or op.isupper() and op != "PIN_OUT":
            self.drained(pc, r)

        if op in BR.values():
            t = taken(op, a, b)
            return [((x, calls), r) for x, go in ((pc + imm & M32, t is not False), (nxt, t is not True)) if go]
        if op == "jal":
            if pc + imm == pc:
                return []                                   # the end: `j .`
            if rd:
                r[rd] = const(nxt)
                calls += (nxt,)
                if len(calls) > 8:
                    self.no(pc, "calls nested too deep")
            return [((pc + imm & M32, calls), r)]
        if op == "jalr":
            if not is_const(a):
                self.no(pc, "a jump whose target is not certain")
            to = a[1] + imm & 0xFFFFFFFE
            if rd:
                r[rd] = const(nxt)
                calls += (nxt,)
                if len(calls) > 8:
                    self.no(pc, "calls nested too deep")
            elif calls and calls[-1] == to:
                calls = calls[:-1]
            return [((to, calls), r)]

        if op == "li":
            val = const(imm)
        elif op in LD.values():
            width = {"b": 1, "h": 2, "w": 4}[op[1]]
            k = v = 0
            for i, at in enumerate(touched(a[1] + imm, width)):
                if is_const(a) and at < size and at not in self.dirty:
                    k, v = k | 0xFF << 8 * i, v | self.image[at] << 8 * i
            if width < 4:
                top, high = 1 << 8 * width - 1, ~((1 << 8 * width) - 1) & M32
                if op.endswith("u"):
                    k |= high
                elif k & top:
                    k, v = k | high, v | (high if v & top else 0)
            val = k, v
        elif op in ST.values():
            if not is_const(a):
                self.no(pc, "writes to an address that is not certain")
            self.dirty.update(touched(a[1] + imm, {"b": 1, "h": 2, "w": 4}[op[1]]))
            rd = 0
        elif op.endswith("i") and op[:-1] in (*ALU.values(), "sra"):
            val = alu(op[:-1], a, const(imm))
        elif op in (*ALU.values(), "sub", "sra"):
            val = alu(op, a, b)
        elif op == "PIN_OUT":
            self.writes(pc, may(b) & 0xFFFF, may(a))
            # Bits surely written, with 0. They stay low: no write can raise a drain pin.
            r[LOW] = r[LOW][0] | b[1] & a[0] & ~a[1] & self.drain, 0
        elif op == "PIN_DIR":
            self.writes(pc, may(b) & 0xFF00, 0, "sets the direction of")
        elif op in ("SHIFT_OUT", "SHIFT_OUTM", "PULSE", "PULSEM"):
            if b[0] & 15 != 15:
                self.no(pc, "writes a pin whose number is not certain")
            data = may(a) >> (31 if op.endswith("M") else 0) & 1
            self.writes(pc, 1 << (b[1] & 15), M32 if op.startswith("PULSE") or data else 0)
            val = alu("sll" if op.endswith("M") else "srl", a, const(1))
        elif op == "SET_IDLE":
            # What the pins do while the next program is loaded.
            self.writes(pc, may(a) & 0xFFFF, may(a), "sets the idle level of")
            self.writes(pc, may(b) & 0xFF00, 0, "sets the idle direction of")
            val = a
        elif op == "SET_LIMIT":
            r[LIMIT] = val = a
        elif op == "WAIT_PIN":
            if self.policy["limited_wait_pin"] and not r[LIMIT][1] & 0xFFFFFF:
                self.no(pc, "waits for a pin without a limit")
        elif op == "LOCK":
            if not self.policy["may_lock"]:
                self.no(pc, "can lock the chip")
            val = const(0)
        elif op == "PIN_IN":
            val = 0xFFFE0000, 0
        elif op in ("SHIFT_IN", "SHIFT_INM", "TIME", "WAIT_UNTIL", "WAIT_TICK", "SET_TIMER", "SET_WAVE"):
            pass                                            # no pin is written
        else:
            self.no(pc, f"{op} is not known to this tool")
        if rd:
            r[rd] = val
        return [((nxt, calls), r)]


def pins(mask):
    return ", ".join(f"uo[{i}]" if i < 8 else f"uio[{i - 8}]" for i in range(16) if mask >> i & 1)


def guard(image, policy_text):
    return Guard(image, load_policy(policy_text)).prove()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image")
    ap.add_argument("--policy", required=True)
    a = ap.parse_args()
    try:
        n, used = guard(open(a.image, "rb").read(), open(a.policy).read())
    except Refused as e:
        print(f"REFUSED: {e}")
        sys.exit(1)
    print(f"PROVEN: {n} instructions, for every input. Pins it can write: {pins(used)}")


if __name__ == "__main__":
    main()
