"""On-board LED as connection and traffic indicator.

    off      no host connected (after power-up or BYE)
    on       a host has identified the instrument with IDN
    flicker  every command inverts the LED for a moment

The flicker runs on a one-shot timer, so it never delays a command.
"""

from machine import Pin, Timer


class StatusLed:
    def __init__(self, pin_name, blink_ms):
        self._led = Pin(pin_name, Pin.OUT, value=0)
        self._blink_ms = blink_ms
        self._timer = Timer()
        self._connected = False

    def set_connected(self, connected):
        self._connected = connected
        self._show_state()

    def blink(self):
        """Invert the LED briefly, then return to the connection state."""
        self._led.value(0 if self._connected else 1)
        self._timer.init(mode=Timer.ONE_SHOT, period=self._blink_ms,
                         callback=lambda timer: self._show_state())

    def _show_state(self):
        self._led.value(1 if self._connected else 0)
