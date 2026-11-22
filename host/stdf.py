"""STDF V4 output, written next to the JSONL file while a run goes.

STDF is the industry's test data format, but it has no shmoo record. This is
how a shmoo run maps onto the standard records:

    file                   FAR, MIR at the start; HBR, SBR, PCR, MRR at the end
    one run                one part (PIR ... PRR), head 1, site = chip select
    each cell              PTR "SHMOO VDUT=3.300V SCK=31.250MHz",
                           RESULT = pass rate in %, low limit 100 %
    each VDUT step         PTR "VDUT_SUPPLY VDUT=3.300V", RESULT in V, no limits
                           PTR "VDUT_CHIP VDUT=3.300V" if the sense is configured
                           PTR "BOARD_TEMP VDUT=3.300V", TMP275 in C, if the board has it
                           (MIR TST_TEMP: board temperature at the start)
    each pattern check     PTR "PATTERN_CHECK ...", RESULT 1 or 0, low limit 1

Test numbers are fixed by position, so the same cell has the same number in
every run with the same grid:
    1_000_000 + 1000 * row + col   cells
    2_000_000 + row                supply reading
    3_000_000 + row                VDUT sense
    4_000_000 + row                board temperature
    9_000_000 + n                  pattern checks

The part goes to bin 1 when no VDUT row fails inside the datasheet window and
every pattern check passed, otherwise to bin 2. A run that stopped early is
flagged as an abnormal end.

The JSONL file stays the full record (failure signatures, first failing read).
"""

import socket
import struct
import time

import analysis

CPU_TYPE_PC = 2                  # little endian
STDF_VERSION = 4
HEAD = 1
ALL_HEADS = 255
MISSING_U4 = 4294967295
NO_COORD = -32768

# OPT_FLAG of the PTR. Bit 1 is reserved and must be set.
OPT_BASE = 0x02 | 0x04 | 0x08    # no low spec, no high spec
OPT_LOW_ONLY = OPT_BASE | 0x20 | 0x80                 # HI_LIMIT invalid, no high limit
OPT_NO_LIMITS = OPT_BASE | 0x10 | 0x20 | 0x40 | 0x80  # neither limit
TEST_FAILED = 0x80
NO_PASS_FAIL = 0x40              # TEST_FLG: completed without a pass/fail verdict
PART_ABNORMAL = 0x04             # PART_FLG bits
PART_FAILED = 0x08

_FORMATS = {"U1": "<B", "U2": "<H", "U4": "<I", "I1": "<b", "I2": "<h", "R4": "<f", "B1": "<B"}


def _encode(fmt: str, value) -> bytes:
    if fmt in _FORMATS:
        return struct.pack(_FORMATS[fmt], value)
    if fmt == "C1":
        return (str(value) or " ").encode("ascii", "replace")[:1]
    if fmt == "Cn":
        data = str(value).encode("ascii", "replace")[:255]
        return bytes([len(data)]) + data
    if fmt == "Bn":
        data = bytes(value)[:255]
        return bytes([len(data)]) + data
    raise ValueError(f"unknown STDF field type {fmt}")


class Writer:
    """Writes STDF records: a 4-byte header, then the fields in order."""

    def __init__(self, path):
        self._file = open(path, "wb")

    def record(self, typ: int, sub: int, fields: list[tuple[str, object]]) -> None:
        body = b"".join(_encode(fmt, value) for fmt, value in fields)
        self._file.write(struct.pack("<HBB", len(body), typ, sub) + body)
        self._file.flush()

    def close(self) -> None:
        self._file.close()


class ShmooStdf:
    """Turns the run records of shmoo.py into STDF, one record at a time."""

    def __init__(self, path):
        self._w = Writer(path)
        self._site = 1
        self._tests = 0
        self._checks = 0
        self._t0 = time.time()
        self._head = None

    def add(self, record: dict, records: list[dict]) -> None:
        kind = record["type"]
        if kind == "run":
            self._start(record)
        elif kind == "row":
            self._row(record)
        elif kind == "cell":
            self._cell(record)
        elif kind == "check":
            self._check(record)
        elif kind == "end":
            self._end(record, records)

    # --- records -----------------------------------------------------------------------

    def _start(self, head: dict) -> None:
        self._head = head
        s, dev = head["settings"], head["device"]
        self._site = s["cs"]
        now = int(self._t0)
        pico = head["pico"]
        temp = "" if head.get("temp_c") is None else f"{head['temp_c']:.1f}C"
        user = f"Pico {pico['board']} fw {pico['version']}; supply {head['psu'] or 'none'}"
        self._w.record(0, 10, [("U1", CPU_TYPE_PC), ("U1", STDF_VERSION)])               # FAR
        self._w.record(1, 10, [                                                          # MIR
            ("U4", now), ("U4", now), ("U1", 1), ("C1", "E"), ("C1", " "), ("C1", " "),
            ("U2", 65535), ("C1", " "),
            ("Cn", head["file"].removesuffix(".jsonl")),   # LOT_ID
            ("Cn", dev["name"]),                           # PART_TYP
            ("Cn", socket.gethostname()),                  # NODE_NAM
            ("Cn", "shmoo-dut"),                           # TSTR_TYP
            ("Cn", "spi_shmoo"), ("Cn", "0.1"),            # JOB_NAM, JOB_REV
            ("Cn", ""), ("Cn", ""),                        # SBLOT_ID, OPER_NAM
            ("Cn", "shmoo-dut host"), ("Cn", "0.1"),       # EXEC_TYP, EXEC_VER
            ("Cn", "CHAR"), ("Cn", temp),                  # TEST_COD, TST_TEMP (board, at start)
            ("Cn", user),                                  # USER_TXT
        ] + [("Cn", "")] * 17)                             # AUX_FILE ... SUPR_NAM
        self._w.record(5, 10, [("U1", HEAD), ("U1", self._site)])                        # PIR

    def _row(self, rec: dict) -> None:
        volts = self._row_volts(rec["row"])
        if rec.get("v_psu") is not None:
            self._ptr(2_000_000 + rec["row"], rec["v_psu"], f"VDUT_SUPPLY VDUT={volts}", "V")
        if rec.get("vdut_v") is not None:
            self._ptr(3_000_000 + rec["row"], rec["vdut_v"], f"VDUT_CHIP VDUT={volts}", "V")
        if rec.get("temp_c") is not None:
            self._ptr(4_000_000 + rec["row"], rec["temp_c"], f"BOARD_TEMP VDUT={volts}", "C")

    def _cell(self, rec: dict) -> None:
        rate = 100.0 * rec["passed"] / rec["total"]
        text = f"SHMOO VDUT={self._row_volts(rec['row'])} SCK={rec['actual_hz'] / 1e6:.3f}MHz"
        self._ptr(1_000_000 + 1000 * rec["row"] + rec["col"], rate, text, "%", low_limit=100.0)

    def _check(self, rec: dict) -> None:
        self._checks += 1
        self._ptr(9_000_000 + self._checks, 1.0 if rec["ok"] else 0.0,
                  f"PATTERN_CHECK {rec['what']}", "", low_limit=1.0)

    def _end(self, rec: dict, records: list[dict]) -> None:
        view = analysis.build(records)
        good = (rec["state"] == "done" and view is not None
                and all(r["verdict"] != "violation" for r in view["rows"])
                and all(c["ok"] for c in view["checks"]))
        flags = (0 if good else PART_FAILED) | (0 if rec["state"] == "done" else PART_ABNORMAL)
        bin_num = 1 if good else 2
        elapsed_ms = int((time.time() - self._t0) * 1000)
        self._w.record(5, 20, [                                                          # PRR
            ("U1", HEAD), ("U1", self._site), ("B1", flags), ("U2", min(self._tests, 65535)),
            ("U2", bin_num), ("U2", bin_num), ("I2", NO_COORD), ("I2", NO_COORD),
            ("U4", elapsed_ms), ("Cn", f"CS{self._site}"),
            ("Cn", f"{rec['state']} {rec.get('message', '')}".strip()), ("Bn", b"")])
        for typ_sub in ((1, 40), (1, 50)):                                               # HBR, SBR
            self._w.record(*typ_sub, [("U1", ALL_HEADS), ("U1", 0), ("U2", bin_num), ("U4", 1),
                                      ("C1", "P" if good else "F"), ("Cn", "PASS" if good else "FAIL")])
        self._w.record(1, 30, [("U1", ALL_HEADS), ("U1", 0), ("U4", 1), ("U4", 0),       # PCR
                               ("U4", 0 if rec["state"] == "done" else 1), ("U4", 1 if good else 0),
                               ("U4", MISSING_U4)])
        self._w.record(1, 20, [("U4", int(time.time())), ("C1", " "),                    # MRR
                               ("Cn", rec["state"]), ("Cn", rec.get("message", ""))])
        self._w.close()

    # --- helpers -----------------------------------------------------------------------

    def _ptr(self, num: int, result: float, text: str, units: str, low_limit: float | None = None):
        self._tests += 1
        if low_limit is None:
            test_flg, opt, low = NO_PASS_FAIL, OPT_NO_LIMITS, 0.0
        else:
            test_flg = TEST_FAILED if result < low_limit else 0
            opt, low = OPT_LOW_ONLY, low_limit
        self._w.record(15, 10, [
            ("U4", num), ("U1", HEAD), ("U1", self._site), ("B1", test_flg), ("B1", 0),
            ("R4", result), ("Cn", text), ("Cn", ""), ("B1", opt),
            ("I1", 0), ("I1", 0), ("I1", 0), ("R4", low), ("R4", 0.0),
            ("Cn", units), ("Cn", ""), ("Cn", ""), ("Cn", ""), ("R4", 0.0), ("R4", 0.0)])

    def _row_volts(self, row: int) -> str:
        v_set = self._head["voltages_v"][row]
        return f"{v_set:.3f}V" if v_set is not None else "PICO3V3"

    def close(self) -> None:
        """Release the file if the run ends without an end record."""
        try:
            self._w.close()
        except Exception:
            pass
