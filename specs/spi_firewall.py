"""The host is the attacker: it does anything on its pins, at any speed, for ever, and
the flash answers anything. Every command that reaches the flash is a read command.
A host that keeps to the timing gets this: a read command reaches the flash as it was
sent, and the wires are then copied both ways; any other command is logged as '!' and
its opcode, and the flash sees nothing; a command abandoned half-way leaves no trace."""
import z3
from pinv_prove import Device, Refused, decode, forever, same

# What a flash executes for these opcodes cannot change its content.
READS = {0x03: "read", 0x0B: "fast read", 0x05: "read status", 0x9F: "JEDEC ID", 0x90: "device ID"}
# host: SCK = ui[2], MOSI = ui[3], CS_n = ui[4], MISO = uo[4]
# flash: SCK = uo[1], MOSI = uo[2], CS_n = uo[3], MISO = ui[1]


def is_read(bits):
    return z3.Or(*[z3.And(*[same(b, op >> 7 - i & 1) for i, b in enumerate(bits)]) for op in READS])


class Attacker(Device):
    """Every look at the pins gives any value, and any wait can end or give up."""

    def __init__(self, bit, where):
        super().__init__(bit)
        self.idle = where is not None               # the UART line rests high
        self.cs = {"idle": 1, "open": 0}.get(where)  # flash side; None = before the program starts
        self.sck = 0
        self.open = where == "open"                 # the flash has its opcode
        self.opcode, self.selections, self.look = [], 0, None

    def moved(self, path, new):
        sck, mosi, cs = new[1], new[2], new[3]
        if not isinstance(cs, int):
            raise Refused("the host controls the chip select of the flash directly")
        if not self.open and not isinstance(sck, int):
            raise Refused("the host controls the clock of the flash before the opcode is checked")
        if cs == 1:
            if self.opcode and not self.open:
                raise Refused("the flash is deselected in the middle of an opcode")
            self.open, self.opcode = False, []
        elif self.cs == 1:                          # the flash is selected
            self.selections += 1
            if sck != 0:
                raise Refused("the flash is selected with its clock high")
        elif not self.open and sck == 1 and self.sck == 0:
            if self.cs is None:
                raise Refused("the flash is clocked before the program has taken control")
            self.opcode = self.opcode + [mosi]
            if len(self.opcode) == 8:
                self.must.append(is_read(self.opcode))      # <- the security property
                self.open = True
        if cs == 1 or self.cs is not None:
            self.cs = cs
        self.sck = sck

    def read(self, path, when):
        self.look = super().read(path, when)
        return self.look

    def wait_pin(self, path, mask, level, time):
        pass

    def can_give_up(self, path):
        return path.fresh("late", 1)


class Host(Attacker):
    """A host that keeps to the timing: it leaves the program the time to see each
    step. It sends an unknown opcode, or gives up after some of its clock edges."""

    def __init__(self, bit, edges=16):
        super().__init__(bit, "idle")
        self.sent = [z3.BitVec(f"opcode{7 - i}", 1) for i in range(8)]
        self.unknown = {"opcode": self.sent[::-1]}
        steps = [(1, 0, 0), (0, 0, self.sent[0])]               # CS_n, SCK, MOSI
        for e in range(edges):
            steps.append((0, 1 - e % 2, self.sent[e // 2]))
        self.script, self.at = steps + [(1, 0, 0)], 0
        self.trail = []                                         # where this path looked at the pins

    def read(self, path, when):
        pins = Device.read(self, path, when)
        pins[4], pins[2], pins[3] = self.script[self.at]
        return pins

    def can_move(self):
        return self.at + 1 < len(self.script)

    def move(self):
        self.at += 1

    def wait_pin(self, path, mask, level, time):
        if mask & ~0x14:
            raise Refused("waits on a pin that is not the clock or the chip select of the host")
        while (self.script[self.at][0] << 4 | self.script[self.at][1] << 2) & mask != level & mask:
            if not self.can_move():
                raise Refused("COUNTEREXAMPLE: the host gave up in the middle of a command, and the program "
                              "still waits for the rest: the next command will be taken for it")
            self.at += 1

    def can_give_up(self, path):
        return False


def run(image, explore, Path, bit=64):
    head = []

    def here(p):
        h = sum((p.mem[p.pc + k] or 0) << 8 * k if p.pc + k < p.size else 0 for k in range(4))
        return decode(h, p.pc)[1:3]                 # name, destination register

    def cut(p):
        """A round ends at the first wait of the program, and at each look at the
        pins while the flash is open."""
        op = here(p)[0]
        if op == "WAIT_PIN" and not head:
            head.append(p.pc)
        if p.pc in head:
            return "idle"
        return "open" if op == "PIN_IN" and p.dev.open else None

    def cut_everywhere(p):
        """Same, and at every look while the flash is closed: an attacker can keep
        the program polling for ever, so each poll is a round of its own."""
        return cut(p) or (f"closed, look at {p.pc:#x}" if here(p)[0] == "PIN_IN" else None)

    # 1. The attacker, for ever.
    rounds, begin, steps = forever(Path(image, Attacker(bit, None)), cut_everywhere,
                                   lambda name: Attacker(bit, "open" if name == "open" else "idle"))
    out = []
    for start, p, end in rounds:
        ok = [z3.BoolVal(p.locked and p.idle_state is not None and p.idle_state[0][3] == 1)]
        ok += [z3.BoolVal(p.out[3] == (0 if end == "open" else 1)), same(p.out[0], 1)]
        if end != "open":
            ok.append(same(p.out[1], 0))
        if start == "open":                         # one look, then a copy or the end
            sck, mosi, cs, miso = (p.dev.look[i] for i in (2, 3, 4, 1))
            ok.append(same(cs, 1 if end == "idle" else 0) if end in ("idle", "open") else z3.BoolVal(False))
            if end == "open":
                ok += [same(p.out[1], sck), same(p.out[2], mosi), same(p.out[4], miso)]
        out.append((p, z3.And(*ok), "any host, any flash"))

    # 2. One command of a host that keeps to the timing, from the idle state.
    for edges in range(17):
        known = set()

        def seen(p):
            """Looks at the pins again, the host has not moved, nothing has changed:
            no need to go on. The register about to be overwritten does not count."""
            op, rd = here(p)
            if op != "PIN_IN":
                return False
            key = str((p.pc, p.dev.at, p.regs[:rd], p.regs[rd + 1:], p.out, p.cond, p.gave_up, p.dev.uart, p.dev.frame, p.dev.opcode,
                       p.dev.selections))
            if key in p.dev.trail and not p.dev.can_move():
                raise Refused("the program is stuck")   # this very path came back here, for ever
            p.dev.trail.append(key)
            if key in known:
                return True                             # another path went on from here
            known.add(key)
            return False

        for q in begin("idle", Host(bit, edges)).run_step():
            ends, n = explore(q, cut, seen=seen)
            steps += n
            for p in ends:
                d, end = p.dev, cut(p)
                if edges < 16:
                    goal = z3.And(z3.BoolVal(end == "idle" and d.selections == 0), d.printed())
                    name = f"a command abandoned after {edges} clock edges"
                elif end == "open":
                    goal = z3.And(d.printed(), z3.BoolVal(d.selections == 1), is_read(d.sent),
                                  *[same(a, b) for a, b in zip(d.opcode, d.sent)])
                    name = "one command"
                else:
                    goal = z3.And(d.printed(ord("!"), d.sent[::-1]), z3.BoolVal(d.selections == 0),
                                  z3.Not(is_read(d.sent)))
                    name = "one command"
                out.append((p, goal, name))
    return out, steps
