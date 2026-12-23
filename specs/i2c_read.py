"""For every register value, and whether the device answers or not: the program
reads register 0x75 of device 0x68 and prints its value; it prints '!' if nobody
acknowledges; it prints '#' if any wait on the clock gave up, whenever that was."""
import z3
from pinv_prove import Device, Refused, band, bnot, ite, same

ADDRESS, REGISTER = 0x68, 0x75


class Slave(Device):
    """Open drain: SDA = uio[0], SCL = uio[1]. A line is low if anyone pulls it."""

    def __init__(self, bit):
        super().__init__(bit)
        self.value = [z3.BitVec(f"value{i}", 1) for i in range(8)]
        self.present = z3.BitVec("present", 1)
        self.unknown = {"value": self.value, "present": [self.present]}
        self.broken = False             # a wait gave up: from there on the bus can do anything
        self.sda = self.scl = None      # what the master does to the lines, None until it has released both
        self.pull = 0                   # 1 when the device pulls SDA low
        self.bus, self.count, self.bytes, self.byte = "free", 0, [], []
        self.reading = False

    def moved(self, path, new):
        if self.sda is None:            # an earlier program may have left the lines in any state
            if new[8] is None and new[9] is None:
                self.sda = self.scl = 1             # both released: the bus is taken as free from here
            elif not (isinstance(new[8], str) or isinstance(new[9], str)):
                raise Refused("pulls a line before it has released both")
            return
        if any(new[i] is not None and not (isinstance(new[i], int) and new[i] == 0) for i in (8, 9)):
            raise Refused("may drive an open-drain line high")
        sda, scl = (1 if new[8] is None else 0), (1 if new[9] is None else 0)
        if self.broken:
            self.sda, self.scl = sda, scl
            return
        if scl != self.scl and sda != self.sda:
            raise Refused("SDA and SCL move together")
        if scl and self.scl and sda != self.sda:
            if self.pull != 0:
                raise Refused("START or STOP while the device holds the line")
            self.bus = "address" if sda == 0 else "free"
            self.bytes = self.bytes + ["START" if sda == 0 else "STOP"]
            self.count, self.byte = 0, []
        elif scl and not self.scl and self.bus != "free":       # rising edge: sample
            self.count += 1
            if self.count <= 8 and self.bus != "send":
                self.byte = self.byte + [sda]
            if self.count == 9 and self.bus == "send":
                self.bytes = self.bytes + ["last" if sda else "more"]
        elif self.scl and not scl and self.bus != "free":       # falling edge: drive
            self.falling()
        self.sda, self.scl = sda, scl

    def falling(self):
        if self.count == 8:                     # the 9th clock: acknowledge
            self.pull = 0
            if self.bus != "send":
                got = int("".join(map(str, self.byte)), 2)
                self.bytes = self.bytes + [got]
                self.reading = self.bus == "address" and bool(got & 1)
                self.pull = self.present if self.bus != "address" or got >> 1 == ADDRESS else 0
        elif self.count == 9:
            self.count, self.byte, self.pull = 0, [], 0
            if self.bus == "address":
                self.bus = "send" if self.reading else "write"
            elif self.bus == "send":
                self.bus = "over"
        if self.bus == "send" and self.count < 8:       # value of the register, high bit first
            self.pull = band(self.present, bnot(self.value[7 - self.count]))

    def read(self, path, when):
        pins = super().read(path, when)         # unknown, unless the bus is as it should be
        if not self.broken and self.sda is not None:
            pins[8], pins[9] = band(self.sda, bnot(self.pull)), self.scl
        return pins

    def wait_pin(self, path, mask, level, time):
        if (mask, level) != (0x200, 0x200) or not self.scl:
            raise Refused("expected: release SCL, then wait until it is high")

    def can_give_up(self, path):
        """Any wait can give up. After the first one, everything is unknown."""
        return path.fresh("late", 1) if self.broken else True

    def gave_up(self):
        self.broken = True

    def goal(self):
        if self.broken:
            return z3.And(self.printed(ord("#")), z3.BoolVal(self.sda == 1 and self.scl == 1))
        yes = ["START", ADDRESS << 1, REGISTER, "START", ADDRESS << 1 | 1, "last", "STOP"]
        no = ["START", ADDRESS << 1, "STOP"]
        here = self.present == 1
        return z3.And(z3.Implies(here, z3.And(z3.BoolVal(self.bytes == yes), self.printed(self.value))),
                      z3.Implies(z3.Not(here), z3.And(z3.BoolVal(self.bytes == no), self.printed(ord("!")))))


def run(image, explore, Path, bit=64):
    done, steps = explore(Path(image, Slave(bit)))
    return [(p, p.dev.goal(), "a wait on SCL gave up" if p.dev.broken else "normal transfer") for p in done], steps
