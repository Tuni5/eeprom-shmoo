"""Board wiring of the shmoo-dut instrument."""

# Hardware SPI0. GP2..GP5 are also the PIO pins on the board.
SPI_ID = 0
SCK_PIN = 2
MOSI_PIN = 3
MISO_PIN = 4

# Chip selects, CS1 first. Board rev A (bring-up script): CS1..CS4 select
# U1 25LC256, U2 AT25256B, U3 M95256-W, U4 CAT25256. host/devices.toml ties each
# device to its CS.
CS_PINS = (8, 7, 6, 5)

# Clock after power-up and for everything that is not a measurement.
SAFE_HZ = 1000000

# PIO state machine for the second SPI path (0..3 = PIO0, 4..7 = PIO1).
PIO_SM = 0

# GPIO inputs reach the PIO through a 2-cycle synchronizer, so an "in" would
# see MISO as it was two system clocks earlier. True bypasses it for MISO: the
# PIO reads the pin in the cycle of the "in" instruction, which is what the
# timing on the host assumes. At 62.5 MHz there is no room for the 2 cycles.
PIO_SYNC_BYPASS = True

# Pad experiments: why do 0->1 changes reach the PIO one clock late at 2 clocks
# of SCK low? None leaves the pad as MicroPython sets it up (reset values:
# Schmitt trigger on, slow slew, 4 mA). Change one at a time, upload config.py,
# run the loopback at 50 MHz. IDN reports the pad registers so the log shows
# what was really set.
# Measured on a Pico 2 (loopback, 12 test bytes, 20 reads each, SCK factory):
# with factory MOSI pads (4 mA, slow) 0->1 changes arrive one clock late at
# 2 clocks of SCK low; 8 mA fast fixes most bytes, only 12 mA fast fixes all
# up to 50 MHz. SCK stays at factory settings: fast SCK edges made 50 MHz worse.
MISO_SCHMITT = None      # False: input without hysteresis, one threshold for 0 and 1
MOSI_SLEW_FAST = True    # True: fast output edges
MOSI_DRIVE_MA = 12       # 2, 4, 8 or 12 mA

# System clock. None keeps MicroPython's default (125 MHz on RP2040). The PIO
# clocks SCK in whole system clocks: 125 MHz gives 8 ns steps; 100 or 200 MHz
# put a symmetric 20 ns (50 MHz) on the grid. Above 125 MHz check the current
# RP2040 datasheet for the rated maximum before using it.
SYS_HZ = None

# VDUT sense divider (470 k / 470 k) on the board. Read on the breadboard too,
# the host ignores it unless a divider is configured there.
VDUT_ADC_PIN = 26

# Status LED: on while a host is connected, flickers on every command.
# RGB_LED (board rev A: R GP13, G GP12, B GP14, high = on) takes over from the
# on-board LED: white when connected, the host colours it during a run (LED
# command). LED_LEVEL is full brightness per colour, 0..1; the board LED is
# bright, the bring-up script used 0.04. None: on-board LED STATUS_LED instead.
RGB_LED = (13, 12, 14)
LED_LEVEL = 0.04
STATUS_LED = "LED"
BLINK_MS = 40

# TMP275 board temperature sensor, I2C1 on GP10 (SDA) and GP11 (SCL), 0x48.
# Set to 12-bit resolution (0.0625 C, about 220 ms per conversion, continuous).
# TEMP answers ERR when nothing answers there (breadboard).
TEMP_I2C_ID = 1
TEMP_SDA_PIN = 10
TEMP_SCL_PIN = 11
TEMP_ADDR = 0x48

# Largest single read, in bytes.
MAX_READ = 4096
