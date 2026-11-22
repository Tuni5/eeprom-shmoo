"""Board RGB LED as connection and traffic indicator, like status_led.py.

    off      no host connected (after power-up or BYE)
    white    a host has identified the instrument with IDN
    colour   set by the host with LED (blue while a run is active, red after an error)
    flicker  every command switches the LED off for a moment

The flicker runs on a one-shot timer, so it never delays a command.
"""

from machine import PWM, Pin, Timer

WHITE = (255, 255, 255)
OFF = (0, 0, 0)


class RgbLed:
    def __init__(self, pins, level, blink_ms):
        self._pwm = []
        for gp in pins:
            pwm = PWM(Pin(gp))
            pwm.freq(1000)
            pwm.duty_u16(0)
            self._pwm.append(pwm)
        self._scale = 65535 * level / 255
        self._blink_ms = blink_ms
        self._timer = Timer()
        self._connected = False
        self._colour = WHITE

    def set_connected(self, connected):
        self._connected = connected
        self._colour = WHITE
        self._show_state()

    def set_colour(self, rgb):
        self._colour = rgb
        self._show_state()

    def blink(self):
        """Switch the LED off briefly (or on, if no host), then back to its state."""
        self._write(OFF if self._connected else self._colour)
        self._timer.init(mode=Timer.ONE_SHOT, period=self._blink_ms,
                         callback=lambda timer: self._show_state())

    def _show_state(self):
        self._write(self._colour if self._connected else OFF)

    def _write(self, rgb):
        for pwm, value in zip(self._pwm, rgb):
            pwm.duty_u16(int(value * self._scale))
