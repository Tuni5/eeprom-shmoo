"""VDUT sense calibration: three supply points against a reference meter.

The host sets the supply to each point, reads the ADC (mean of many samples)
and takes the reference voltage typed in from the meter at the board (or the
supply's own reading, if left as it is). A straight line through the points,
VDUT = gain * raw + offset, goes to the Pico, which only stores it.
The residual of each point shows whether the line fits: a few mV is normal,
more than LINEAR_LIMIT_V means the sense input is not linear.
"""

import time

from bench import config, psu

POINTS_V = (1.5, 3.3, 4.8)
ADC_SAMPLES = 256
SETTLE_S = 1.5
LINEAR_LIMIT_V = 0.010


def set_point(pico, supply, volts: float) -> dict:
    """Supply on at `volts` with the run limits, settled; ADC and supply read."""
    if not config.BENCH_MIN_VDUT_V <= volts <= config.BENCH_MAX_VDUT_V:
        raise ValueError(f"{volts} V outside {config.BENCH_MIN_VDUT_V}..{config.BENCH_MAX_VDUT_V} V")
    supply.set_ovp(config.RUN_OVP_V)
    supply.set_ocp(config.RUN_OCP_A)
    supply.set_current(config.RUN_CURRENT_LIMIT_A)
    supply.set_voltage(volts)
    if not supply.call(psu.output_is_on):
        supply.output(True)
    time.sleep(SETTLE_S)
    supply.call(psu.wait_for_voltage, volts)
    raw = pico.adc(ADC_SAMPLES)
    return {"v_set": volts, "raw": raw, "v_adc": round(pico.to_volts(raw), 4),
            "v_psu": round(supply.call(psu.measure)[0], 4)}


def fit(points: list[dict]) -> dict:
    """Least-squares line through (raw, v_ref). Residuals in V, reference minus line."""
    n = len(points)
    if n < 2:
        raise ValueError("at least two points")
    xs = [p["raw"] for p in points]
    ys = [p["v_ref"] for p in points]
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        raise ValueError("all points have the same ADC reading")
    gain = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    offset = my - gain * mx
    residuals = [round(y - (gain * x + offset), 5) for x, y in zip(xs, ys)]
    return {"gain": gain, "offset": offset, "residuals_v": residuals,
            "linear": max(abs(r) for r in residuals) <= LINEAR_LIMIT_V,
            "limit_v": LINEAR_LIMIT_V}
