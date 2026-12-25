#!/bin/sh
# Rebuild every test binary and its proof certificate from firmware/.
# The certificate (<name>.proof.json) is what test.py checks before loading.
set -e
cd "$(dirname "$0")/../../firmware"
out=../test/programs
build() {   # name  program  make-arguments...
    name=$1; prog=$2; shift 2
    rm -rf build
    make -s "$@" build/$prog.bin >/dev/null
    cp build/$prog.bin $out/$name.bin
    cp build/$prog.proof.json $out/$name.proof.json
    echo "$name: $(stat -c %s $out/$name.bin) bytes, $(python3 -c "import json;print(json.load(open('$out/$name.proof.json'))['status'])")"
}
build uart_echo        uart_echo    BIT_CYCLES=64
build uart_echo_locked uart_echo    BIT_CYCLES=64 EXTRA=-DPINV_LOCKED
for m in 0 1 2 3; do
build spi_jedec_mode$m spi_jedec    BIT_CYCLES=64 SPI_HALF=12 SPI_MODE=$m
done
build i2c_read         i2c_read     BIT_CYCLES=64 EXTRA=-DI2C_LIMIT=1000
build i2c_read_fast    i2c_read     BIT_CYCLES=64 I2C_FAST=1 EXTRA=-DI2C_LIMIT=1000
build ws2812           ws2812
build spi_firewall     spi_firewall BIT_CYCLES=64
# Protocols added as programs only (test_protocols.py). Each *_wrong image has
# its timing proven and one mistake in the protocol: its test must fail.
build jtag_idcode       jtag_idcode BIT_CYCLES=64 CLK_HALF=24
build jtag_idcode_wrong jtag_idcode BIT_CYCLES=64 CLK_HALF=24 EXTRA=-DJTAG_RESET=2
build swd_dpidr         swd_dpidr   BIT_CYCLES=64 CLK_HALF=24
build swd_dpidr_wrong   swd_dpidr   BIT_CYCLES=64 CLK_HALF=24 EXTRA=-DSWD_SWITCH=0xE73C
build can_send          can_send    BIT_CYCLES=64
build can_send_wrong    can_send    BIT_CYCLES=64 EXTRA=-DCAN_POLY=0x4591
build i2c_target        i2c_target  EXTRA=-DI2C_LIMIT=4000
build i2c_target_wrong  i2c_target  EXTRA="-DI2C_LIMIT=4000 -DI2C_HOLD=130"
build ps2_receive       ps2_receive BIT_CYCLES=64
build ps2_receive_wrong ps2_receive BIT_CYCLES=64 EXTRA=-DPS2_SAMPLE=1600
# a cheat with perfect timing, for test_cheat_needs_a_proof
python3 ../tools/prove_tests/run.py --write-cheat $out/cheat_spi_hardcoded
rm -rf build
