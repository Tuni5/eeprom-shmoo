"""Board check: the bring-up script from the board's first power-up, run by the host.

For new or repaired hardware, not for measurements: nothing goes into runs/.
Uses only the Pico's normal commands (XFER, ADC, TEMP, LED); the firmware
needs nothing extra. The TMP275's TLOW/THIGH identification of the script is
left out, since it would need an I2C register command; the sensor must answer
and read a plausible temperature instead.

    VDUT      the sense divider reads a voltage in the board range; with the
              supply on, it must agree with what the supply measures (1 % with
              the calibration on the Pico, 5 % without)
    U1..U4    status register answers, WREN sets WEL, no other chip sets WEL
              with it (CS crosstalk), WRDI clears it; 4 bytes at address 0 shown
    TMP275    answers, 0..60 C
    LED       red, green, blue in turn, then green (all pass) or red; for the eye
"""

import time

from bench import config, psu
from pico import PicoError

CMD_WREN, CMD_WRDI, CMD_RDSR, CMD_READ = 0x06, 0x04, 0x05, 0x03
VDUT_TOLERANCE_CAL = 0.01       # 1 % against the supply with a calibrated sense input
VDUT_TOLERANCE = 0.05           # 5 % without (reference and divider as nominal)
TEMP_RANGE_C = (0.0, 60.0)
LED_STEP_S = 0.4


def run(pico, supply, devices: list[dict]) -> dict:
    items = [_vdut(pico, supply)]
    if pico.has_pio:
        pico.spi_mode("HW")
    pico.clock(1_000_000)
    chips = sorted((d for d in devices if d.get("cs")), key=lambda d: d["cs"])
    for dev in chips:
        others = [d["cs"] for d in chips if d is not dev]
        items.append(_eeprom(pico, dev, others))
    items.append(_temp(pico))
    scored = [i for i in items if i["ok"] is not None]
    passed = sum(1 for i in scored if i["ok"])
    ok = passed == len(scored)
    items.append(_led(pico, ok))
    return {"ok": ok, "passed": passed, "total": len(scored), "items": items,
            "time": time.strftime("%H:%M:%S")}


def _item(name: str, ok: bool | None, detail: str, label: str = "") -> dict:
    return {"name": name, "label": label, "ok": ok, "detail": detail}


def _vdut(pico, supply) -> dict:
    v_adc = pico.vdut()
    detail = f"ADC {v_adc:.3f} V" + ("" if pico.cal else " (uncalibrated)")
    ok = config.BENCH_MIN_VDUT_V <= v_adc <= config.BENCH_MAX_VDUT_V + 0.2
    if supply.connected:
        try:
            on = supply.call(psu.output_is_on)
            v_psu = supply.call(psu.measure)[0] if on else None
        except psu.PsuError:
            v_psu = None
        if v_psu:
            detail += f", supply {v_psu:.3f} V, Δ {1000 * (v_adc - v_psu):+.0f} mV"
            tol = VDUT_TOLERANCE_CAL if pico.cal else VDUT_TOLERANCE
            ok = ok and abs(v_adc - v_psu) <= tol * v_psu
        elif not on:
            detail += ", supply output off"
    if not ok and v_adc < config.BENCH_MIN_VDUT_V:
        detail += ": no VDUT at the chips"
    return _item("VDUT", ok, detail, f"{v_adc:.2f} V")


def _eeprom(pico, dev: dict, others: list[int]) -> dict:
    cs = dev["cs"]
    rdsr = lambda c: pico.xfer(c, bytes([CMD_RDSR]), 1)[0]
    sr0 = rdsr(cs)
    pico.xfer(cs, bytes([CMD_WREN]), 0)
    sr1 = rdsr(cs)
    crosstalk = [c for c in others if rdsr(c) & 0x02]
    pico.xfer(cs, bytes([CMD_WRDI]), 0)
    sr2 = rdsr(cs)
    data = pico.xfer(cs, bytes([CMD_READ]) + bytes(dev["addr_bytes"]), 4)
    ok = sr0 != 0xFF and bool(sr1 & 0x02) and not sr2 & 0x02 and not crosstalk
    detail = (f"SR {sr0:02X}, WREN {sr1:02X}, WRDI {sr2:02X}, other WEL "
              f"{'CS' + ','.join(map(str, crosstalk)) if crosstalk else 'no'}, @0 {data.hex(' ').upper()}")
    if sr0 == 0xFF and sr1 == 0xFF:
        detail = f"SR FF: no answer (socket, CS{cs})"
    elif sr0 == 0x00 and sr1 == 0x00:
        detail = f"SR 00 and WREN has no effect: no answer or MISO stuck low (CS{cs})"
    return _item(f"U{cs}", ok, detail, dev["name"].split(" (")[0])


def _temp(pico) -> dict:
    t = pico.temp()
    if t is None:
        return _item("TMP275", False, "no answer at 0x48")
    lo, hi = TEMP_RANGE_C
    return _item("TMP275", lo < t < hi, f"{t:.2f} °C")


def _led(pico, all_ok: bool) -> dict:
    if not pico.has_led:
        return _item("LED", None, "no RGB LED in this firmware")
    try:
        for colour in ("red", "green", "blue"):
            pico.led(colour)
            time.sleep(LED_STEP_S)
        pico.led("pass" if all_ok else "error")
    except PicoError as error:
        return _item("LED", False, str(error))
    return _item("LED", None, "red, green, blue, then " + ("green" if all_ok else "red") + ": look at it")
