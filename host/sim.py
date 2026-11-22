"""Simulated Pico and OWON for working on the GUI without hardware.

Choose "SIM" as the port. Both simulators speak the same lines as the real
instruments, so everything above them (pico.py, psu.py, the sweep) runs
unchanged. The simulated chip behaves like the device chosen for the run
(flash or EEPROM commands, address width, page size, write time), and its
output delay grows as VDUT drops. The timing numbers are invented, loosely
placed so each part passes its datasheet window with some margin. Nothing
here is a measurement.
"""

import math
import random
import time

import pyvisa
from pyvisa import constants

PORT = "SIM"

# Shared between the simulators and the server:
#   vdut    the simulated supply drives the chip; without one it sits on 3V3
#   device  the devices.toml block of the run, set by the server at start
state = {"vdut": 3.3, "device": None}

CLK_PERI_HZ = 48_000_000         # MicroPython clocks the SPI block from 48 MHz (seen on hardware)
F_SYS_HZ = 125_000_000           # system clock, drives the PIO path
SYNC_CYCLES = 0                  # the firmware bypasses the input synchronizer for MISO
WIRE_NS = 1.5                    # translators and wiring, added to every delay

# Invented timing per device: delay = base + d_ref * ((v_ref - knee) / (V - knee)) ** 1.5
# The chip stops answering below v_dead.
TIMING = {
    "w25q64":   dict(base=3.0, d_ref=3.5, v_ref=3.3, knee=1.6, v_dead=1.95),
    "25lc256":  dict(base=0.0, d_ref=26.0, v_ref=5.0, knee=0.3, v_dead=1.75),
    "at25256b": dict(base=0.0, d_ref=13.0, v_ref=5.0, knee=0.5, v_dead=1.60),
    "m95256w":  dict(base=0.0, d_ref=15.0, v_ref=5.0, knee=0.6, v_dead=1.95),
    "cat25256": dict(base=0.0, d_ref=12.0, v_ref=5.0, knee=0.2, v_dead=1.55),
}
DEFAULT_DEVICE = {"id": "w25q64", "addr_bytes": 3, "page_size": 256, "needs_erase": True,
                  "jedec": "EF4017"}


def spi_actual_hz(baud: float) -> int:
    """Clock the RP2040 SPI block runs at (pico-sdk spi_set_baudrate)."""
    prescale = 2
    while prescale <= 254 and CLK_PERI_HZ >= (prescale + 2) * 256 * baud:
        prescale += 2
    postdiv = 256
    while postdiv > 1 and CLK_PERI_HZ / (prescale * (postdiv - 1)) <= baud:
        postdiv -= 1
    return int(CLK_PERI_HZ / (prescale * postdiv))


def output_delay_ns(device_id: str, vdut: float) -> float:
    """Invented clock-to-output delay of the simulated chip, plus wiring."""
    t = TIMING.get(device_id, TIMING["w25q64"])
    return WIRE_NS + t["base"] + t["d_ref"] * ((t["v_ref"] - t["knee"]) / max(vdut - t["knee"], 0.05)) ** 1.5


class SimPicoPort:
    """Stands in for serial.Serial, runs the firmware's command set."""

    def __init__(self):
        self._out = []
        self._hz = 1_000_000
        self._mode = "HW"
        self._pads = {r: 0x056 for r in ("SCK", "MOSI", "MISO", "CS1")}
        self._pio = (16, 16, 0, 4)               # lo, hi, s, div
        self._mem = {}                       # per device: contents survive between runs
        self._wel = {}                       # write enable latch per chip select
        self._busy_until = 0.0
        self._temp = 24.5
        self._cal = None                     # what calib.json would hold

    def write(self, data: bytes) -> None:
        line = data.decode().strip()
        parts = line.split()
        name = parts[0].upper() if parts else ""
        if name == "IDN":
            reply = f"IDN shmoo-dut,SIM,0.8,f_sys={F_SYS_HZ},cs=4,cal={'yes' if self._cal else 'no'}"
        elif name == "SPIMODE":
            self._mode = parts[1].upper()
            reply = f"OK SPIMODE {self._mode}"
        elif name == "PCLK":
            if self._mode != "PIO":
                reply = "ERR MODE PCLK is for SPIMODE PIO"
            else:
                self._pio = tuple(int(p) for p in parts[1:5])
                reply = "OK PCLK " + " ".join(parts[1:5])
        elif name == "BYE":
            reply = "OK BYE"
        elif name == "CLK" and self._mode != "HW":
            reply = "ERR MODE CLK is for SPIMODE HW; use PCLK"
        elif name == "CLK":
            self._hz = spi_actual_hz(int(parts[1]))
            reply = f"OK CLK {self._hz}"
        elif name == "ADC":
            # Like a real board: reference 3.26 V instead of 3.3, divider 0.4 % off, 12 mV offset.
            n = int(parts[1]) if len(parts) > 1 else 16
            v_node = state["vdut"] / 1.992 + 0.006
            raw = min(65535, max(0, int(v_node / 3.26 * 65535 + random.gauss(0, 40 / n ** 0.5))))
            reply = f"OK ADC {raw}"
        elif name == "TEMP":                     # TMP275: 12 bit, warms slowly while connected
            self._temp = min(self._temp + 0.04, 30.0)
            reply = f"OK TEMP {round((self._temp + random.gauss(0, 0.03)) * 16) / 16:.4f}"
        elif name == "CAL":
            if len(parts) == 6 and parts[1].upper() == "SET":
                self._cal = parts[2:6]
            reply = "OK CAL " + (" ".join(self._cal) if self._cal else "none")
        elif name == "LED":
            reply = "OK LED " + " ".join(parts[1:4])
        elif name == "PAD":
            role = parts[1].upper()
            if len(parts) == 5:
                reg = self._pads[role]
                if parts[2] != "-":
                    reg = (reg & ~1) | int(parts[2])
                if parts[3] != "-":
                    reg = (reg & ~2) | (int(parts[3]) << 1)
                if parts[4] != "-":
                    reg = (reg & ~0x30) | ({2: 0, 4: 1, 8: 2, 12: 3}[int(parts[4])] << 4)
                self._pads[role] = reg
            reply = f"OK PAD {role} {self._pads[role]:03x}"
        elif name == "XFER":
            data = self._xfer(int(parts[1]), bytes.fromhex(parts[2]), int(parts[3]))
            reply = "OK XFER " + (data.hex() if data else "-")
        else:
            reply = f"ERR CMD unknown command: {name}"
        time.sleep(0.0015)                       # USB round trip
        self._out.append((reply + "\r\n").encode())

    def readline(self) -> bytes:
        return self._out.pop(0) if self._out else b""

    def close(self) -> None:
        pass

    # --- the simulated chip -----------------------------------------------------------

    def _xfer(self, cs: int, out: bytes, n: int) -> bytes:
        dev = state["device"] or DEFAULT_DEVICE
        timing = TIMING.get(dev["id"], TIMING["w25q64"])
        vdut = state["vdut"]
        if vdut < timing["v_dead"]:
            return b"\xff" * n                   # chip does not drive MISO; pull-up reads 1
        mem = self._mem.setdefault(dev["id"], bytearray(b"\xff" * 4096))
        page = dev["page_size"]
        cmd = out[0]
        busy = time.monotonic() < self._busy_until
        if cmd == 0x05:
            return bytes([(1 if busy else 0) | (2 if self._wel.get(cs) else 0)]) * n
        if cmd == 0x9F:                          # EEPROMs ignore it: MISO stays high
            return bytes.fromhex(dev["jedec"])[:n] if dev.get("jedec") else b"\xff" * n
        if busy:
            return b"\xff" * n
        addr_end = 1 + dev["addr_bytes"]
        addr = int.from_bytes(out[1:addr_end], "big") % len(mem)
        if cmd == 0x06:
            self._wel[cs] = True
        elif cmd == 0x04:
            self._wel[cs] = False
        elif cmd == 0x20 and self._wel.get(cs) and dev["needs_erase"]:
            mem[:] = b"\xff" * len(mem)
            self._wel[cs], self._busy_until = False, time.monotonic() + 0.045
        elif cmd == 0x02 and self._wel.get(cs):
            base = addr - addr % page
            for i, b in enumerate(out[addr_end:]):
                at = base + (addr + i) % page             # writes wrap inside the page
                mem[at] = mem[at] & b if dev["needs_erase"] else b
            write_time = 0.0007 if dev["needs_erase"] else 0.003
            self._wel[cs], self._busy_until = False, time.monotonic() + write_time
        elif cmd == 0x03:
            return self._late(bytes(mem[addr:addr + n]), output_delay_ns(dev["id"], vdut))
        return b"\x00" * n

    def _window_ns(self) -> tuple[float, float]:
        """SCK period, and the time from the falling edge to the moment MISO is read."""
        if self._mode == "PIO":
            lo, hi, s, div = self._pio
            tick = 1e9 / F_SYS_HZ
            return (lo + hi) * div * tick, (lo + s) * div * tick - SYNC_CYCLES * tick
        period = 1e9 / self._hz
        return period, period / 2

    def _late(self, data: bytes, delay_ns: float) -> bytes:
        """Shift the bit stream when the output delay misses the sampling edge."""
        period, window = self._window_ns()
        delay = delay_ns + random.gauss(0, max(0.6, 0.025 * delay_ns))
        if delay <= window:
            return data
        shift = 1 + math.floor((delay - window) / period)
        if self._mode == "PIO":
            # The PIO pauses with SCK low between bytes, so the first bit of each
            # byte always has time; the rest of the byte comes late (seen on hardware).
            out = bytearray()
            for b in data:
                bits = [(b >> (7 - i)) & 1 for i in range(8)]
                out.append(sum(bits[max(0, i - shift)] << (7 - i) for i in range(8)))
            return bytes(out)
        bits = len(data) * 8
        if shift >= bits:
            return b"\xff" * len(data)
        value = int.from_bytes(data, "big") >> shift
        value |= ((1 << shift) - 1) << (bits - shift)     # line still high before bit 0
        return value.to_bytes(len(data), "big")


class SimOwon:
    """Stands in for the pyvisa instrument psu.py talks to."""

    def __init__(self):
        self.timeout = 3000
        self._pending = []
        self._v = self._ovp = 5.0
        self._i = self._ocp = 0.5
        self._on = False

    def write(self, cmd: str) -> None:
        name, _, arg = cmd.partition(" ")
        name = name.upper()
        answers = {
            "*IDN?": "OWON,SPE3102,SIMULATED,FV:sim",
            "VOLTAGE?": f"{self._v:.3f}", "CURRENT?": f"{self._i:.3f}",
            "VOLTAGE:LIMIT?": f"{self._ovp:.3f}", "CURRENT:LIMIT?": f"{self._ocp:.3f}",
            "OUTPUT?": "ON" if self._on else "OFF",
            "MEASURE:VOLTAGE?": f"{(self._v + random.gauss(0, 0.002)) if self._on else 0:.3f}",
            "MEASURE:CURRENT?": f"{0.004 if self._on else 0:.3f}",
        }
        if name in answers:
            self._pending.append(answers[name])
            return
        if name == "VOLTAGE":
            self._v = float(arg)
        elif name == "CURRENT":
            self._i = float(arg)
        elif name == "VOLTAGE:LIMIT":
            self._ovp = float(arg)
        elif name == "CURRENT:LIMIT":
            self._ocp = float(arg)
        elif name == "OUTPUT":
            self._on = arg.upper() == "ON"
        else:
            self._pending.append("ERR")
        if self._on and self._v > self._ovp:
            self._on = False                       # OVP trips the output
        state["vdut"] = self._v if self._on else 0.0

    def read(self) -> str:
        if not self._pending:
            raise pyvisa.VisaIOError(constants.StatusCode.error_timeout)
        return self._pending.pop(0)

    def clear(self) -> None:
        self._pending.clear()

    def close(self) -> None:
        pass                                       # like the real one: output stays as it is
