"""From the records of one run to what the GUI draws.

Works the same for a run in progress and for a JSONL file from runs/.
The GUI does no arithmetic of its own: cell states, datasheet limits and
margins are all decided here.
"""

BENCH_TOL_NS = 0.05     # two periods closer than this are the same column


def limit_period_ns(device: dict, volts: float) -> float | None:
    """Shortest period the datasheet guarantees at this supply, None if out of spec."""
    f_max = [lim["f_max_hz"] for lim in device.get("limits", [])
             if lim["v_min"] <= volts <= lim["v_max"]]
    return 1e9 / max(f_max) if f_max else None


def cell_state(cell: dict) -> str:
    if cell["passed"] == cell["total"]:
        return "pass"
    if cell["passed"] == 0:
        stuck = cell["signatures"].get("stuck", 0)
        return "stuck" if stuck == cell["total"] else "fail"
    return "partial"


def build(records: list[dict]) -> dict | None:
    head = next((r for r in records if r["type"] == "run"), None)
    if head is None:
        return None
    device = head["device"]
    columns = head["columns"]
    rows = []
    for v_set in head["voltages_v"]:
        volts = v_set if v_set is not None else device["nominal_v"]
        rows.append({"v_set": v_set, "v": volts,
                     "label": f"{volts:.2f} V" if v_set is not None else "VDUT fixed",
                     "out_of_spec": not device["vcc_min_v"] <= volts <= device["vcc_max_v"],
                     "limit_ns": limit_period_ns(device, volts),
                     "v_psu": None, "vdut_v": None, "temp_c": None})
    cells = [[None] * len(columns) for _ in rows]
    checks, end, current = [], None, None
    for rec in records:
        kind = rec["type"]
        if kind == "row":
            rows[rec["row"]].update(v_psu=rec.get("v_psu"), vdut_v=rec.get("vdut_v"),
                                    temp_c=rec.get("temp_c"))
            current = {"row": rec["row"], "col": 0}
        elif kind == "cell":
            cell = dict(rec, state=cell_state(rec))
            cells[rec["row"]][rec["col"]] = cell
            current = {"row": rec["row"], "col": rec["col"] + 1}
        elif kind == "check":
            checks.append(rec)
        elif kind == "end":
            end = rec
    if current and current["col"] >= len(columns):
        current = {"row": current["row"] + 1, "col": 0}       # next voltage step is being set
    for r, row in enumerate(rows):
        row.update(summarize_row(cells[r], columns, row["limit_ns"], head["bench_min_period_ns"]))
    measured = sum(c is not None for line in cells for c in line)
    return {"header": head, "columns": columns, "rows": rows, "cells": cells,
            "checks": checks, "end": end, "current": None if end else current,
            "cells_done": measured, "cells_total": len(rows) * len(columns)}


def summarize_row(cells: list, columns: list, limit_ns: float | None, bench_ns: float) -> dict:
    """Where the row stops passing, and what that says about the datasheet limit.

    min_pass_ns  shortest period that passes together with every slower one
    fail_ns      the next faster column, the first that does not pass fully
    verdict      margin       passes at the limit or faster; margin_ns is a lower
                              bound, the real edge lies between fail_ns and min_pass_ns
                 violation    a column inside the guaranteed range does not pass
                 unresolved   the limit falls between min_pass_ns and fail_ns;
                              the grid has no column to decide it
                 beyond_bench every clock passes and the limit is faster than the
                              fastest clock the Pico makes: the bench cannot reach it
                 not_reached  every clock passes and the limit is faster than the
                              fastest clock in this run; a faster run could reach it
                 out_of_spec  no datasheet limit at this supply
                 no_pass      not even the slowest column passes
    """
    empty = {"min_pass_ns": None, "fail_ns": None, "margin_ns": None,
             "verdict": None, "at_bench_limit": False}
    if not cells or any(c is None for c in cells):
        return empty
    min_pass = fail = None
    slowest_first = sorted(zip(columns, cells), key=lambda pair: -pair[0]["period_ns"])
    for col, cell in slowest_first:
        if cell["state"] != "pass":
            fail = col["period_ns"]
            break
        min_pass = col["period_ns"]
    at_bench = min_pass is not None and abs(min_pass - bench_ns) < BENCH_TOL_NS
    margin = None
    if min_pass is None:
        verdict = "no_pass"
    elif limit_ns is None:
        verdict = "out_of_spec"
    elif min_pass <= limit_ns + BENCH_TOL_NS:
        verdict, margin = "margin", limit_ns - min_pass
    elif fail is None:
        verdict = "beyond_bench" if at_bench else "not_reached"
    elif fail >= limit_ns - BENCH_TOL_NS:
        verdict = "violation"
    else:
        verdict = "unresolved"
    return {"min_pass_ns": min_pass, "fail_ns": fail, "margin_ns": margin,
            "verdict": verdict, "at_bench_limit": at_bench}
