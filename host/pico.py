"""Serial link to the Pico instrument.

Speaks the line protocol documented in firmware/pico/main.py. Every line in
both directions goes into buslog, so the GUI can show what went over the wire.
"""

import threading
import time
from collections import deque
from dataclasses import dataclass

import serial

import buslog
import sim

DEFAULT_TIMEOUT_S = 5.0
# VDUT sense without calibration: ADC reference taken as 3.3 V, divider 470 k / 470 k.
NOMINAL_GAIN = 3.3 * 2.0 / 65535
VDUT_SAMPLES = 64
TEMP_HISTORY = 240              # TEMP readings kept for the GUI: 20 min at one per 5 s


class PicoError(Exception):
    """The Pico answered with ERR, did not answer, or is not connected."""


@dataclass(frozen=True)
class Identity:
    name: str
    board: str
    version: str
    f_sys_hz: int
    cs_count: int


class PicoLink:
    def __init__(self, timeout_s: float = DEFAULT_TIMEOUT_S):
        self._timeout_s = timeout_s
        self._port = None
        self._lock = threading.Lock()
        self.identity: Identity | None = None
        self.port_name: str | None = None
        self.spi_max_hz: int | None = None   # fastest clock the SPI block makes
        self.has_pio = False                  # firmware 0.2 and later
        self.has_led = False                  # RGB status LED, firmware 0.7 and later
        self.last_temp_c: float | None = None # board temperature, last TEMP answer
        self.cal: dict | None = None          # VDUT calibration stored on the Pico (firmware 0.8)
        self.temp_history = deque(maxlen=TEMP_HISTORY)   # (unix time, C) of every TEMP
        self.last_vdut_v: float | None = None
        self.vdut_history = deque(maxlen=TEMP_HISTORY)   # (unix time, V) of every vdut()

    @property
    def connected(self) -> bool:
        return self._port is not None

    def open(self, port_name: str) -> Identity:
        self.close()
        if port_name == sim.PORT:
            port = sim.SimPicoPort()
        else:
            try:
                port = serial.Serial(port_name, timeout=self._timeout_s)
            except serial.SerialException as error:
                raise PicoError(f"cannot open {port_name}: {error}") from error
            port.reset_input_buffer()
        self._port = port
        try:
            reply = self._exchange("IDN", "IDN ")
            self.identity = _parse_identity(reply)
            try:
                self.spi_mode("HW")                        # in case a session left it on PIO
                self.has_pio = True
            except PicoError as error:
                if "CMD" not in str(error):
                    raise
                self.has_pio = False                       # firmware 0.1: hardware SPI only
            self.spi_max_hz = self.clock(1_000_000_000)    # asking too much gives the maximum
            self.clock(1_000_000)
            self.has_led = self._optional(lambda: self.led("idle"))
            self.temp()
            self.read_cal()
        except PicoError:
            self.close()
            raise
        self.port_name = port_name
        return self.identity

    def close(self) -> None:
        """Say BYE (turns the status LED off), then release the port."""
        if self._port is not None and self.identity is not None:
            try:
                self._exchange("BYE", "OK BYE")
            except PicoError:
                pass  # Pico already gone: closing anyway
        with self._lock:
            if self._port is not None:
                try:
                    self._port.close()
                except serial.SerialException:
                    pass  # port already gone
            self._port = None
            self.identity = None
            self.port_name = None
            self.spi_max_hz = None
            self.has_pio = False
            self.has_led = False
            self.last_temp_c = None
            self.cal = None
            self.temp_history.clear()
            self.last_vdut_v = None
            self.vdut_history.clear()

    def clock(self, hz: float) -> int:
        """Set the SPI clock. Returns the clock the Pico really runs at."""
        reply = self._exchange(f"CLK {int(round(hz))}", "OK CLK")
        return int(reply.split()[2])

    def spi_mode(self, mode: str) -> None:
        """HW: the SPI block. PIO: the state machine on the system clock."""
        self._exchange(f"SPIMODE {mode}", "OK SPIMODE")

    def pio_clock(self, lo: int, hi: int, s: int, div: int) -> None:
        """PIO SCK: low lo, high hi cycles of f_sys / div; MISO read s cycles after the rise."""
        self._exchange(f"PCLK {lo} {hi} {s} {div}", "OK PCLK")

    def xfer(self, cs: int, out: bytes, n_read: int) -> bytes:
        """Write `out` and read `n_read` bytes with chip select `cs` held low."""
        reply = self._exchange(f"XFER {cs} {out.hex()} {n_read}", "OK XFER")
        data = reply.split()[2]
        return b"" if data == "-" else bytes.fromhex(data)

    PAD_ROLES = ("SCK", "MOSI", "MISO", "CS1")
    DRIVE_MA = (2, 4, 8, 12)

    def pad(self, role: str, slew_fast: bool | None = None, schmitt: bool | None = None,
            drive_ma: int | None = None, write: bool = False) -> dict:
        """Read the pad of an SPI pin, or set it (None keeps a setting). Firmware 0.6+."""
        line = f"PAD {role}"
        if write:
            flag = lambda v: "-" if v is None else ("1" if v else "0")
            line += f" {flag(slew_fast)} {flag(schmitt)} {'-' if drive_ma is None else drive_ma}"
        reg = int(self._exchange(line, "OK PAD").split()[3], 16)
        return decode_pad(role, reg)

    def pads(self) -> list[dict] | None:
        """All four SPI pads, or None if the firmware has no PAD command."""
        try:
            return [self.pad(role) for role in self.PAD_ROLES]
        except PicoError as error:
            if "CMD" in str(error) or "BOARD" in str(error):
                return None
            raise

    def adc(self, samples: int = 16, log: bool = True) -> int:
        """Mean raw reading of the VDUT sense input, 0..65535."""
        reply = self._exchange(f"ADC {samples}", "OK ADC", log)
        return int(reply.split()[2])

    def vdut(self, samples: int = VDUT_SAMPLES, log: bool = True) -> float:
        """VDUT at the chips in V: with the calibration stored on the Pico, else nominal."""
        self.last_vdut_v = self.to_volts(self.adc(samples, log))
        self.vdut_history.append((time.time(), self.last_vdut_v))
        return self.last_vdut_v

    def to_volts(self, raw: float) -> float:
        if self.cal:
            return self.cal["gain"] * raw + self.cal["offset"]
        return NOMINAL_GAIN * raw

    def read_cal(self) -> dict | None:
        """Read the calibration from the Pico. None if none is stored or before firmware 0.8."""
        try:
            parts = self._exchange("CAL", "OK CAL").split()
        except PicoError as error:
            if not str(error).startswith("ERR CMD"):
                raise
            parts = []
        self.cal = (None if len(parts) < 6 else
                    {"gain": float(parts[2]), "offset": float(parts[3]), "ref": parts[4], "date": parts[5]})
        return self.cal

    def write_cal(self, gain: float, offset: float, ref: str, date: str) -> dict:
        """Store a calibration on the Pico; the Pico's answer is read back and used."""
        self._exchange(f"CAL SET {gain!r} {offset!r} {ref} {date}", "OK CAL")
        self.vdut_history.clear()                 # old readings were on the old scale
        return self.read_cal()

    LED_COLOURS = {"idle": (255, 255, 255), "run": (0, 0, 255), "error": (255, 0, 0),
                   "pass": (0, 255, 0), "red": (255, 0, 0), "green": (0, 255, 0), "blue": (0, 0, 255)}

    def led(self, state: str) -> None:
        """Colour of the board's RGB status LED: idle, run, error, pass, or red/green/blue."""
        r, g, b = self.LED_COLOURS[state]
        self._exchange(f"LED {r} {g} {b}", "OK LED")

    def temp(self, log: bool = True) -> float | None:
        """Board temperature in C (TMP275), or None without a sensor or before firmware 0.7.
        log=False keeps the GUI's idle polling out of the bus log."""
        try:
            self.last_temp_c = float(self._exchange("TEMP", "OK TEMP", log).split()[2])
            self.temp_history.append((time.time(), self.last_temp_c))
        except PicoError as error:
            if not str(error).startswith(("ERR CMD", "ERR TEMP")):
                raise
            self.last_temp_c = None
        return self.last_temp_c

    def _optional(self, command) -> bool:
        """Run a command the firmware may not have. False if it answered ERR CMD or LED."""
        try:
            command()
            return True
        except PicoError as error:
            if str(error).startswith(("ERR CMD", "ERR LED")):
                return False
            raise

    def _exchange(self, line: str, final_prefix: str, log: bool = True) -> str:
        """Send one command, return the reply starting with `final_prefix`."""
        with self._lock:
            if self._port is None:
                raise PicoError("Pico is not connected")
            if log:
                buslog.add("pico", "->", line)
            try:
                self._port.write((line + "\n").encode("ascii"))
            except serial.SerialException as error:
                raise PicoError(f"serial port lost ({error}); unplugged or reset?") from error
            while True:
                try:
                    raw = self._port.readline()
                except serial.SerialException as error:
                    raise PicoError(f"serial port lost ({error}); unplugged or reset?") from error
                if not raw:
                    raise PicoError(f"no answer to {line.split()[0]} within {self._timeout_s} s")
                reply = raw.decode("ascii", errors="replace").strip()
                if log or reply.startswith("ERR"):
                    buslog.add("pico", "<-", reply)
                if reply.startswith("ERR"):
                    raise PicoError(reply)
                if reply.startswith(final_prefix):
                    return reply


def decode_pad(role: str, reg: int) -> dict:
    """Pad control register: bit 0 fast slew, 1 Schmitt, 2 pull-down, 3 pull-up, 5:4 drive."""
    return {"role": role, "raw": f"{reg:03x}", "slew_fast": bool(reg & 1), "schmitt": bool(reg & 2),
            "pull_down": bool(reg & 4), "pull_up": bool(reg & 8),
            "drive_ma": PicoLink.DRIVE_MA[(reg >> 4) & 3]}


def _parse_identity(line: str) -> Identity:
    # IDN shmoo-dut,RP2040,0.1,f_sys=125000000,cs=1
    fields = line.removeprefix("IDN ").split(",")
    values = dict(f.split("=", 1) for f in fields if "=" in f)
    try:
        return Identity(name=fields[0], board=fields[1], version=fields[2],
                        f_sys_hz=int(values["f_sys"]), cs_count=int(values["cs"]))
    except (IndexError, KeyError, ValueError) as error:
        raise PicoError(f"unexpected IDN answer: {line}") from error
