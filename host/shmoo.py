"""The shmoo sweep: VDUT rows, SPI clock columns, N reads per cell.

The pattern is written once at safe conditions (nominal VDUT, 1 MHz) and
checked there. After that every cell only reads, so a sweep costs one write
cycle however many cells it has. Every step is a record in a JSONL file in
runs/; the GUI and the report are drawn from those records only. The same
records go into an STDF file next to it (see stdf.py). The board temperature
(TMP275) is read at the start, on every VDUT row and at the end.

With the supply in use, the run sets OVP, OCP and the current limit, reads them
back, sets the nominal voltage and switches the output on. It never switches
the output off: when it ends, the output stays on at the nominal voltage, and
off is a click in the supply panel.
"""

import json
import math
import random
import threading
import time
from pathlib import Path

import stdf
from bench import config, psu
from bench.psu import PsuError
from pico import PicoError

SAFE_HZ = 1_000_000
BUSY_TIMEOUT_S = 2.0             # sector erase of a W25Q64 is 400 ms max
VSTEP_SETTLE_S = 1.5             # after a voltage step, before psu.wait_for_voltage
TEST_ADDR = 0
PATTERN_SEED = 0x5EED

CMD_WREN, CMD_RDSR, CMD_READ, CMD_WRITE, CMD_ERASE_4K, CMD_JEDEC = 0x06, 0x05, 0x03, 0x02, 0x20, 0x9F


def clock_plan(spi_max_hz: int, requested_hz: list[float]) -> list[int]:
    """Clocks the Pico makes for the requested ones, fastest first, each once.

    Hardware SPI divides its source clock by an even number, so it makes
    spi_max_hz / k for k = 1, 2, 3 ... (MicroPython: 24, 12, 8, 6, 4.8 MHz ...).
    A request rounds down to the next of these at or below it.
    """
    divisors = {max(1, math.ceil(spi_max_hz / hz - 1e-9)) for hz in requested_hz if hz > 0}
    return [round(spi_max_hz / k) for k in sorted(divisors)]


PIO_MAX_PHASE = 16      # cycles per SCK phase the firmware's PIO program takes


def pio_plan(f_sys: int, requested_hz: list[float], min_low: int = 1) -> list[dict]:
    """PIO clocks for the requested ones, fastest first, each once.

    The PIO makes any period of whole system clocks: low lo, high hi cycles
    (1..16 each), at f_sys / div with div dividing f_sys so the clock does not
    jitter. A request rounds down to the next period at or above it. An odd
    number of cycles leaves the low phase one cycle longer than the high phase.
    min_low: shortest low phase in system clocks; faster requests are clamped to it.
    """
    plans = {}
    for hz in requested_hz:
        if hz <= 0:
            continue
        cycles = max(2, 2 * min_low - 1, math.ceil(f_sys / hz - 1e-9))
        div = next(d for d in range(1, f_sys + 1)
                   if f_sys % d == 0 and math.ceil(cycles / d) <= 2 * PIO_MAX_PHASE)
        n = max(2, math.ceil(cycles / div))
        lo, hi = n - n // 2, n // 2
        plans.setdefault(n * div, {"lo": lo, "hi": hi, "s": hi - 1, "div": div,
                                   "actual_hz": f_sys / (n * div)})
    return [plans[total] for total in sorted(plans)]


def pio_max_hz(f_sys: int, min_low: int) -> float:
    """Fastest PIO clock with at least min_low system clocks of SCK low."""
    return f_sys / max(2, 2 * min_low - 1)


def plan_columns(engine: str, pico, requested_hz: list[float],
                 min_low: int = config.PIO_MIN_LOW_CYCLES) -> list[dict]:
    """The clocks a run will measure, fastest first, as column records."""
    if engine == "pio":
        f_sys = pico.identity.f_sys_hz
        return [dict(p, engine="pio", period_ns=round(1e9 / p["actual_hz"], 3),
                     actual_hz=round(p["actual_hz"], 3))
                for p in pio_plan(f_sys, requested_hz, min_low)]
    return [{"engine": "hw", "req_hz": hz + 1, "actual_hz": hz, "period_ns": round(1e9 / hz, 3)}
            for hz in clock_plan(pico.spi_max_hz, requested_hz)]


class RunError(Exception):
    """The sweep cannot go on. The message says why."""


class Memory:
    """SPI memory commands on top of the Pico's plain transfers."""

    def __init__(self, pico, cs: int, device: dict):
        self.pico, self.cs, self.device = pico, cs, device

    def _addr(self, cmd: int, addr: int) -> bytes:
        return bytes([cmd]) + addr.to_bytes(self.device["addr_bytes"], "big")

    def jedec(self) -> str:
        return self.pico.xfer(self.cs, bytes([CMD_JEDEC]), 3).hex().upper()

    def wait_ready(self) -> None:
        deadline = time.monotonic() + BUSY_TIMEOUT_S
        while self.pico.xfer(self.cs, bytes([CMD_RDSR]), 1)[0] & 0x01:
            if time.monotonic() > deadline:
                raise RunError(f"chip still busy after {BUSY_TIMEOUT_S} s")

    def write_page(self, data: bytes) -> None:
        if self.device["needs_erase"]:
            self.pico.xfer(self.cs, bytes([CMD_WREN]), 0)
            self.pico.xfer(self.cs, self._addr(CMD_ERASE_4K, TEST_ADDR), 0)
            self.wait_ready()
        self.pico.xfer(self.cs, bytes([CMD_WREN]), 0)
        self.pico.xfer(self.cs, self._addr(CMD_WRITE, TEST_ADDR) + data, 0)
        self.wait_ready()

    def read_page(self) -> bytes:
        return self.pico.xfer(self.cs, self._addr(CMD_READ, TEST_ADDR), self.device["page_size"])


def classify(expected: bytes, got: bytes) -> str | None:
    """None if the read is right, else what kind of wrong.

    late   every bit is the one before it: the chip's output came after the
           sampling edge (MISO sampled one bit late). With the PIO the first
           bit of each byte is still right, because SCK pauses low between bytes.
    stuck  all ones or all zeros: the chip did not drive MISO at all
    bits   anything else
    """
    if got == expected:
        return None
    if got in (b"\xff" * len(got), b"\x00" * len(got)):
        return "stuck"
    n = len(expected) * 8
    if int.from_bytes(got, "big") & ((1 << (n - 1)) - 1) == int.from_bytes(expected, "big") >> 1:
        return "late"
    if all(g == (e & 0x80) | (e >> 1) for e, g in zip(expected, got)):
        return "late"
    return "bits"


class Run:
    def __init__(self, settings: dict, device: dict, pico, supply, runs_dir: Path):
        self.settings, self.device = settings, device
        self.pico, self.supply = pico, supply
        self.records: list[dict] = []
        self.state = "running"
        self.message = ""
        self._stop = threading.Event()
        self._t0 = time.monotonic()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.path = runs_dir / f"{stamp}_{settings['device']}_cs{settings['cs']}.jsonl"
        self._file = None
        self._stdf = None
        self._thread = threading.Thread(target=self._main, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def wait(self) -> None:
        self._thread.join()

    @property
    def active(self) -> bool:
        return self.state == "running"

    def _emit(self, record: dict) -> None:
        record["t"] = round(time.monotonic() - self._t0, 3)
        self.records.append(record)
        if self._file is None and record["type"] == "end":
            return                      # stopped before the first record: no file
        if self._file is None:
            self._file = open(self.path, "w", encoding="utf-8")
        self._file.write(json.dumps(record) + "\n")
        self._file.flush()
        if record["type"] == "run":
            self._stdf = stdf.ShmooStdf(self.path.with_suffix(".stdf"))
        if self._stdf is not None:
            self._stdf.add(record, self.records)

    def _led(self, state: str) -> None:
        if self.pico.has_led:
            try:
                self.pico.led(state)
            except PicoError:
                pass                                     # the LED is not worth a failed run

    def _main(self) -> None:
        try:
            self._led("run")
            self._sequence()
            self.state = "aborted" if self._stop.is_set() else "done"
        except (RunError, PicoError, PsuError) as error:
            self.state, self.message = "error", str(error)
        except Exception as error:                       # keep the server alive, say what broke
            self.state, self.message = "error", f"{type(error).__name__}: {error}"
        finally:
            try:
                if self.settings.get("engine") == "pio":
                    self.pico.spi_mode("HW")         # give the pins back to the SPI block
                self.pico.clock(SAFE_HZ)
            except PicoError:
                pass
            self._led("error" if self.state == "error" else "idle")
            self._emit({"type": "end", "state": self.state, "message": self.message})
            if self._file is not None:
                self._file.close()

    # --- the sequence ------------------------------------------------------------------

    def _sequence(self) -> None:
        s, dev = self.settings, self.device
        memory = Memory(self.pico, s["cs"], dev)
        voltages = s["voltages_v"] if s["use_supply"] else [None]
        supply_state = self._prepare_supply(voltages) if s["use_supply"] else None

        # Columns: the clocks the Pico makes for the requested range, slowest first,
        # so a run starts where the part should pass and works towards the edge.
        # Each is set once now and must come back as planned.
        engine = s.get("engine", "hw")
        if engine == "pio":
            if not self.pico.has_pio:
                raise RunError("the Pico firmware has no PIO path; upload firmware 0.2 or later")
            self.pico.spi_mode("PIO")
            bench_min_ns = round(1e9 / pio_max_hz(self.pico.identity.f_sys_hz,
                                                  config.PIO_MIN_LOW_CYCLES), 3)
            self._safe = pio_plan(self.pico.identity.f_sys_hz, [SAFE_HZ])[0]
        else:
            bench_min_ns = round(1e9 / self.pico.spi_max_hz, 3)
            self._safe = None
        columns = list(reversed(plan_columns(engine, self.pico, s["freqs_hz"])))
        for col in columns:
            self._set_clock(col)
        self._set_clock(None)

        pattern = random.Random(PATTERN_SEED).randbytes(dev["page_size"])
        self._emit({"type": "run", "file": self.path.name, "settings": s, "device": dev,
                    "voltages_v": voltages, "columns": columns,
                    "bench_min_period_ns": bench_min_ns, "pattern_hex": pattern.hex(),
                    "pico": self.pico.identity.__dict__, "psu": self.supply.identity,
                    "psu_setup": supply_state, "pads": self.pico.pads(),
                    "temp_c": self.pico.temp(),
                    "adc_cal": self.pico.cal,          # None: nominal 3.3 V reference, divider 2
                    "started": time.strftime("%Y-%m-%d %H:%M:%S")})

        # Write once at safe conditions, and prove it reads back there.
        jedec = memory.jedec()
        if dev.get("jedec") and jedec != dev["jedec"]:
            raise RunError(f"JEDEC ID {jedec}, expected {dev['jedec']}: wiring, CS, WP or HOLD")
        memory.write_page(pattern)
        ok = memory.read_page() == pattern
        self._emit({"type": "check", "what": "pattern written and read back at safe conditions",
                    "jedec": jedec, "ok": ok})
        if not ok:
            raise RunError("pattern does not read back at 1 MHz and nominal VDUT")

        for r, v_set in enumerate(voltages):
            if self._stop.is_set():
                return
            row = {"type": "row", "row": r, "v_set": v_set}
            if v_set is not None:
                row["v_psu"] = self._set_vdut(v_set)
            row["temp_c"] = self.pico.temp()
            row["vdut_v"] = round(self.pico.vdut(), 4)
            self._emit(row)
            for c, col in enumerate(columns):
                if self._stop.is_set():
                    return
                self._emit(self._cell(memory, pattern, r, c, col))
            self._set_clock(None)

        # Same check at the end: a cell that failed must not hide a damaged pattern.
        if s["use_supply"]:
            self._set_vdut(dev["nominal_v"])
        ok = memory.read_page() == pattern
        self._emit({"type": "check", "what": "pattern still reads back at safe conditions", "ok": ok,
                    "temp_c": self.pico.temp()})

    def _set_clock(self, col: dict | None) -> None:
        """Set the column's clock, or the safe 1 MHz for None."""
        if self.settings.get("engine") == "pio":
            p = col or self._safe
            self.pico.pio_clock(p["lo"], p["hi"], p["s"], p["div"])
        elif col is None:
            self.pico.clock(SAFE_HZ)
        else:
            actual = self.pico.clock(col["req_hz"])
            if abs(actual - col["actual_hz"]) > 2:
                raise RunError(f"asked for {col['actual_hz']} Hz, the Pico made {actual} Hz")

    def _cell(self, memory: Memory, pattern: bytes, r: int, c: int, col: dict) -> dict:
        self._set_clock(col)
        passed, bit_errors, signatures, example = 0, 0, {}, None
        for _ in range(self.settings["reps"]):
            got = memory.read_page()
            kind = classify(pattern, got)
            if kind is None:
                passed += 1
                continue
            signatures[kind] = signatures.get(kind, 0) + 1
            bit_errors += bin(int.from_bytes(pattern, "big") ^ int.from_bytes(got, "big")).count("1")
            if example is None:
                example = got.hex()
        return {"type": "cell", "row": r, "col": c, "period_ns": col["period_ns"],
                "actual_hz": col["actual_hz"], "passed": passed, "total": self.settings["reps"],
                "bit_errors": bit_errors, "signatures": signatures, "first_fail_hex": example}

    def _prepare_supply(self, voltages: list[float]) -> dict:
        """Limits first, then the nominal voltage, then the output on.

        Every setter reads its value back (psu.py). Returns the supply's state
        as read afterwards, for the run record.
        """
        dev = self.device
        top = max(voltages)
        if top > dev["vcc_max_v"]:
            raise RunError(f"{top} V is above the {dev['name']} maximum of {dev['vcc_max_v']} V")
        if min(voltages) < config.BENCH_MIN_VDUT_V:
            raise RunError(f"{min(voltages)} V is below the board minimum {config.BENCH_MIN_VDUT_V} V")
        if max(top, dev["nominal_v"]) >= config.RUN_OVP_V:
            raise RunError(f"{max(top, dev['nominal_v'])} V is not below the OVP of {config.RUN_OVP_V} V")
        self.supply.set_ovp(config.RUN_OVP_V)
        self.supply.set_ocp(config.RUN_OCP_A)
        self.supply.set_current(config.RUN_CURRENT_LIMIT_A)
        self.supply.set_voltage(dev["nominal_v"])
        self.supply.output(True)                   # psu.output waits until the voltage is there
        time.sleep(VSTEP_SETTLE_S)
        self.supply.call(psu.wait_for_voltage, dev["nominal_v"])
        return self.supply.read_state()

    def _set_vdut(self, volts: float) -> float:
        """Set, let it settle, confirm. Returns the supply's measured voltage."""
        self.supply.set_voltage(volts)
        time.sleep(VSTEP_SETTLE_S)
        self.supply.call(psu.wait_for_voltage, volts)
        return self.supply.call(psu.measure)[0]
