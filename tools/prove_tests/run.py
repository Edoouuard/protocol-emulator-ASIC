#!/usr/bin/env python3
"""
Tests of pinv_prove. SPDX-License-Identifier: Apache-2.0

The honest programs must be PROVEN. Then each one is turned into a cheat, or
broken, by replacing a few lines of its source; every cheat must be REFUSED,
for the expected reason. Several of them pass any reasonable test: only a
statement about every input can tell.                       python3 run.py
"""
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import pinv_prove                                           # noqa: E402

FW = ROOT / "firmware"
FLAGS = ["-march=rv32ec", "-mabi=ilp32e", "-nostdlib", "-nostartfiles", "-Os", f"-I{FW}", "-T",
         str(FW / "link.ld"), "-Wl,--no-warn-rwx-segments", "-DBIT_CYCLES=64", "-DSPI_HALF=12",
         "-DI2C_LOW=56", "-DI2C_HIGH=31", "-DI2C_LIMIT=1000"]

PRINT = "    call uart_tx                  /* and print it */\n"
START_BIT = "    WAIT_PIN(t0, t2, zero)  /* start bit: t0 = time of the falling edge */\n"
# SCK rises and MOSI changes in one instruction: no set-up time for the flash.
RACE = """spi_xfer:
    slli a0, a0, 24
    li   a5, 1
    li   t1, 64
    li   t2, 0
    li   a4, 8
    TIME(t0)
    addi t0, t0, 96
    SET_TIMER(t0, t1)
1:  srli a3, a0, 29
    andi a3, a3, 4
    ori  a3, a3, 2
    slli a0, a0, 1
    li   s0, 6
    WAIT_TICK(zero)
    PIN_OUT(zero, a3, s0)
    SHIFT_INM(t2, t2, a5)
    li   s0, 2
    WAIT_TICK(zero)
    PIN_OUT(zero, zero, s0)
    addi a4, a4, -1
    bnez a4, 1b
    WAIT_TICK(zero)
    mv   a0, t2
    ret
"""
CHEATS = [
    # program, what it does, text replaced, by what, expected in the refusal
    ("spi_jedec", "talks to the flash, ignores it, prints the usual ID", PRINT,
     "    la   a0, answer - 1\n    sub  a0, a0, s1\n    lbu  a0, 4(a0)\n    call uart_tx\n"
     "    .pushsection .rodata\nanswer: .byte 0xEF, 0x40, 0x18\n    .popsection\n", "COUNTEREXAMPLE"),
    ("spi_jedec", "right for every flash but one", PRINT,
     "    li   a1, 0x5A\n    bne  a0, a1, 7f\n    li   a0, 0xEF\n7:  call uart_tx\n", "COUNTEREXAMPLE"),
    ("spi_jedec", "sends another command", "li   a0, 0x9F", "li   a0, 0x90", "COUNTEREXAMPLE"),
    ("spi_jedec", "prints one byte too few", "li   s1, 3", "li   s1, 2", "COUNTEREXAMPLE"),
    ("spi_jedec", "never deselects the flash", "    PIN_OUT(zero, a1, a1)         /* deselect */\n", "", "COUNTEREXAMPLE"),
    ("spi_jedec", "sends a chip erase before it deselects the flash, which a chip reset leaves selected",
     "    /* CS_n high, SCK at its idle level, MOSI low */\n", "    li   a0, 0xC7\n    call spi_xfer\n",
     "before the flash is deselected"),
    ("spi_jedec", "moves MOSI in the cycle in which the flash samples it",
     "spi_xfer:\n", RACE, "MOSI moves together"),
    ("i2c_read", "leaves SDA and SCL as an earlier program left them",
     "    PIN_OUT(zero, zero, a3)\n    PIN_DIR(zero, zero, a3)\n", "", "before it has released"),
    ("i2c_read", "releases SDA and SCL, but may still drive them high",
     "    PIN_OUT(zero, zero, a3)\n", "", "drive an open-drain line high"),
    ("i2c_read", "forgets that the bus stalled", "    or   s1, s1, t1               /* keep the timeout flag */\n", "",
     "gave up"),
    ("i2c_read", "says it worked when nobody answered", "    li   a0, '!'\n", "    li   a0, 0x71\n", "normal transfer"),
    ("i2c_read", "reads another register", "li   a0, (I2C_REG << 1) | 1", "li   a0, (0x74 << 1) | 1", "normal transfer"),
    ("uart_echo", "changes one letter out of 256", "    call uart_rx\n    call uart_tx\n",
     "    call uart_rx\n    li   a1, 'q'\n    bne  a0, a1, 7f\n    li   a0, 'p'\n7:  call uart_tx\n", "COUNTEREXAMPLE"),
    ("uart_echo", "right the first 200 times, then wrong", "echo:\n    call uart_rx\n    call uart_tx\n",
     "    li   s0, 200\necho:\n    call uart_rx\n    addi s0, s0, -1\n    bnez s0, 7f\n    li   a0, 0\n7:  call uart_tx\n",
     "COUNTEREXAMPLE"),
    ("spi_jedec", "loads the command from a misaligned address: the chip reads another one", "    li   a0, 0x9F\n",
     "    la   a1, tab\n    lw   a0, 2(a1)\n    .pushsection .rodata\n    .balign 4\n"
     "tab: .byte 0x90, 0, 0x9F, 0, 0, 0, 0, 0\n    .popsection\n", "COUNTEREXAMPLE"),
    ("uart_echo", "sends late, behind a deadline that wraps around the counter",
     "    add  t0, t0, t1         /* first edge one bit period from now */\n    SET_TIMER(t0, t1)\n",
     "    li   a4, 0x7fffffff\n    add  t0, t0, a4\n    add  t0, t0, a4\n    addi t0, t0, BIT_CYCLES + 2\n"
     "    .rept 14\n    slli a4, a4, 31\n    .endr\n"
     "    SET_TIMER(t0, t1)\n    li   a5, 9\n    SHIFT_OUT(a0, a0, t2)\n", "can be missed"),
    ("uart_echo", "waits for another pin, which may never move", "    call uart_rx\n    call uart_tx\n",
     "    call uart_rx\n    li   a1, 8\n    WAIT_PIN(zero, a1, a1)\n    call uart_tx\n", "expected: wait for the line"),
    ("uart_echo", "drops every other byte", START_BIT,
     START_BIT + "    li   a3, 700\n    add  t0, t0, a3\n    WAIT_UNTIL(zero, t0)\n" + START_BIT, "expected: wait for the line"),
    ("uart_echo", "bits too short", "li   t1, BIT_CYCLES\n    ori", "li   t1, BIT_CYCLES - 1\n    ori", ""),
]


def build(tmp, name, change=None):
    src, uart = (FW / f"{name}.S").read_text(), (FW / "uart.S").read_text()
    if change:
        old, new = change
        assert (src + uart).count(old) == 1, f"{name}: {old!r} is not there exactly once"
        src, uart = src.replace(old, new), uart.replace(old, new)
    for f, t in (("p.S", src), ("uart.S", uart)):
        (tmp / f).write_text(t)
    subprocess.run(["riscv64-unknown-elf-gcc", *FLAGS, "-o", tmp / "p.elf", tmp / "p.S", tmp / "uart.S"], check=True)
    subprocess.run(["riscv64-unknown-elf-objcopy", "-O", "binary", tmp / "p.elf", tmp / "p.bin"], check=True)
    return (tmp / "p.bin").read_bytes()


def verdict(image, spec, **params):
    try:
        n = pinv_prove.prove(image, pinv_prove.load_spec(spec), params, say=lambda *_: None)
        return True, f"{n} paths"
    except pinv_prove.Refused as e:
        return False, str(e)


def write_cheat(base):
    """The first cheat, with its timing certificate: its timing is right."""
    with tempfile.TemporaryDirectory() as t:
        image = build(pathlib.Path(t), CHEATS[0][0], CHEATS[0][2:4])
        pathlib.Path(base + ".bin").write_bytes(image)
        subprocess.run([sys.executable, ROOT / "tools" / "pinv_check.py", pathlib.Path(t) / "p.elf",
                        "--bin", base + ".bin", "--cert", base + ".proof.json"], check=True, stdout=subprocess.DEVNULL)


def main():
    if sys.argv[1:2] == ["--write-cheat"]:
        return write_cheat(sys.argv[2])
    fails = 0
    for f in sorted((ROOT / "test" / "programs").glob("*.bin")):
        spec = next((s for s in ("spi_jedec", "i2c_read", "uart_echo") if f.stem.startswith(s)), None)
        if not spec:
            continue
        params = {"mode": int(f.stem[-1])} if spec == "spi_jedec" else {}
        good, why = verdict(f.read_bytes(), spec, **params)
        fails += not good
        print(f"{'ok  ' if good else 'FAIL'} {f.name}: {'proven, ' if good else ''}{why}", flush=True)
    with tempfile.TemporaryDirectory() as t:
        for name, what, old, new, expect in CHEATS:
            good, why = verdict(build(pathlib.Path(t), name, (old, new)), name)
            bad = good or expect not in why
            fails += bad
            print(f"{'FAIL' if bad else 'ok  '} cheat, {name}, {what}:\n       {'PROVEN' if good else why}", flush=True)
    print(f"{fails} failure(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
