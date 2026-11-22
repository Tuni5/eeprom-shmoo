"""HTTP API between the browser GUI and the bench.

All computation happens here; the GUI only draws what it receives.

    python host/server.py   ->   http://localhost:8000
"""

import json
import time
import logging
import threading
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from serial.tools import list_ports

import analysis
import boardcheck
import calib
import buslog
import sim
from bench.psu import PsuError
from pico import PicoError, PicoLink
from shmoo import Run, pio_max_hz, plan_columns
from bench import config as bench_config
from bench import psu

MAX_COLUMNS = 128
from supply import Supply

ROOT = Path(__file__).resolve().parent.parent
UI_DIR = ROOT / "ui"
RUNS_DIR = ROOT / "runs"
DEVICES_FILE = Path(__file__).resolve().parent / "devices.toml"

pico = PicoLink()
supply = Supply()
run: Run | None = None

psu_log = logging.getLogger("bench.psu")
psu_log.setLevel(logging.DEBUG)
psu_log.addHandler(buslog.LogHandler("psu"))


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    if run is not None:
        run.stop()
    pico.close()      # status LED off
    supply.close()    # output stays as it is


app = FastAPI(title="shmoo-dut", lifespan=lifespan)


def devices() -> dict:
    with open(DEVICES_FILE, "rb") as f:
        table = tomllib.load(f)
    return {key: dict(value, id=key) for key, value in table.items()}


def fail(status: int, error: Exception | str):
    raise HTTPException(status, {"message": str(error)})


def no_run_active():
    if (run is not None and run.active) or batch["active"]:
        fail(409, "a run is active; stop it first")


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class ConnectRequest(BaseModel):
    port: str | None = None          # None: supply auto-detect


class SupplySet(BaseModel):
    what: str = Field(pattern="^(volt|curr|ovp|ocp)$")
    value: float = Field(ge=0)


class OutputRequest(BaseModel):
    on: bool


def mhz_range(start: float, stop: float, step: float) -> list[float]:
    """Requested clocks in Hz from a MHz range; the Pico rounds each down."""
    low, high = sorted((start, stop))
    count = int(round((high - low) / step)) + 1
    if count > 2000:
        raise ValueError("more than 2000 requested clocks")
    return [round((low + i * step) * 1e6, 3) for i in range(count)]


class RunSettings(BaseModel):
    device: str
    cs: int = Field(1, ge=1, le=4)
    use_supply: bool = False
    v_start: float = 3.6
    v_stop: float = 2.4
    v_step: float = Field(0.1, gt=0)
    f_start_mhz: float = Field(1, ge=0.01, le=200)
    f_stop_mhz: float = Field(24, ge=0.01, le=200)
    f_step_mhz: float = Field(1, gt=0)
    engine: str = Field("hw", pattern="^(hw|pio)$")   # hardware SPI or the PIO path
    reps: int = Field(20, ge=1, le=1000)

    def freqs_hz(self) -> list[float]:
        """The requested clocks. The run measures the clocks the Pico makes for them
        (shmoo.plan_columns); several requests can land on the same clock."""
        return mhz_range(self.f_start_mhz, self.f_stop_mhz, self.f_step_mhz)

    def voltages(self) -> list[float]:
        sign = 1 if self.v_stop >= self.v_start else -1
        count = int(round(abs(self.v_stop - self.v_start) / self.v_step)) + 1
        if count > 200:
            raise ValueError("more than 200 voltage steps")
        return [round(self.v_start + sign * i * self.v_step, 3) for i in range(count)]


# ---------------------------------------------------------------------------
# Connections and status
# ---------------------------------------------------------------------------

@app.get("/api/ports")
def get_ports():
    ports = [{"port": p.device, "description": p.description} for p in list_ports.comports()]
    return ports + [{"port": sim.PORT, "description": "simulator (no hardware)"}]


@app.get("/api/devices")
def get_devices():
    return devices()


BOARD_POLL_S = 5.0    # board temperature and VDUT while no run reads them


def poll_board() -> None:
    """Read board temperature and VDUT now and then while idle; a run reads them itself."""
    if not pico.connected or (run is not None and run.active) or batch["active"]:
        return
    last = pico.temp_history[-1][0] if pico.temp_history else 0
    if time.time() - last >= BOARD_POLL_S:
        try:
            pico.temp(log=False)
            pico.vdut(log=False)
        except PicoError:
            pass                  # the Pico box shows what is wrong with the link


@app.get("/api/status")
def get_status():
    poll_board()
    current = None
    if run is not None:
        view = analysis.build(list(run.records))
        current = {"state": run.state, "message": run.message, "file": run.path.name,
                   "cells_done": view["cells_done"] if view else 0,
                   "cells_total": view["cells_total"] if view else 0,
                   "records": len(run.records)}
        temps = [r["temp_c"] for r in run.records if r.get("temp_c") is not None]
        if temps:
            current.update(temp_start=temps[0], temp_min=min(temps), temp_max=max(temps))
        if view and view["current"] and view["current"]["row"] < len(view["rows"]):
            row = view["rows"][view["current"]["row"]]
            current["row_label"] = row["label"]
            current["vdut_v"] = row["vdut_v"]
            current["v_psu"] = row["v_psu"]
    return {"pico": {"connected": pico.connected, "port": pico.port_name,
                     "identity": pico.identity.__dict__ if pico.identity else None,
                     "temp_c": pico.last_temp_c,
                     "cal": pico.cal,
                     "temp_history": [[round(t), c] for t, c in list(pico.temp_history)],
                     "vdut_v": pico.last_vdut_v,
                     "vdut_history": [[round(t), round(v, 4)] for t, v in list(pico.vdut_history)]},
            "supply": {"connected": supply.connected, "port": supply.port_name,
                       "identity": supply.identity, "last": supply.last},
            "run": current,
            "complete_run": {"active": batch["active"], "index": batch["index"], "count": batch["count"],
                             "stamp": batch["stamp"]}}


@app.post("/api/pico/connect")
def pico_connect(request: ConnectRequest):
    no_run_active()
    if not request.port:
        fail(422, "choose a port for the Pico")
    try:
        identity = pico.open(request.port)
    except PicoError as error:
        fail(502, error)
    return identity.__dict__


@app.post("/api/pico/disconnect")
def pico_disconnect():
    no_run_active()
    pico.close()
    return {"connected": False}


@app.post("/api/board/check")
def board_check():
    """The bring-up script as a button: is this board alive? Not stored in runs/."""
    no_run_active()
    if not pico.connected:
        fail(409, "Pico is not connected")
    try:
        return boardcheck.run(pico, supply, list(devices().values()))
    except PicoError as error:
        fail(502, error)


# ---------------------------------------------------------------------------
# VDUT sense calibration (calib.py): three points, reference typed in
# ---------------------------------------------------------------------------

class CalPointRequest(BaseModel):
    v_set: float


class CalFitRequest(BaseModel):
    points: list[dict]             # {"raw": ADC mean, "v_ref": reference in V}


class CalSaveRequest(BaseModel):
    gain: float
    offset: float
    ref: str = Field(pattern="^[A-Za-z0-9_.+-]{1,20}$")


@app.get("/api/cal")
def cal_info():
    """The stored calibration and, if possible, a check now: ADC against the supply."""
    now = None
    if pico.connected and not (run is not None and run.active) and not batch["active"]:
        try:
            now = {"v_adc": round(pico.vdut(calib.ADC_SAMPLES), 4)}
            if supply.connected and supply.call(psu.output_is_on):
                now["v_psu"] = round(supply.call(psu.measure)[0], 4)
        except (PicoError, PsuError):
            now = None
    return {"points_v": calib.POINTS_V, "cal": pico.cal, "limit_v": calib.LINEAR_LIMIT_V, "now": now}


@app.post("/api/cal/point")
def cal_point(request: CalPointRequest):
    no_run_active()
    if not pico.connected or not supply.connected:
        fail(409, "the calibration needs the Pico and the supply")
    try:
        return calib.set_point(pico, supply, request.v_set)
    except ValueError as error:
        fail(422, error)
    except (PicoError, PsuError) as error:
        fail(502, error)


@app.post("/api/cal/fit")
def cal_fit(request: CalFitRequest):
    try:
        return calib.fit(request.points)
    except (ValueError, KeyError) as error:
        fail(422, error)


@app.post("/api/cal/save")
def cal_save(request: CalSaveRequest):
    no_run_active()
    try:
        return pico.write_cal(request.gain, request.offset, request.ref, time.strftime("%Y-%m-%dT%H:%M"))
    except PicoError as error:
        fail(502, error)


@app.post("/api/cal/end")
def cal_end():
    """Back to the nominal 3.3 V, output stays on (as after a run)."""
    no_run_active()
    try:
        if supply.connected:
            supply.set_voltage(3.3)
    except PsuError as error:
        fail(502, error)
    return {"v_set": 3.3}


@app.post("/api/pico/jedec")
def pico_jedec(cs: int = 1):
    no_run_active()
    try:
        pico.clock(1_000_000)
        return {"cs": cs, "jedec": pico.xfer(cs, b"\x9f", 3).hex().upper()}
    except PicoError as error:
        fail(502, error)


@app.post("/api/supply/connect")
def supply_connect(request: ConnectRequest):
    no_run_active()
    try:
        identity = supply.open(request.port)
        return {"identity": identity, "state": supply.read_state()}
    except (PsuError, LookupError) as error:
        fail(502, error)


@app.post("/api/supply/disconnect")
def supply_disconnect():
    no_run_active()
    supply.close()
    return {"connected": False}


@app.get("/api/supply/read")
def supply_read():
    try:
        return supply.read_state()
    except PsuError as error:
        fail(502, error)


@app.post("/api/supply/set")
def supply_set(request: SupplySet):
    no_run_active()
    setter = {"volt": supply.set_voltage, "curr": supply.set_current,
              "ovp": supply.set_ovp, "ocp": supply.set_ocp}[request.what]
    try:
        setter(request.value)
        return supply.read_state()
    except PsuError as error:
        fail(502, error)


@app.post("/api/supply/output")
def supply_output(request: OutputRequest):
    no_run_active()
    try:
        supply.output(request.on)
        return supply.read_state()
    except PsuError as error:
        fail(502, error)


@app.get("/api/log")
def get_log(since: int = 0):
    return buslog.since(since)


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

@app.post("/api/run/plan")
def run_plan(settings: RunSettings):
    """Which clocks a run with these settings would measure."""
    try:
        requested = settings.freqs_hz()
    except ValueError as error:
        fail(422, error)
    if not pico.connected:
        return {"columns": None, "requested": len(requested), "has_pio": False}
    if settings.engine == "pio" and not pico.has_pio:
        return {"columns": None, "requested": len(requested), "has_pio": False,
                "message": "this firmware has no PIO path; upload firmware 0.2 or later"}
    columns = plan_columns(settings.engine, pico, requested)
    return {"columns": columns, "requested": len(requested), "has_pio": pico.has_pio,
            "max_hz": columns[0]["actual_hz"] if columns else None,
            "bench_max_hz": (pio_max_hz(pico.identity.f_sys_hz, bench_config.PIO_MIN_LOW_CYCLES)
                             if settings.engine == "pio" else pico.spi_max_hz)}


ALL_DEVICES = "all"     # "Complete run": every board device (with a cs), in CS order
batch = {"active": False, "index": 0, "count": 0, "stamp": None, "stop": threading.Event()}


def run_batch(jobs: list[tuple[dict, dict]]) -> None:
    """Complete run: one Run per device, one after another. Stops at the first
    run that does not end as done (error or Stop), so a supply or wiring problem
    does not repeat itself four times."""
    global run
    try:
        for i, (s, dev) in enumerate(jobs):
            if batch["stop"].is_set():
                break
            batch["index"] = i + 1
            sim.state["device"] = dev
            run = Run(s, dev, pico, supply, RUNS_DIR)
            run.start()
            run.wait()
            if run.state != "done":
                break
    finally:
        batch["active"] = False


@app.post("/api/run/start")
def run_start(settings: RunSettings):
    global run
    no_run_active()
    if not pico.connected:
        fail(409, "Pico is not connected")
    if settings.use_supply and not supply.connected:
        fail(409, "supply is not connected")
    table = devices()
    if settings.device == ALL_DEVICES:
        targets = sorted((d for d in table.values() if d.get("cs")), key=lambda d: d["cs"])
        if not targets:
            fail(422, "no device in devices.toml has a cs")
    elif settings.device in table:
        targets = [table[settings.device]]
        fixed_cs = targets[0].get("cs")
        if fixed_cs and settings.cs != fixed_cs:
            fail(422, f"{targets[0]['name']} sits on CS{fixed_cs} (U{fixed_cs}), not CS{settings.cs}")
    else:
        fail(422, f"unknown device {settings.device!r}")
    for dev in targets:
        cs = dev.get("cs") or settings.cs
        if pico.identity and cs > pico.identity.cs_count:
            fail(422, f"{dev['name']} needs CS{cs}; the firmware has {pico.identity.cs_count} chip select(s)")
    try:
        voltages = settings.voltages() if settings.use_supply else []
        freqs = settings.freqs_hz()
    except ValueError as error:
        fail(422, error)
    if settings.engine == "pio" and not pico.has_pio:
        fail(422, "this firmware has no PIO path; upload firmware 0.2 or later")
    if len(plan_columns(settings.engine, pico, freqs)) > MAX_COLUMNS:
        fail(422, f"more than {MAX_COLUMNS} different clocks; narrow the range or widen the step")
    RUNS_DIR.mkdir(exist_ok=True)
    jobs = []
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for dev in targets:
        s = settings.model_dump()
        s.update(device=dev["id"], cs=dev.get("cs") or settings.cs, voltages_v=voltages, freqs_hz=freqs)
        if len(targets) > 1:
            s["complete_run"] = stamp                    # the runs of one complete run belong together
        jobs.append((s, dev))
    if len(jobs) == 1:
        sim.state["device"] = jobs[0][1]                 # only the simulated chip reads this
        run = Run(*jobs[0], pico, supply, RUNS_DIR)
        run.start()
        return {"file": run.path.name}
    batch.update(active=True, index=0, count=len(jobs), stamp=stamp)
    batch["stop"].clear()
    threading.Thread(target=run_batch, args=(jobs,), daemon=True).start()
    return {"complete_run": stamp, "devices": [d["id"] for d in targets]}


@app.post("/api/run/stop")
def run_stop():
    batch["stop"].set()
    if run is not None:
        run.stop()
    return {"stopping": True}


@app.get("/api/run")
def get_run():
    if run is None:
        return None
    view = analysis.build(list(run.records))
    return {"state": run.state, "message": run.message, "file": run.path.name, "view": view}


def run_head(path: Path) -> dict:
    """First record of a run file (settings, device), or {} if unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.loads(f.readline() or "{}")
    except (OSError, ValueError):
        return {}


def run_end_state(path: Path) -> str:
    """done, error or aborted from the last record; incomplete if the file has no end."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 4096))
            last = f.read().decode("utf-8", errors="replace").strip().splitlines()[-1]
        rec = json.loads(last)
    except (OSError, ValueError, IndexError):
        return "incomplete"
    return rec["state"] if rec.get("type") == "end" else "incomplete"


@app.get("/api/runs")
def list_runs():
    """Runs newest first. The files of one complete run are one entry."""
    entries, groups = [], {}
    for f in sorted(RUNS_DIR.glob("*.jsonl"), reverse=True):
        stamp = run_head(f).get("settings", {}).get("complete_run")
        if not stamp:
            entries.append({"id": f.name, "label": f.name})
        elif stamp not in groups:
            when = f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]} {stamp[9:11]}:{stamp[11:13]}"
            groups[stamp] = {"id": f"complete:{stamp}", "label": f"Complete run {when} (U1–U4)"}
            entries.append(groups[stamp])
    return entries


@app.get("/api/complete/{stamp}")
def complete_run(stamp: str):
    """The devices of one complete run, their files and states, in CS order."""
    files = {}
    for f in RUNS_DIR.glob("*.jsonl"):
        head = run_head(f)
        if head.get("settings", {}).get("complete_run") == stamp:
            files[head["device"]["id"]] = f.name
    live = batch["stamp"] == stamp and batch["active"]
    out = []
    for dev in sorted((d for d in devices().values() if d.get("cs")), key=lambda d: d["cs"]):
        name = files.get(dev["id"])
        state = "waiting" if name is None else "done"
        if name and run is not None and run.path.name == name:
            state = run.state
        elif name:
            state = run_end_state(RUNS_DIR / name)
        if name is None and not live:
            state = "not run"
        out.append({"id": dev["id"], "name": dev["name"], "cs": dev["cs"], "file": name, "state": state})
    if not files and not live:
        fail(404, f"no complete run {stamp}")
    return {"stamp": stamp, "active": live, "devices": out}


@app.get("/api/runs/{name}")
def load_run(name: str):
    path = RUNS_DIR / name
    if path.parent != RUNS_DIR or path.suffix != ".jsonl" or not path.exists():
        fail(404, f"no run {name}")
    with open(path, encoding="utf-8") as f:
        records = [json.loads(line) for line in f if line.strip()]
    end = next((r for r in records if r["type"] == "end"), None)
    return {"state": end["state"] if end else "incomplete",
            "message": end.get("message", "") if end else "file ends without an end record",
            "file": name, "view": analysis.build(records)}


@app.get("/api/runs/{name}/stdf")
def download_stdf(name: str):
    path = (RUNS_DIR / name).with_suffix(".stdf")
    if path.parent != RUNS_DIR or not path.exists():
        fail(404, f"no STDF file for {name}")
    return FileResponse(path, media_type="application/octet-stream", filename=path.name)


app.mount("/", StaticFiles(directory=UI_DIR, html=True), name="ui")

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
