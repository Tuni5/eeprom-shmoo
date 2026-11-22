"""The OWON supply for the server: one open connection, one lock.

All instrument work is done by bench/psu.py from power-rail-bench, unchanged.
This module adds only what the GUI needs on top:
  - the connection stays open between requests
  - a lock, so the debug panel and a running sweep never talk at once
  - the board limits from bench/config.py, checked before psu.py is called

Closing never touches the output. Switching off is a deliberate action.
"""

import contextlib
import threading

import sim
from bench import config, psu
from bench.psu import PsuError


class Supply:
    def __init__(self):
        self._lock = threading.Lock()
        self._stack: contextlib.ExitStack | None = None
        self._inst = None
        self.identity: str | None = None
        self.port_name: str | None = None
        self.last: dict | None = None       # last read_state(), for the status boxes

    @property
    def connected(self) -> bool:
        return self._inst is not None

    def open(self, port: str | None) -> str:
        """Port name, "SIM", or None for psu.py's auto-detect."""
        self.close()
        with self._lock:
            stack = contextlib.ExitStack()
            try:
                if port == sim.PORT:
                    inst = sim.SimOwon()
                    name = sim.PORT
                else:
                    name = psu.resolve_port(port)
                    inst = stack.enter_context(psu.open_psu(name))
                identity = psu.idn(inst)
                if not identity.startswith(config.PSU_IDN_PREFIX):
                    raise PsuError(f"{name} answered {identity!r}, not {config.PSU_IDN_PREFIX}")
            except Exception:
                stack.close()
                raise
            self._stack, self._inst = stack, inst
            self.identity, self.port_name = identity, name
        return identity

    def close(self) -> None:
        with self._lock:
            if self._stack is not None:
                self._stack.close()
            self._stack = self._inst = None
            self.identity = self.port_name = self.last = None

    def call(self, function, *args):
        """Run one psu.py function on the open instrument, under the lock."""
        with self._lock:
            if self._inst is None:
                raise PsuError("supply is not connected")
            return function(self._inst, *args)

    # --- setters with the board limits -----------------------------------------

    def set_voltage(self, volts: float) -> float:
        if not config.BENCH_MIN_VDUT_V <= volts <= config.BENCH_MAX_VDUT_V and volts != 0:
            raise PsuError(f"VDUT {volts} V outside the board range "
                           f"{config.BENCH_MIN_VDUT_V}..{config.BENCH_MAX_VDUT_V} V")
        return self.call(psu.set_voltage, volts)

    def set_current(self, amps: float) -> float:
        return self.call(psu.set_current, amps)

    def set_ovp(self, volts: float) -> float:
        if volts > config.BENCH_MAX_OVP_V:
            raise PsuError(f"OVP {volts} V above the board limit {config.BENCH_MAX_OVP_V} V")
        return self.call(psu.set_ovp, volts)

    def set_ocp(self, amps: float) -> float:
        return self.call(psu.set_ocp, amps)

    def output(self, on: bool) -> None:
        self.call(psu.output, on)

    # --- readback -----------------------------------------------------------------

    def read_state(self) -> dict:
        """Setpoints, limits, output state and the supply's own measurement."""
        def read(inst):
            q = lambda cmd: float(psu.query(inst, cmd))
            volts, amps = psu.measure(inst)
            return {"volt_set": q(psu.CMD_GET_VOLT), "curr_set": q(psu.CMD_GET_CURR),
                    "ovp": q(psu.CMD_GET_OVP), "ocp": q(psu.CMD_GET_OCP),
                    "output": psu.output_is_on(inst), "volt_meas": volts, "curr_meas": amps}
        self.last = self.call(read)
        return self.last
