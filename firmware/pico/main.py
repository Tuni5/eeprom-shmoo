"""Command interface of the shmoo-dut instrument over USB serial.

The Pico knows no memory chip. It sets the SPI clock, moves bytes with one
chip select held low, and reads the VDUT sense input. Everything else
(commands, patterns, verdicts) happens on the host.

Two ways to clock SPI on the same pins (GP2 SCK, GP3 MOSI, GP4 MISO):
  HW   the RP2040's SPI block. MicroPython feeds it 48 MHz: 24, 12, 8 ... MHz.
  PIO  a state machine on the system clock. SCK low for <lo> cycles, high for
       <hi> cycles, MISO read <s> cycles after the rising edge: the period is
       any whole number of system clocks (8 ns at 125 MHz).

One command per line. Every command is answered by one line:

    IDN                       -> IDN shmoo-dut,<board>,<version>,f_sys=<hz>,cs=<n>,
                                 pads=<sck>/<mosi>/<miso>,cal=yes|no  (pad registers, hex)
    SPIMODE HW|PIO            -> OK SPIMODE <mode>
    CLK <hz>                  -> OK CLK <actual hz>                 (HW)
    PCLK <lo> <hi> <s> <div>  -> OK PCLK <lo> <hi> <s> <div>        (PIO)
                                 lo, hi 1..16 cycles, s 0..hi-1, div divides f_sys
    XFER <cs> <hex> <n>       -> OK XFER <hex>      write <hex>, then read <n> bytes
    XCHG <hex>                -> OK XCHG <hex>      send and receive at the same time,
                                                    CS1 low throughout (loopback tests;
                                                    gives a logic analyzer its frame)
    PCAP <hex byte>           -> OK PCAP <rx> <w1> .. <w8>   (PIO only) send one byte like
                                                    XCHG while a second state machine
                                                    records SCK, MOSI, MISO at every system
                                                    clock: 80 samples of 3 bits, 10 per word
    ADC <n>                   -> OK ADC <mean>      mean of <n> raw readings, 0..65535
    TEMP                      -> OK TEMP <celsius>  board temperature, TMP275 (last conversion)
    CAL                       -> OK CAL <gain> <offset> <ref> <date>   or   OK CAL none
    CAL SET <g> <o> <ref> <d> -> OK CAL ...         store the VDUT calibration in calib.json:
                                                    VDUT = gain * ADC mean + offset, computed and
                                                    applied by the host; the Pico only keeps it
    LED <r> <g> <b>           -> OK LED <r> <g> <b> colour of the RGB status LED, 0..255 each
                                                    (scaled by config.LED_LEVEL); IDN and BYE
                                                    set it back to white
    PAD <role> [<s> <t> <mA>] -> OK PAD <role> <reg>  pad of SCK, MOSI, MISO or CS1: read, or set
                                 fast slew s, Schmitt trigger t (0, 1 or - to keep), drive mA
    BYE                       -> OK BYE             (host disconnects, status LED off)

Failures are answered with a single line:  ERR <code> <message>
"""

import json
import os
import sys
from binascii import hexlify, unhexlify

import machine
import rp2
from machine import ADC, I2C, SPI, Pin

import config
from rgb_led import RgbLed
from status_led import StatusLed

NAME = "shmoo-dut"
VERSION = "0.8"
MAX_ADC_SAMPLES = 1000
MAX_PHASE = 16          # PIO delay field: 4 bits with one side-set pin, plus the instruction


class CommandError(Exception):
    """Error with a short machine-readable code for the command protocol."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def board_name():
    """Chip name as reported by MicroPython, e.g. RP2040 or RP2350."""
    machine_id = os.uname().machine
    for chip in ("RP2350", "RP2040"):
        if chip in machine_id:
            return chip
    return machine_id


def parse_int(token, what):
    try:
        return int(token)
    except ValueError:
        raise CommandError("ARG", what + " is not a number: " + token)


# --- hardware SPI -----------------------------------------------------------------

def make_hw_spi(baud):
    hw = SPI(config.SPI_ID, baudrate=baud, polarity=0, phase=0, bits=8,
             firstbit=SPI.MSB, sck=Pin(config.SCK_PIN), mosi=Pin(config.MOSI_PIN),
             miso=Pin(config.MISO_PIN))
    apply_pad_settings()
    return hw


# --- pad settings (experiments on edges and input thresholds) -------------------------
# Pad control register of GPIO n: PADS_BANK0 base + 4 * (n + 1).
# Bit 0 SLEWFAST, bit 1 SCHMITT, bits 5:4 DRIVE (2, 4, 8, 12 mA).

PADS_BANK0 = {"RP2040": 0x4001C000, "RP2350": 0x40038000}
PAD_SLEWFAST = 1 << 0
PAD_SCHMITT = 1 << 1
PAD_DRIVE_MASK = 3 << 4
DRIVE_CODES = {2: 0, 4: 1, 8: 2, 12: 3}


def pad_address(pin):
    return PADS_BANK0[board_name()] + 4 * (pin + 1)


def set_pad_bits(pin, mask, value):
    address = pad_address(pin)
    machine.mem32[address] = (machine.mem32[address] & ~mask) | (value & mask)


# Wanted pad settings per role: [slew_fast, schmitt, drive_ma], None = leave as is.
# Starts from config.py; the PAD command changes it at run time. Every time the
# SPI pins are set up again (SPIMODE, PCLK) these settings are applied again.
def pad_roles():
    return {"SCK": config.SCK_PIN, "MOSI": config.MOSI_PIN, "MISO": config.MISO_PIN,
            "CS1": config.CS_PINS[0]}


pad_wanted = {
    "SCK": [None, None, None],
    "MOSI": [config.MOSI_SLEW_FAST, None, config.MOSI_DRIVE_MA],
    "MISO": [None, config.MISO_SCHMITT, None],
    "CS1": [None, None, None],
}


def apply_pad_settings():
    if board_name() not in PADS_BANK0:
        return
    roles = pad_roles()
    for role, (slew, schmitt, drive) in pad_wanted.items():
        pin = roles[role]
        if slew is not None:
            set_pad_bits(pin, PAD_SLEWFAST, PAD_SLEWFAST if slew else 0)
        if schmitt is not None:
            set_pad_bits(pin, PAD_SCHMITT, PAD_SCHMITT if schmitt else 0)
        if drive is not None:
            set_pad_bits(pin, PAD_DRIVE_MASK, DRIVE_CODES[drive] << 4)


def pad_report():
    """Pad registers of SCK, MOSI, MISO, low 9 bits each, for IDN."""
    if board_name() not in PADS_BANK0:
        return "-"
    pins = (config.SCK_PIN, config.MOSI_PIN, config.MISO_PIN)
    return "/".join("%03x" % (machine.mem32[pad_address(p)] & 0x1FF) for p in pins)


def actual_baud():
    """Clock the SPI block really runs at. The rp2 port keeps it in the repr."""
    return int(str(spi).split("baudrate=")[1].split(",")[0])


# --- PIO SPI, mode 0 ----------------------------------------------------------------
# One bit: MOSI changes with SCK low, SCK stays low for lo cycles; SCK goes high,
# MISO is read s cycles later, SCK stays high for hi cycles in total. The FIFOs
# carry one byte per word; the state machine stops with SCK low when the TX FIFO
# is empty, so pauses between bytes are harmless.
# GPIO inputs pass a 2-cycle synchronizer on their way into the PIO; with
# config.PIO_SYNC_BYPASS it is switched off for MISO (INPUT_SYNC_BYPASS register).

PIO_BASES = (0x50200000, 0x50300000, 0x50400000)    # PIO0, PIO1, PIO2 (RP2350)
INPUT_SYNC_BYPASS = 0x038
PIO_CTRL = 0x000              # bits 3:0 SM_ENABLE, 11:8 CLKDIV_RESTART
ATOMIC_SET = 0x2000           # write-1-to-set alias of every peripheral register
CAPTURE_WORDS = 8             # joined RX FIFO: 8 words of 10 samples

def pio_program(lo, hi, s):
    @rp2.asm_pio(sideset_init=rp2.PIO.OUT_LOW, out_init=rp2.PIO.OUT_LOW,
                 out_shiftdir=rp2.PIO.SHIFT_LEFT, in_shiftdir=rp2.PIO.SHIFT_LEFT,
                 autopull=True, pull_thresh=8, autopush=True, push_thresh=8)
    def spi_mode0(lo=lo, hi=hi, s=s):
        out(pins, 1).side(0)[lo - 1]                  # noqa: F821 (PIO assembler names)
        if s > 0:
            nop().side(1)[s - 1]                      # noqa: F821
        in_(pins, 1).side(1)[hi - s - 1]              # noqa: F821
    return spi_mode0


def start_pio(lo, hi, s, div):
    global sm, sm_prog
    stop_pio()
    sm_prog = pio_program(lo, hi, s)
    sm = rp2.StateMachine(config.PIO_SM, sm_prog, freq=machine.freq() // div,
                          sideset_base=Pin(config.SCK_PIN), out_base=Pin(config.MOSI_PIN),
                          in_base=Pin(config.MISO_PIN))
    if config.PIO_SYNC_BYPASS:
        machine.mem32[PIO_BASES[config.PIO_SM // 4] + INPUT_SYNC_BYPASS] |= 1 << config.MISO_PIN
    apply_pad_settings()
    sm.active(1)


def stop_pio():
    global sm, sm_prog
    if sm is not None:
        sm.active(0)
        rp2.PIO(config.PIO_SM // 4).remove_program(sm_prog)
    sm = sm_prog = None


# The recorder: reads the three SPI pins (SCK, MOSI, MISO are GP2..GP4) at every
# system clock. It starts in the same cycle as the SPI state machine and stops by
# itself when its joined RX FIFO is full.
@rp2.asm_pio(in_shiftdir=rp2.PIO.SHIFT_LEFT, autopush=True, push_thresh=30,
             fifo_join=rp2.PIO.JOIN_RX)
def recorder():
    in_(pins, 3)                                      # noqa: F821


def pio_capture(byte):
    pio = config.PIO_SM // 4
    base = PIO_BASES[pio]
    rec_id = config.PIO_SM + 1
    rec = rp2.StateMachine(rec_id, recorder, freq=machine.freq(), in_base=Pin(config.SCK_PIN))
    try:
        machine.mem32[base + INPUT_SYNC_BYPASS] |= 7 << config.SCK_PIN   # same latency on all three
        sm.active(0)
        while sm.rx_fifo():
            sm.get()
        sm.put(byte << 24)                             # waits in the FIFO until both start
        mask = (1 << (config.PIO_SM % 4)) | (1 << (rec_id % 4))
        machine.mem32[base + ATOMIC_SET + PIO_CTRL] = mask | (mask << 8)  # start both, same cycle
        received = sm.get() & 0xFF
        words = [rec.get() for _ in range(CAPTURE_WORDS)]
    finally:
        rec.active(0)
        rp2.PIO(pio).remove_program(recorder)
        sm.active(1)
    return received, words


def pio_transfer(out, n):
    for b in out:
        sm.put(b << 24)
        sm.get()                                      # what came back while writing
    data = bytearray(n)
    for i in range(n):
        sm.put(0)
        data[i] = sm.get() & 0xFF
    return data


# --- commands -----------------------------------------------------------------------

def command_idn(args):
    led.set_connected(True)
    print("IDN %s,%s,%s,f_sys=%d,cs=%d,pads=%s,cal=%s"
          % (NAME, board_name(), VERSION, machine.freq(), len(cs_pins), pad_report(),
             "yes" if cal_load() else "no"))


def command_spimode(args):
    global mode, spi
    if len(args) != 1 or args[0].upper() not in ("HW", "PIO"):
        raise CommandError("ARG", "usage: SPIMODE HW|PIO")
    wanted = args[0].upper()
    if wanted == "PIO" and mode != "PIO":
        start_pio(4, 4, 0, 16)                        # slow and safe until PCLK
    elif wanted == "HW" and mode != "HW":
        stop_pio()
        spi = make_hw_spi(config.SAFE_HZ)             # takes the pins back
    mode = wanted
    print("OK SPIMODE " + mode)


def command_clk(args):
    if mode != "HW":
        raise CommandError("MODE", "CLK is for SPIMODE HW; use PCLK")
    if len(args) != 1:
        raise CommandError("ARG", "usage: CLK <hz>")
    hz = parse_int(args[0], "clock")
    if hz < 10000:
        raise CommandError("ARG", "clock below 10 kHz")
    spi.init(baudrate=hz)
    print("OK CLK %d" % actual_baud())


def command_pclk(args):
    if mode != "PIO":
        raise CommandError("MODE", "PCLK is for SPIMODE PIO")
    if len(args) != 4:
        raise CommandError("ARG", "usage: PCLK <lo> <hi> <s> <div>")
    lo, hi, s, div = (parse_int(a, "PCLK value") for a in args)
    if not (1 <= lo <= MAX_PHASE and 1 <= hi <= MAX_PHASE):
        raise CommandError("ARG", "lo and hi must be 1..%d" % MAX_PHASE)
    if not 0 <= s < hi:
        raise CommandError("ARG", "s must be 0..hi-1")
    if div < 1 or machine.freq() % div:
        raise CommandError("ARG", "div must divide f_sys, or the clock jitters")
    start_pio(lo, hi, s, div)
    print("OK PCLK %d %d %d %d" % (lo, hi, s, div))


def command_xfer(args):
    if len(args) != 3:
        raise CommandError("ARG", "usage: XFER <cs> <hex> <n>")
    index = parse_int(args[0], "cs")
    if not 1 <= index <= len(cs_pins):
        raise CommandError("ARG", "cs must be 1..%d" % len(cs_pins))
    try:
        out = unhexlify(args[1])
    except ValueError:
        raise CommandError("ARG", "not hex: " + args[1][:16])
    n = parse_int(args[2], "read count")
    if not 0 <= n <= config.MAX_READ:
        raise CommandError("ARG", "read count must be 0..%d" % config.MAX_READ)

    cs = cs_pins[index - 1]
    cs.value(0)
    try:
        if mode == "PIO":
            data = pio_transfer(out, n)
        else:
            spi.write(out)
            data = spi.read(n, 0x00) if n else b""
    finally:
        cs.value(1)
    print("OK XFER " + (hexlify(data).decode() if data else "-"))


def command_xchg(args):
    if len(args) != 1:
        raise CommandError("ARG", "usage: XCHG <hex>")
    try:
        out = unhexlify(args[0])
    except ValueError:
        raise CommandError("ARG", "not hex: " + args[0][:16])
    if not 1 <= len(out) <= config.MAX_READ:
        raise CommandError("ARG", "1..%d bytes" % config.MAX_READ)
    data = bytearray(len(out))
    cs = cs_pins[0]
    cs.value(0)
    try:
        if mode == "PIO":
            for i, b in enumerate(out):
                sm.put(b << 24)
                data[i] = sm.get() & 0xFF
        else:
            spi.write_readinto(out, data)
    finally:
        cs.value(1)
    print("OK XCHG " + hexlify(data).decode())


def command_pcap(args):
    if mode != "PIO":
        raise CommandError("MODE", "PCAP is for SPIMODE PIO")
    if config.MOSI_PIN != config.SCK_PIN + 1 or config.MISO_PIN != config.SCK_PIN + 2:
        raise CommandError("PINS", "PCAP needs SCK, MOSI, MISO on three consecutive GPIOs")
    if config.PIO_SM % 4 == 3:
        raise CommandError("PINS", "PCAP needs the state machine after PIO_SM in the same PIO")
    if len(args) != 1 or len(args[0]) != 2:
        raise CommandError("ARG", "usage: PCAP <hex byte>")
    try:
        byte = unhexlify(args[0])[0]
    except ValueError:
        raise CommandError("ARG", "not hex: " + args[0])
    cs = cs_pins[0]
    cs.value(0)
    try:
        received, words = pio_capture(byte)
    finally:
        cs.value(1)
    print("OK PCAP %02x %s" % (received, " ".join("%08x" % w for w in words)))


def command_pad(args):
    """PAD <role>  or  PAD <role> <slew 0|1|-> <schmitt 0|1|-> <drive mA|->"""
    if board_name() not in PADS_BANK0:
        raise CommandError("BOARD", "pad registers unknown for " + board_name())
    if len(args) not in (1, 4) or args[0].upper() not in pad_wanted:
        raise CommandError("ARG", "usage: PAD SCK|MOSI|MISO|CS1 [<slew 0|1|-> <schmitt 0|1|-> <mA|->]")
    role = args[0].upper()
    if len(args) == 4:
        def flag(token):
            if token == "-":
                return None
            if token not in ("0", "1"):
                raise CommandError("ARG", "0, 1 or -: " + token)
            return token == "1"
        drive = None if args[3] == "-" else parse_int(args[3], "drive")
        if drive is not None and drive not in DRIVE_CODES:
            raise CommandError("ARG", "drive must be 2, 4, 8 or 12 mA")
        pad_wanted[role] = [flag(args[1]), flag(args[2]), drive]
        apply_pad_settings()
    print("OK PAD %s %03x" % (role, machine.mem32[pad_address(pad_roles()[role])] & 0x1FF))


def command_adc(args):
    n = parse_int(args[0], "sample count") if args else 16
    if not 1 <= n <= MAX_ADC_SAMPLES:
        raise CommandError("ARG", "sample count must be 1..%d" % MAX_ADC_SAMPLES)
    total = 0
    for _ in range(n):
        total += vdut.read_u16()
    print("OK ADC %d" % (total // n))


# --- TMP275 ---------------------------------------------------------------------------
TMP_TEMP, TMP_CONFIG = 0x00, 0x01
TMP_12BIT = b"\x60"                                   # R1 R0 = 11: 0.0625 C


def temp_setup():
    """12-bit resolution. False if no sensor answers (breadboard)."""
    try:
        i2c.writeto_mem(config.TEMP_ADDR, TMP_CONFIG, TMP_12BIT)
        return True
    except OSError:
        return False


def command_temp(args):
    global temp_ready
    if not temp_ready:
        temp_ready = temp_setup()                     # sensor may have come later
    try:
        d = i2c.readfrom_mem(config.TEMP_ADDR, TMP_TEMP, 2)
    except OSError:
        temp_ready = False
        raise CommandError("TEMP", "no TMP275 at 0x%02x" % config.TEMP_ADDR)
    v = ((d[0] << 8) | d[1]) >> 4
    if v & 0x800:
        v -= 4096
    print("OK TEMP %.4f" % (v * 0.0625))


def command_led(args):
    if not config.RGB_LED:
        raise CommandError("LED", "no RGB LED configured")
    if len(args) != 3:
        raise CommandError("ARG", "usage: LED <r> <g> <b>")
    rgb = tuple(parse_int(a, "colour") for a in args)
    if not all(0 <= c <= 255 for c in rgb):
        raise CommandError("ARG", "colour values must be 0..255")
    led.set_colour(rgb)
    print("OK LED %d %d %d" % rgb)


# --- VDUT calibration, kept on the Pico's flash ----------------------------------------
CAL_FILE = "calib.json"


def cal_load():
    try:
        with open(CAL_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def cal_line(cal):
    return "OK CAL %s %s %s %s" % (repr(cal["gain"]), repr(cal["offset"]), cal["ref"], cal["date"])


def command_cal(args):
    if not args:
        cal = cal_load()
        print(cal_line(cal) if cal else "OK CAL none")
        return
    if len(args) != 5 or args[0].upper() != "SET":
        raise CommandError("ARG", "usage: CAL  or  CAL SET <gain> <offset> <ref> <date>")
    try:
        cal = {"gain": float(args[1]), "offset": float(args[2]), "ref": args[3], "date": args[4]}
    except ValueError:
        raise CommandError("ARG", "gain and offset must be numbers")
    with open(CAL_FILE + ".new", "w") as f:              # a reset while writing leaves the old file
        json.dump(cal, f)
    os.rename(CAL_FILE + ".new", CAL_FILE)
    print(cal_line(cal))


def command_bye(args):
    led.set_connected(False)
    print("OK BYE")


COMMANDS = {
    "IDN": command_idn,
    "SPIMODE": command_spimode,
    "CLK": command_clk,
    "PCLK": command_pclk,
    "XFER": command_xfer,
    "XCHG": command_xchg,
    "PCAP": command_pcap,
    "PAD": command_pad,
    "ADC": command_adc,
    "TEMP": command_temp,
    "LED": command_led,
    "CAL": command_cal,
    "BYE": command_bye,
}


def handle_line(line):
    parts = line.split()
    if not parts:
        return
    led.blink()
    name, args = parts[0].upper(), parts[1:]
    command = COMMANDS.get(name)
    if command is None:
        raise CommandError("CMD", "unknown command: " + name)
    command(args)


if config.SYS_HZ:
    machine.freq(config.SYS_HZ)
if config.RGB_LED:
    led = RgbLed(config.RGB_LED, config.LED_LEVEL, config.BLINK_MS)
else:
    led = StatusLed(config.STATUS_LED, config.BLINK_MS)
cs_pins = [Pin(p, Pin.OUT, value=1) for p in config.CS_PINS]
mode = "HW"
sm = sm_prog = None
spi = make_hw_spi(config.SAFE_HZ)
vdut = ADC(config.VDUT_ADC_PIN)
i2c = I2C(config.TEMP_I2C_ID, sda=Pin(config.TEMP_SDA_PIN), scl=Pin(config.TEMP_SCL_PIN),
          freq=100000)
temp_ready = temp_setup()


def main():
    while True:
        line = sys.stdin.readline()
        try:
            handle_line(line)
        except CommandError as error:
            print("ERR %s %s" % (error.code, error.message))
        except Exception as error:
            # Keep the command loop alive; the host sees what went wrong.
            print("ERR INTERNAL %s: %s" % (type(error).__name__, error))


main()
