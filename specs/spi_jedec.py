"""For every flash, whatever its 24-bit JEDEC ID: the program sends 0x9F, 0, 0, 0
in one selection of the flash, and prints the ID it received, nothing else."""
import z3
from pinv_prove import Device, Refused, bor, bnot, ite, same


class Flash(Device):
    """SCK = uo[1], MOSI = uo[2], CS_n = uo[3], MISO = ui[1]."""

    def __init__(self, bit, mode):
        super().__init__(bit)
        self.cpol, self.cpha = mode >> 1, mode & 1
        self.id = [z3.BitVec(f"id{i}", 1) for i in range(24)]     # unknown, bit 0 first
        self.unknown = {"id": self.id}
        self.sck = self.cs = self.mosi = None
        self.got, self.sent, self.selections = [], 0, 0
        self.miso = None

    def begin(self, levels):
        super().begin(levels)
        self.sck = levels[1]

    def answer(self, path):
        """The next bit on MISO: the ID, but only after the right command."""
        n, self.sent = self.sent, self.sent + 1
        self.miso = path.fresh("miso", 1)
        if 8 <= n < 32:
            wrong = 0
            for k in range(8):
                wrong = bor(wrong, ite(self.got[k], 1 - (0x9F >> 7 - k & 1), 0x9F >> 7 - k & 1))
            self.miso = ite(bnot(wrong), self.id[31 - n], self.miso)

    def moved(self, path, new):
        sck, mosi, cs = new[1], new[2], new[3]
        if self.cs is None:                         # not deselected yet: after a reset CS_n is
            if isinstance(cs, int) and cs == 1:     # low, so a clock here would be a command
                self.cs = cs
            elif not z3.is_true(same(sck, self.sck)):
                raise Refused("the clock moves before the flash is deselected")
            self.sck = sck
            if self.cs is None:
                return
        if not isinstance(sck, int) or not isinstance(cs, int):
            raise Refused("the clock or the chip select depends on the input")
        if cs != self.cs and sck != self.sck:
            raise Refused("the clock and the chip select move together")
        if self.cs == 1 and cs == 0:
            self.selections += 1
            self.got, self.sent = [], 0
            if sck != self.cpol:
                raise Refused("selected with the clock at the wrong level")
            if not self.cpha:
                self.answer(path)
        elif self.cs == 0 and cs == 0 and self.selections and sck != self.sck:
            if (sck != self.cpol) != bool(self.cpha):
                if not z3.is_true(same(mosi, self.mosi)):
                    raise Refused("MOSI moves together with the edge that samples it")
                self.got = self.got + [mosi]        # the flash samples
            else:
                self.answer(path)                   # the flash moves on
        self.sck, self.cs, self.mosi = sck, cs, mosi

    def read(self, path, when):
        pins = super().read(path, when)
        if self.cs == 0 and self.miso is not None:
            pins[1] = self.miso
        return pins

    def goal(self):
        if len(self.got) != 32 or self.selections != 1 or self.cs != 1:
            return z3.BoolVal(False)
        sent = z3.And(*[same(b, 0x9F000000 >> 31 - i & 1) for i, b in enumerate(self.got)])
        return z3.And(sent, self.printed(self.id[16:24], self.id[8:16], self.id[0:8]))


def run(image, explore, Path, mode=0, bit=64):
    done, steps = explore(Path(image, Flash(bit, mode)))
    return [(p, p.dev.goal(), "every ID") for p in done], steps
