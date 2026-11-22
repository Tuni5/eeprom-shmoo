"""One log of everything that went over the wire, for the GUI.

The Pico link writes its lines here directly. psu.py logs through the
standard logging module; LogHandler forwards those records, so psu.py stays
exactly as it came from power-rail-bench.
"""

import itertools
import logging
import threading
import time
from collections import deque

MAX_LINES = 3000
MAX_TEXT = 140          # long XFER lines are cut, the run records keep the data

_lines = deque(maxlen=MAX_LINES)
_seq = itertools.count(1)
_lock = threading.Lock()


def add(source: str, direction: str, text: str) -> None:
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + " ..."
    with _lock:
        _lines.append({"seq": next(_seq), "t": time.time(), "source": source,
                       "dir": direction, "text": text})


def since(seq: int, limit: int = 400) -> list[dict]:
    with _lock:
        newer = [line for line in _lines if line["seq"] > seq]
    return newer[-limit:]


class LogHandler(logging.Handler):
    """Forwards log records of one logger (e.g. bench.psu) into this log."""

    def __init__(self, source: str):
        super().__init__(logging.DEBUG)
        self.source = source

    def emit(self, record: logging.LogRecord) -> None:
        try:
            add(self.source, "", record.getMessage())
        except Exception:
            self.handleError(record)
