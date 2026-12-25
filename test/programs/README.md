# Test programs

Prebuilt binaries loaded by `test/test.py`, so the tests (including gate-level runs in CI) do not need a RISC-V toolchain. They are built with short periods to keep simulations fast.

| File | Source | Build command (from `firmware/`) |
|---|---|---|
| `uart_echo.bin` | `uart_echo.S` | `make BIT_CYCLES=64` |
| `spi_jedec_mode<N>.bin` | `spi_jedec.S` | `make BIT_CYCLES=64 SPI_HALF=12 SPI_MODE=<N>` |
| `i2c_read.bin` | `i2c_read.S` | `make BIT_CYCLES=64 EXTRA=-DI2C_LIMIT=1000` |
| `i2c_read_fast.bin` | `i2c_read.S` | `make BIT_CYCLES=64 I2C_FAST=1 EXTRA=-DI2C_LIMIT=1000` |
| `uart_echo_locked.bin` | `uart_echo.S` | `make BIT_CYCLES=64 EXTRA=-DPINV_LOCKED` |
| `cheat_spi_hardcoded.bin` | made by `tools/prove_tests/run.py` | a cheat: talks to the flash, prints a constant. Its timing is proven, its function is refused |
| `ws2812.bin` | `ws2812.S` | `make` (defaults: 40 MHz timings) |
| `spi_firewall.bin` | `spi_firewall.S` | `make BIT_CYCLES=64` |
| `jtag_idcode.bin`, `swd_dpidr.bin` | `jtag_idcode.S`, `swd_dpidr.S` | `make BIT_CYCLES=64 CLK_HALF=24` |
| `can_send.bin` | `can_send.S` | `make BIT_CYCLES=64` (`CAN_BIT=80`: 500 kbit/s) |
| `i2c_target.bin` | `i2c_target.S` | `make EXTRA=-DI2C_LIMIT=4000` |
| `ps2_receive.bin` | `ps2_receive.S` | `make BIT_CYCLES=64` |

The last five programs are tested by `test/test_protocols.py`. Each has a wrong build: its timing is proven too, but it makes one protocol mistake, and the same test must refuse it.

| File | Added to the build | The mistake |
|---|---|---|
| `jtag_idcode_wrong.bin` | `-DJTAG_RESET=2` | 2 reset clocks instead of 5 |
| `swd_dpidr_wrong.bin` | `-DSWD_SWITCH=0xE73C` | sends the switch from SWD to JTAG |
| `can_send_wrong.bin` | `-DCAN_POLY=0x4591` | one wrong bit in the CRC polynomial |
| `i2c_target_wrong.bin` | `-DI2C_HOLD=130` | SDA moves later than the I2C specification allows |
| `ps2_receive_wrong.bin` | `-DPS2_SAMPLE=1600` | samples DATA after it may have changed |

After changing a program, rebuild it and copy `firmware/build/<name>.bin` here. `UART_BIT_CYCLES` and `SPI_HALF` in `test.py`, and `JTAG_HALF`, `SWD_HALF` and `CAN_BIT` in `test_protocols.py`, must match the build settings.

Every binary here passes the timing proof (`tools/pinv_check.py`), and the tests check the same thing on the RTL: `DeadlineMonitor` fails a test if any WAIT_UNTIL is reached after its deadline.

Rebuild all of them, with their proof certificates (`<name>.proof.json`): `./build.sh`. The tests refuse to load an image whose certificate does not match it byte for byte.
