"""Bench configuration: what is true about THIS table.

psu.py and common.py come unchanged from power-rail-bench and read their
settings from here. The shmoo-dut limits at the bottom are enforced by
host/supply.py before anything reaches psu.py.
"""

# --- Supply: OWON SPE3102, USB-serial ----------------------------------------
PSU_IDN_PREFIX = "OWON,SPE3102" # what *IDN? must start with
PSU_MAX_VOLT = 30.0             # rating; setpoints above are refused by psu.py
PSU_MAX_CURR = 10.0
PSU_PORT = None                 # "COM7" to pin it; None = find by USB vendor ID
PSU_PROBE_VIDS = {0x1A86}       # CH340 bridge inside the supply
PSU_BAUD = 115200               # instrument menu setting

# --- shmoo-dut board limits --------------------------------------------------
# VDUT range for this project (board silkscreen "VDUT 1.8-5.5 V MAX"). Top at
# 5.0 V, below the 5.525 V OVP. The bottom is lower than the silkscreen on
# purpose: the bench stops working around 1.4 V (seen on the board), and a
# supply too low harms nothing, the parts only stop answering.
# Setpoints outside are refused, also from the debug panel. Each DUT narrows this further in
# host/devices.toml.
BENCH_MIN_VDUT_V = 1.3
BENCH_MAX_VDUT_V = 5.0
# OVP may sit a little above the highest setpoint, never above this.
BENCH_MAX_OVP_V = 6.0

# PIO path, shmoo runs only: shortest SCK low phase in system clocks. Measured
# with the loopback test on a Pico 2, 12 test bytes: with MOSI at 12 mA and fast
# slew (firmware config default) every byte passes at 2 clocks low, up to
# 50 MHz; with factory pads only 3 clocks (30 MHz) were safe. 1 clock (75 MHz)
# never works. Faster clocks would measure the Pico, not the chip. The loopback
# page ignores this limit.
PIO_MIN_LOW_CYCLES = 2

# What "Start run" sets before it switches the output on. One fixed OVP for the
# whole project; a run whose highest step is not below it does not start.
RUN_OVP_V = 5.525
RUN_CURRENT_LIMIT_A = 0.050     # constant-current limit: a few memory chips and translators
RUN_OCP_A = 0.10                # trip above that, as a second line
