# Build PinV programs with the standard RISC-V GNU toolchain.
#   make                                  -> all demos with default settings
#   make BIT_CYCLES=64 SPI_MODE=3         -> override build-time settings
#   make CHECK=0                          -> skip the timing proof: no certificate, loaders refuse the image
#
# Every program is checked by tools/pinv_check.py after linking: if any
# deadline could be missed, the build fails and no binary is produced.
#
# Settings (clock cycles, so they depend on the chip clock):
#   BIT_CYCLES  UART bit period = clock / baud        (default 347 = 40 MHz / 115200)
#   SPI_MODE    0-3                                   (default 0)
#   SPI_HALF    half SCK period                       (default 20 = 1 MHz at 40 MHz; the checker proves >= 12)
#   I2C_FAST    1 = fast mode, 400 kHz at 40 MHz      (default 0: standard mode, 100 kHz)
#   CLK_HALF    half TCK/SWCLK period, JTAG and SWD   (default 40 = 500 kHz at 40 MHz; the checker proves >= 24)
#   CAN_BIT     CAN bit period                        (default 80 = 500 kbit/s at 40 MHz)
#   I2C_LOW, I2C_HIGH   SCL low and high times         (set by I2C_FAST; see i2c_read.S)

PREFIX  ?= riscv64-unknown-elf-
CC      := $(PREFIX)gcc
OBJCOPY := $(PREFIX)objcopy
OBJDUMP := $(PREFIX)objdump

BIT_CYCLES ?= 347
SPI_MODE   ?= 0
SPI_HALF   ?= 20
CLK_HALF   ?= 40
CAN_BIT    ?= 80
I2C_FAST   ?= 0
ifeq ($(I2C_FAST),1)
I2C_LOW    ?= 56
I2C_HIGH   ?= 31
else
I2C_LOW    ?= 200
I2C_HIGH   ?= 187
endif

DEFS   := -DBIT_CYCLES=$(BIT_CYCLES) -DSPI_MODE=$(SPI_MODE) -DSPI_HALF=$(SPI_HALF) -DCLK_HALF=$(CLK_HALF) -DCAN_BIT=$(CAN_BIT) -DI2C_LOW=$(I2C_LOW) -DI2C_HIGH=$(I2C_HIGH) $(EXTRA)
CFLAGS := -march=rv32ec -mabi=ilp32e -nostdlib -nostartfiles -Os -I. -T link.ld $(DEFS)

PROGRAMS := uart_echo spi_jedec i2c_read ws2812 spi_firewall jtag_idcode swd_dpidr can_send i2c_target ps2_receive

all: $(PROGRAMS:%=build/%.bin)

# Shared routines linked into each program (ws2812 and i2c_target need none, can_send has its own).
LIBS = uart.S
build/ws2812.elf build/can_send.elf build/i2c_target.elf: LIBS =
# These only print: uart_rx is left out.
build/jtag_idcode.elf build/swd_dpidr.elf: LIBS = uart.S bits.S hex.S
build/ps2_receive.elf: LIBS = uart.S hex.S
build/jtag_idcode.elf build/swd_dpidr.elf build/ps2_receive.elf: CFLAGS += -DUART_TX_ONLY

build/%.elf: %.S uart.S bits.S hex.S pinv.h link.ld
	@mkdir -p build
	$(CC) $(CFLAGS) -o $@ $< $(LIBS)

CHECK ?= 1

# The checker proves the exact image that will be loaded and writes a proof
# certificate next to it (build/<name>.proof.json: SHA-256 of the image and the
# per-deadline results). Loaders refuse an image without a matching certificate.
build/%.bin: build/%.elf
	$(OBJCOPY) -O binary $< $@
ifeq ($(CHECK),1)
	@python3 ../tools/pinv_check.py $< --bin $@ --cert build/$*.proof.json \
	    || (rm -f $@ build/$*.proof.json; echo "timing not proven: $@ not built"; exit 1)
endif
	@$(OBJDUMP) -d $< > build/$*.lst
	@echo "$@: $$(stat -c %s $@) bytes"

clean:
	rm -rf build

.PHONY: all clean
.PRECIOUS: build/%.elf
