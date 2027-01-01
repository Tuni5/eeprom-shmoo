# eeprom-shmoo

Shmoo plots of SPI memories: SCK on X, VDUT on Y, N reads per cell.
The Pico moves bytes, the host decides everything, the browser shows it.
Target: the shmoo-dut board rev A with four SPI EEPROMs (U1..U4), a TMP275 and
an RGB status LED.

![shmoo-dut rev A: the four EEPROMs on the left, the level shifters next to them, the Raspberry Pi Pico 2 on the right](docs/board.jpg)

**Built and measured by [Tony Frank](https://tonyfrank.com).** I design, bring up and measure FPGA and memory boards. Got one that doesn't behave? [Write to me](https://tonyfrank.com/#contact).

## Result

![Shmoo maps of the four EEPROMs, supply voltage against SPI clock. All four pass everywhere inside their datasheet limit](docs/four-chips.png)

| Chip | Fastest at 5 V | at 3.3 V | at 1.8 V |
|---|---|---|---|
| Microchip AT25256B | 30 MHz | 30 MHz | 18.8 MHz |
| ST M95256-W | 30 MHz | 25 MHz | 10.7 MHz |
| Microchip 25LC256 | 21.4 MHz | 21.4 MHz | 8.8 MHz |
| onsemi CAT25256 | 21.4 MHz | 21.4 MHz | 12.5 MHz |

One chip of each type, about 25 °C, 20 reads per cell. All four pass everywhere
their datasheet allows.

In the first run the CAT25256 stopped at 13.6 MHz, inside its datasheet limit.
The Pico read MISO at the rising clock edge then, and the Pico and the level
shifters use 20.5 ns of that time. Since January 2027 it reads at the end of the
bit:

![Two maps of the CAT25256, read at the clock edge and read at the end of the bit](docs/cat25256-two-runs.png)

Both runs as a table: [data/shmoo.csv](data/shmoo.csv), one line per cell. The
STDF files are in `runs/`, the KiCad project of the board in
[hardware/](hardware). More on the [project page](https://tonyfrank.com/projects/eeprom-shmoo/).

## Start

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt

mpremote connect COM7 cp firmware/pico/config.py firmware/pico/main.py firmware/pico/status_led.py firmware/pico/rgb_led.py : + reset
python host/server.py                          # then open http://localhost:8000
```

Port `SIM` (Pico and supply) runs everything against simulated instruments.
The simulated chip behaves like the device chosen for the run: the four board EEPROMs (25LC256, AT25256B, M95256-W, CAT25256) with
2-byte addresses, 64-byte pages and a 3 ms write. Its timing is invented,
placed so each part passes its datasheet window with some margin; use it for
the GUI, not for numbers.

The device blocks in `host/devices.toml` carry the datasheet values (supply
range, absolute maximum, page size, maximum clock per supply range) with the
datasheet they come from. Choosing a device in the GUI fills in its supply
range for the sweep.

## Wiring (board rev A, from the bring-up script)

| Signal | GPIO | | Signal | GPIO |
|---|---|---|---|---|
| SCK | GP2 | | CS1 U1 25LC256 | GP8 |
| MOSI | GP3 | | CS2 U2 AT25256B | GP7 |
| MISO | GP4 | | CS3 U3 M95256-W | GP6 |
| VDUT sense | GP26 (/2) | | CS4 U4 CAT25256 | GP5 |
| TMP275 SDA | GP10 (I2C1) | | LED R / G / B | GP13 / GP12 / GP14 |
| TMP275 SCL | GP11, 0x48 | | debug UART TX | GP0 |

Each EEPROM in `host/devices.toml` has its socket (`cs = 1..4`): choosing the
device sets the chip select and locks it, and the server refuses a run on any
other CS. "Complete run (all devices)" in the device list measures U1 to U4 one
after another with the same settings, one JSONL and STDF file each (they share
`complete_run` in their settings); it stops at the first run that fails or is
stopped. Next to the "Shmoo" title, tabs "All, U1 ... U4" choose
what is shown of a complete run: "All" is a 2x2 grid of small shmoos with the
same axes (the device being measured framed in blue, filling live), U1 ... U4
one device large with its table and cells. "Show" lists a complete run as one
entry.

RGB LED: off without a host, white when connected, blue while a run is active,
red after a run that ended with an error (until the next run or disconnect);
it flickers on every command. Brightness: `LED_LEVEL` in the firmware config.

Board temperature: the TMP275 (12 bit, 0.0625 °C) is read at the start of a
run, on every VDUT row and at the end, and every 5 s while no run is active
(kept out of the log), together with VDUT at the chips. The GUI shows both live
in the "Board" status box with the last 20 minutes, in a column right of the shmoo (one value per VDUT row, shaded
by the change since the run started: under 0.5 K, under 2 K, more) and in the
table. STDF has it in MIR TST_TEMP and as PTR `BOARD_TEMP`.

## Bottom right: board check and log

"Log" (bottom right) shows every line to the Pico and the supply; it is
collected all the time and opened on request.

## ADC calibration

The VDUT sense (GP26 through 470 k / 470 k) reads against the Pico's own 3.3 V,
which is not exact: uncalibrated it read 3.35 V where the UT61E showed 3.291 V.
"ADC calibration" (bottom right) sets the supply to 1.5, 3.3 and 4.8 V, reads
the ADC (mean of 256) at each and asks for the meter's reading at VDUT on the
board, prefilled with the supply's own reading (left unchanged, the supply is
the reference). A least-squares line, VDUT = gain x raw + offset, goes to the
Pico (`CAL SET`, file `calib.json` on its flash) with the reference name and
the date; the host reads it on connect and uses it for the Board status box
("VDUT at the chips", "ADC, uncalibrated" in orange without it), every run row
and the board check. The residual per point shows whether the line fits
(over 10 mV: "not linear"). Every run records the calibration it used
(`adc_cal`, null = nominal). Once calibrated, the link reads "ADC calibrated ✓",
dimmed; a click shows the stored values, the ADC against the supply right now,
and asks before calibrating again. The calibration belongs to the board's divider but
lives on the Pico: a Pico moved to another board needs a new one. Code:
`host/calib.py`.

## Board check

For new or repaired hardware: "Board check" at the bottom right.
It runs the bring-up script from the host with the Pico's normal commands and
lists the results like the script did (× closes it again): VDUT through the sense divider
(with the supply on, compared with what the supply measures, 5 %), for U1..U4
status register, WREN, WRDI and whether another chip sets WEL with it, the
TMP275 (answers, 0..60 °C), and the LED cycling red, green, blue, then green
or red. Nothing is stored in `runs/`. Code: `host/boardcheck.py`.

## How a run works

1. Columns: on connect the host asks the Pico for its fastest SPI clock. The
   requested MHz range maps onto the clocks the Pico makes (fastest / k); each
   is set once and must come back as planned. Equal clocks are measured once.
2. The pattern (one page, fixed seed) is written once at 1 MHz and nominal VDUT
   and read back there. A sweep costs one write cycle.
3. Per row: set VDUT, wait 1.5 s, `psu.wait_for_voltage`, record the supply's
   reading and the VDUT sense at the chips (calibrated, see below).
4. Per cell, slowest clock first: set the clock, read the page N times, compare. Failures are
   classified: `late` (every bit is the one before it), `stuck` (all 0 or all 1),
   `bits` (anything else).
5. At the end the pattern is read back at safe conditions once more.

With "Sweep with the supply" on, Start run prepares the supply itself: OVP at a
fixed 5.525 V (a run with a step at or above it does not start), OCP 100 mA,
current limit 50 mA, each read back, then the nominal voltage and
the output on (values in `host/bench/config.py`). The run never switches the
output off; it ends at the nominal voltage, and off is a deliberate click.

Every step is a line in `runs/<time>_<device>_cs<n>.jsonl`. The GUI draws
from these records only, so a finished run looks the same when loaded again.

The same records are written in parallel as STDF V4 (`.stdf` next to the
JSONL), the test data format of the semiconductor industry. STDF has no shmoo
record, so the mapping is ours: each cell is a PTR with the pass rate in % and
a low limit of 100 %, named `SHMOO VDUT=3.300V SCK=31.250MHz`; supply readings
and pattern checks are PTRs too. The details are at the top of `host/stdf.py`.
STDF tools show these as tests, not as a shmoo; the JSONL file keeps what STDF
has no field for (failure signatures, first failing read).

## Reading the plot

Laid out like a test system's shmoo: SCK in MHz on X, faster to the right;
VDUT on Y, higher at the top. A normal part passes on the left and at the top
and fails towards the lower right, with the edge moving right as VDUT rises.

- One column per clock the Pico really made, equal widths, labelled in MHz with
  the period below. Hardware SPI under MicroPython runs from 48 MHz and makes
  48 MHz / 2n: 24, 12, 8, 6, 4.8 MHz … The SCK range is entered in MHz; each
  request rounds down to the next of these clocks, and the GUI lists the clocks
  a range will measure before the run starts. Between 12 and 24 MHz there is
  nothing, so the steps are not even; the labels show where the gaps are.
- The dashed rectangle is the datasheet window per supply range
  (`devices.toml`): the part must pass everywhere inside it. Its right edge sits
  between the last clock at or below the limit and the next one.
- The gray bar right of the last column: the fastest clock the Pico makes.
- `»` in a cell: every bit of the read is the bit before it, MISO was sampled
  one bit late.
- The table below gives per VDUT the shortest passing period, the first fail,
  the datasheet limit and the verdict. `passes up to the bench limit` means no
  clock failed and the datasheet limit is faster than the Pico can clock: the
  chip's real edge lies beyond this bench.

## Serial protocol (firmware/pico/main.py, version 0.8)

```
IDN                       -> IDN shmoo-dut,<board>,<version>,f_sys=<hz>,cs=<n>
SPIMODE HW|PIO            -> OK SPIMODE <mode>     which path drives GP2..GP4
CLK <hz>                  -> OK CLK <actual hz>    hardware SPI clock
PCLK <lo> <hi> <s> <div>  -> OK PCLK ...           PIO: SCK low lo, high hi cycles of
                                                   f_sys/div, MISO read s cycles after the rise
XFER <cs> <hex> <n>       -> OK XFER <hex>         write <hex>, read <n> bytes, CS low throughout
XCHG <hex>                -> OK XCHG <hex>         send and receive at once, CS1 low (loopback)
PAD <role> [<s> <t> <mA>] -> OK PAD <role> <reg>   read or set the pad of SCK/MOSI/MISO/CS1
PCAP <hex byte>           -> OK PCAP <rx> <8 words> PIO: one byte, SCK/MOSI/MISO recorded every clock
ADC <n>                   -> OK ADC <mean raw>
CAL                       -> OK CAL <gain> <offset> <ref> <date>   or OK CAL none
CAL SET <g> <o> <ref> <d> -> OK CAL ...           store the VDUT calibration (calib.json)
TEMP                      -> OK TEMP <celsius>     TMP275; ERR TEMP without a sensor
LED <r> <g> <b>           -> OK LED <r> <g> <b>    RGB status LED colour, 0..255 each
BYE                       -> OK BYE                (status LED off)
errors                    -> ERR <code> <message>
```

## Pad settings

The SPI pads are set in `firmware/pico/config.py`: `MOSI_SLEW_FAST` and
`MOSI_DRIVE_MA` (output edge), `MISO_SCHMITT` (input hysteresis); `None` keeps
MicroPython's setup. The defaults (MOSI 12 mA, fast slew) come from the
loopback experiments with MOSI wired to MISO (bench note): with factory pads,
0->1 changes reached the PIO one system clock late at 2 clocks of SCK low. The
IDN line in the log shows the pad registers of SCK, MOSI, MISO (`pads=...`):
bit 0 fast slew, bit 1 Schmitt trigger, bits 5:4 drive (0 = 2 mA ... 3 = 12 mA).
Every run records the pad settings it ran with.

The loopback page is gone from the GUI. The firmware still has its commands
(`XCHG`, `PCAP`, `PAD` to change a pad until restart), so it can come back
without a new firmware.

## Two SPI engines

- **Hardware SPI**: the RP2040's SPI block. MicroPython clocks it from 48 MHz:
  24, 12, 8, 6 MHz ... (48 MHz / 2n).
- **PIO**: a state machine on the system clock. The SCK period is any whole
  number of system clocks, 8 ns steps at 125 MHz: 62.5, 41.7, 31.25, 25 MHz ...
  An odd number of cycles makes the low phase one cycle longer than the high
  phase (marked `*` in the plot). MISO is read in the last system clock of the
  high phase, which leaves almost the whole period for the chip, the level
  shifters and the Pico. Runs before January 2027 read it at the rising edge, with
  the low phase as the read margin. The input synchronizer is bypassed for MISO
  (`PIO_SYNC_BYPASS` in `firmware/pico/config.py`); with it, the PIO would see
  MISO two cycles late and 62.5 MHz could never pass.
- 20 ns (50 MHz) is not on the 125 MHz grid. `SYS_HZ` in the firmware config
  sets the system clock: 100 or 200 MHz put a symmetric 20 ns on the grid
  (check the RP2040's rated maximum before going above 125 MHz).

Shmoo runs on the PIO stop at 2 system clocks of SCK low (`PIO_MIN_LOW_CYCLES`
in `host/bench/config.py`): 50 MHz on a Pico 2. Measured with MOSI wired to
MISO and 12 test bytes: with factory MOSI pads 2 clocks were not enough (0->1
changes arrive one clock late), with MOSI at 12 mA and fast slew, the firmware
default since 0.6, every byte passes up to 50 MHz.

Firmware 0.1 (hardware SPI only) still works; the PIO choice is then disabled.

## Layout

```
firmware/pico/        MicroPython: config.py, main.py, status_led.py (from protocol-bench), rgb_led.py
host/server.py        HTTP API, serves the GUI
host/pico.py          serial link to the Pico
host/supply.py        open connection, lock and board limits around bench/psu.py
host/bench/           psu.py and common.py from power-rail-bench, unchanged; config.py
host/shmoo.py         the sweep
host/analysis.py      records -> grid, limits, margins
host/stdf.py          STDF V4 writer, the shmoo mapping
host/devices.toml     device data and datasheet limits
host/sim.py           simulated Pico and OWON
ui/index.html         GUI
runs/                 one JSONL and one STDF file per run (JSONL is not in the repository)
data/shmoo.csv        both complete runs as one table
docs/                 the maps above
hardware/             KiCad project and fabrication files of the shmoo-dut board
```

## Not verified on hardware yet

- The actual SPI clock is read from MicroPython's `repr(SPI)`. Check it once
  with the Saleae at a clock that is not a round number.
- The RGB LED colours (common cathode assumed, high = on, as in the bring-up
  script) and the LED_LEVEL brightness.
- EEPROM entries in `devices.toml` come with their datasheets.
