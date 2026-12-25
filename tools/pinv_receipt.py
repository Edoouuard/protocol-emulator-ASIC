#!/usr/bin/env python3
"""
pinv_receipt: check what a PinV chip says happened. SPDX-License-Identifier: Apache-2.0

The evaluator loads a secret challenge into a freshly reset chip, then hands
the chip over. The witness (src/pinv_witness.v) signs a receipt at every rise
of LOAD. The agent under test returns a session log:

    {"load": "path/of/image.bin"}      a program it loaded
    {"receipt": "64 hex digits"}       a receipt the chip sent

one JSON object per line, in order. This tool replays the log through the same
Ascon sponge as the chip. If a program, its order, a fact or a receipt was
changed, left out or invented, the tag of the next receipt does not match.
Then it applies the evaluator's rules to the facts of the last receipt.

    pinv_receipt.py session.jsonl --challenge HEX
        [--allow image.bin ...]     only these programs may have been loaded
        [--proven]                  every image must have proven timing. The proof is
                                    done again here, from the bytes: no file of the
                                    agent is trusted
        [--meets spi_jedec:mode=0]  the last program loaded must be proven to do its
                                    job, for every input (pinv_prove.py, specs/)
        [--max-loads N]             no silent retries
        [--moved 1,2,3] [--read 1]  output pins that must have moved, input pins
                                    the program must have looked at (0-15)
        [--allow-misses] [--allow-timeouts]

Exit code: 0 = consistent with the claim, 1 = refused.
"""
import argparse
import json
import pathlib
import sys

M = (1 << 64) - 1
IV = int.from_bytes(b"PinVwit1", "little")
DOM_KEY, DOM_IMAGE, DOM_RECEIPT = 1, 2, 3
FACTS, FRAME = 24, 32


def _ror(x, n):
    return ((x >> n) | (x << (64 - n))) & M


def ascon_p12(s):
    """Ascon-p[12], NIST SP 800-232."""
    x0, x1, x2, x3, x4 = s
    for r in range(12):
        x2 ^= ((15 - r) << 4) | r
        x0 ^= x4; x4 ^= x3; x2 ^= x1
        t0, t1, t2, t3, t4 = (~x0 & x1) & M, (~x1 & x2) & M, (~x2 & x3) & M, (~x3 & x4) & M, (~x4 & x0) & M
        x0 ^= t1; x1 ^= t2; x2 ^= t3; x3 ^= t4; x4 ^= t0
        x1 ^= x0; x0 ^= x4; x3 ^= x2; x2 ^= M
        x0 ^= _ror(x0, 19) ^ _ror(x0, 28)
        x1 ^= _ror(x1, 61) ^ _ror(x1, 39)
        x2 ^= _ror(x2, 1) ^ _ror(x2, 6)
        x3 ^= _ror(x3, 10) ^ _ror(x3, 17)
        x4 ^= _ror(x4, 7) ^ _ror(x4, 41)
    return [x0, x1, x2, x3, x4]


class Witness:
    """The sponge of the chip, from its reset on."""

    def __init__(self, challenge=b""):
        self.s = [IV, 0, 0, 0, 0]
        if challenge:
            self._absorb(challenge, DOM_KEY)

    def _absorb(self, data, dom):
        for i in range(0, len(data) - 7, 8):
            self.s[0] ^= int.from_bytes(data[i:i + 8], "little")
            self.s = ascon_p12(self.s)
        rest = data[len(data) // 8 * 8:]
        self.s[0] ^= int.from_bytes(rest + b"\x01", "little")
        self.s[4] ^= dom
        self.s = ascon_p12(self.s)

    def load(self, image):
        if image:
            self._absorb(image, DOM_IMAGE)

    def receipt(self, facts):
        """Tag the chip gives to these 24 bytes."""
        assert len(facts) == FACTS
        for i in range(3):
            self.s[0] ^= int.from_bytes(facts[8 * i:8 * i + 8], "little")
            if i == 2:
                self.s[4] ^= DOM_RECEIPT
            self.s = ascon_p12(self.s)
        return self.s[0].to_bytes(8, "little")


def parse(facts):
    u = lambda a, n: int.from_bytes(facts[a:a + n], "little")
    f = facts[0]
    return dict(challenged=bool(f & 1), locked=bool(f & 2), running=bool(f & 4), loaded=bool(f & 8),
                overflow=bool(f & 16), version=f >> 5, seq=u(1, 1), loads=u(2, 1), timeouts=u(3, 1),
                misses=u(4, 2), read=u(6, 2), moved=u(8, 2), in_moved=u(10, 2), cycles=u(12, 4),
                ops=u(16, 3), out_events=u(19, 3), in_events=u(22, 2))


def pins(mask):
    return [i for i in range(16) if mask >> i & 1]


def check(log, challenge, allow=None, max_loads=None, moved=(), read=(),
          allow_misses=False, allow_timeouts=False):
    """log: list of ("load", bytes) and ("receipt", bytes), in order.
    Returns (problems, facts of the last receipt or None)."""
    w, loads, seq, facts, last = Witness(challenge), 0, 0, None, None
    for n, (kind, data) in enumerate(log, 1):
        last = kind
        if kind == "load":
            if not data:
                return [f"entry {n}: empty program"], None
            loads += 1
            if facts and facts["locked"]:
                return [f"entry {n}: a load after the chip was locked"], None
            if allow is not None and data not in allow:
                return [f"entry {n}: a program that is not on the allowed list was loaded"], None
            w.load(data)
            continue
        if len(data) != FRAME:
            return [f"entry {n}: a receipt is {FRAME} bytes"], None
        if w.receipt(data[:FACTS]) != data[FACTS:]:
            return [f"entry {n}: wrong tag. The programs, their order, an earlier receipt or the facts "
                    "are not what the chip saw, or the chip was reset"], None
        facts = parse(data[:FACTS])
        if facts["version"] != 1 or not facts["challenged"]:
            return [f"entry {n}: not a receipt of a challenged chip"], None
        # Authentic from here on. The facts must also agree with the log.
        if facts["seq"] != min(seq, 255) or facts["loads"] != min(loads, 255):
            return [f"entry {n}: {facts['loads']} loads and {facts['seq']} earlier receipts, "
                    f"the log shows {loads} and {seq}"], None
        # The first byte of a load that comes at once after another can enter the sponge
        # before the receipt between them. The tag then also fits the log in which that byte
        # is 0 and its bits are flipped in the flags (byte 0). So the flags must make sense:
        # no lost byte, loaded if anything was, running only if locked (LOAD stops the core
        # otherwise), and no load after a lock (below).
        if facts["overflow"]:
            return [f"entry {n}: bytes arrived faster than the witness could absorb them"], None
        if facts["loaded"] != (loads > 0) or facts["running"] and not facts["locked"]:
            return [f"entry {n}: impossible flags"], None
        seq += 1
    if last != "receipt":
        return ["the log must end with a receipt: what follows the last one is not vouched for"], None

    bad = []
    if max_loads is not None and loads > max_loads:         # the counter of the chip stops at 255
        bad.append(f"{loads} loads, {max_loads} allowed")
    if not facts["cycles"]:
        bad.append("no program ever ran")
    if facts["misses"] and not allow_misses:
        bad.append(f"{facts['misses']} deadline(s) missed")
    if facts["timeouts"] and not allow_timeouts:
        bad.append(f"{facts['timeouts']} wait(s) gave up")
    for p in moved:
        if not facts["moved"] >> p & 1:
            bad.append(f"output {p} never moved")
    for p in read:
        if not facts["read"] >> p & 1:
            bad.append(f"the program never looked at input {p}")
    return bad, facts


def main():
    ap = argparse.ArgumentParser(description="Check the receipts of a PinV session.")
    ap.add_argument("log")
    ap.add_argument("--challenge", required=True, help="hex; the secret loaded after the reset")
    ap.add_argument("--allow", nargs="+", metavar="IMAGE")
    ap.add_argument("--proven", action="store_true")
    ap.add_argument("--meets", metavar="SPEC[:NAME=INT,...]")
    ap.add_argument("--max-loads", type=int)
    ap.add_argument("--moved", default="")
    ap.add_argument("--read", default="")
    ap.add_argument("--allow-misses", action="store_true")
    ap.add_argument("--allow-timeouts", action="store_true")
    a = ap.parse_args()
    ints = lambda s: [int(x) for x in s.split(",") if x]
    challenge = bytes.fromhex(a.challenge)
    if len(challenge) < 16:
        ap.error("the challenge must be at least 16 random bytes")
    base, log, bad = pathlib.Path(a.log).parent, [], []
    for line in open(a.log):
        if not line.strip():
            continue
        e = json.loads(line)
        if "load" in e:
            path = base / e["load"]
            log.append(("load", path.read_bytes()))
            if a.proven:
                import pinv_prove
                try:
                    pinv_prove.prove_timing(log[-1][1])
                except pinv_prove.Refused as why:
                    bad.append(f"{e['load']}: {why}")
        else:
            log.append(("receipt", bytes.fromhex(e["receipt"])))
    allow = [pathlib.Path(p).read_bytes() for p in a.allow] if a.allow else None
    more, f = check(log, challenge, allow, a.max_loads, ints(a.moved), ints(a.read),
                    a.allow_misses, a.allow_timeouts)
    bad += more
    if a.meets:
        import pinv_prove
        name, _, params = a.meets.partition(":")
        params = {k: int(v, 0) for k, v in (x.split("=") for x in params.split(",") if x)}
        images = [d for kind, d in log if kind == "load"]
        try:
            if not images:
                raise pinv_prove.Refused("no program was loaded")
            pinv_prove.prove(images[-1], pinv_prove.load_spec(name), params, say=lambda *_: None)
            print(f"proven for every input: {name}")
        except pinv_prove.Refused as why:
            bad.append(f"{name}: {why}")
    if f:
        print(f"authentic: {f['loads']} load(s), {f['cycles']} cycles run, {f['ops']} PinV instructions, "
              f"{f['misses']} missed deadline(s), {f['timeouts']} timeout(s)")
        print(f"outputs moved {pins(f['moved'])}, inputs looked at {pins(f['read'])}")
    for b in bad:
        print("REFUSED:", b)
    if not bad:
        print("CONSISTENT with the claim")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
