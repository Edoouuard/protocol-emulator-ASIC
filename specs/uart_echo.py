"""The program prints "Hello" and a new line, then sends back every byte it receives,
for ever: the first one, and the next one after any number of others. The terminal sends
a byte only when the echo of the last one is over: the program cannot listen while it sends."""
import z3
from pinv_prove import Device, Refused, alu, same


class Terminal(Device):
    """TX = uo[0], RX = ui[0]. The terminal sends one unknown byte, 8N1."""

    def __init__(self, bit):
        super().__init__(bit)
        self.byte = [z3.BitVec(f"byte{i}", 1) for i in range(8)]
        self.unknown = {"byte": self.byte}
        self.start, self.waits = None, []       # the waits still allowed, in order

    def wait_pin(self, path, mask, level, time):
        # Line idle, then one start bit, and no other wait: it might last for ever, or
        # mistake a later edge for the start of the byte.
        if self.waits[:1] != [(mask, level)]:
            raise Refused("expected: wait for the line to be idle, then once for the start bit")
        self.waits = self.waits[1:]
        if level == 0:
            self.start = time                       # the falling edge of the start bit

    def can_give_up(self, path):
        raise Refused("a bounded wait is not expected here")

    def read(self, path, when):
        """RX is known in the middle of each bit, give or take a quarter."""
        pins = super().read(path, when)
        if self.start is not None and when is not None:
            t = alu("sub", when, self.start)
            if isinstance(t, int):
                n, off = divmod(t, self.period)
                if self.period <= 4 * off <= 3 * self.period and 1 <= n <= 8:
                    pins[0] = self.byte[n - 1]
        return pins


def waiting(p):
    """About to wait for the line to be idle: WAIT_PIN with mask 1, level 1."""
    from pinv_prove import decode
    h = sum((p.mem[p.pc + k] or 0) << 8 * k if p.pc + k < p.size else 0 for k in range(4))
    size, op, rd, rs1, rs2, imm = decode(h, p.pc)
    return op == "WAIT_PIN" and p.regs[rs1] == p.regs[rs2] == 1


def run(image, explore, Path, bit=64):
    # From the start to the first wait: "Hello\n" and nothing else.
    first, a = explore(Path(image, Terminal(bit)), waiting)
    out = [(p, z3.And(p.dev.printed(*b"Hello\n"), z3.BoolVal(p.dev.idle)), "greeting") for p in first]
    if len(first) != 1 or not waiting(first[0]):
        raise Refused("expected one path to the first wait")

    # Induction. Find the registers that a round changes, forget them (any value),
    # and prove that a round echoes its byte and comes back to the same state.
    begin, forget = first[0], set()
    while True:
        p = begin.copy()
        p.dev = Terminal(bit)
        p.dev.idle, p.dev.level, p.dev.waits = True, 1, [(1, 1), (1, 0)]
        p.cond = []
        for i in forget:
            p.regs[i] = Path.fresh(f"x{i}")
        ref = p.copy()
        more = p.run_step()                         # leave the wait itself
        ends, b = explore(more[0], waiting)
        changed = {i for e in ends for i in range(1, 16)
                   if not z3.is_true(same(e.regs[i], ref.regs[i]))} - forget
        if not changed:
            break
        forget |= changed
    for e in ends:
        again = waiting(e) and e.pc == ref.pc and e.oe == ref.oe and e.out == ref.out and e.limit == ref.limit \
            and e.mem == ref.mem
        out.append((e, z3.And(e.dev.printed(e.dev.byte), z3.BoolVal(again)), "one more byte, after any others"))
    return out, a + b
