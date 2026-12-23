# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""RP2350B (QFN-80) pin-function table for pcbdc's pin planner (pcbdc/pin_plan.py).

Source: RP2350 datasheet (Raspberry Pi, build of 2025; section 1.2.1.2 figure 3, QFN-80 pinout; section 1.2.3,
GPIO functions of bank 0, F1 SPI, F2 UART, F3 I2C, F4 PWM, F11 UART_AUX). Pads 1-20 west, 21-40 south, 41-60 east,
61-80 north, counter-clockwise from pad 1 at the top-left (top view). SIO and PIO0-2 reach every GPIO, so 'gpio'
and 'pio' signals may use any slot. ADC: GPIO40-47 (ADC0-7) on the QFN-80.

Parts
  1. Pad to GPIO
  2. Functions of a GPIO
"""

# ---- Part 1: pad to GPIO (figure 3) ----

HEADER_GPIO = {
    **{str(p): g for p, g in zip((1, 2, 3, 4), (4, 5, 6, 7))},
    **{str(p): g for p, g in zip((6, 7, 8, 9), (8, 9, 10, 11))},
    **{str(p): g for p, g in zip((11, 12, 13, 14), (12, 13, 14, 15))},
    **{str(p): g for p, g in zip((16, 17, 18, 19, 20, 21, 22, 23), range(16, 24))},
    **{str(p): g for p, g in zip((25, 26, 27, 28), (24, 25, 26, 27))},
    **{str(p): g for p, g in zip((36, 37, 38, 39, 40), (28, 29, 30, 31, 32))},
    **{str(p): g for p, g in zip(range(42, 50), range(33, 41))},
    **{str(p): g for p, g in zip(range(52, 59), range(41, 48))},
    **{str(p): g for p, g in zip((77, 78, 79, 80), (0, 1, 2, 3))},
}

SPI_ROLES = ('rx', 'csn', 'sck', 'tx')
UART_ROLES = ('tx', 'rx', 'cts', 'rts')

# ---- Part 2: functions of a GPIO (section 1.2.3) ----


def pwm_output(gpio):
    """PWM (slice, channel): GPIO0-31 slices 0-7, repeating every 16; GPIO32-47 slices 8-11, repeating every 8."""
    if gpio < 32:
        return (gpio % 16) // 2, gpio % 2
    return 8 + ((gpio - 32) % 8) // 2, gpio % 2


def adc_channel(gpio):
    return gpio - 40 if 40 <= gpio <= 47 else None


def gpio_name(gpio):
    return f'GPIO{gpio}'


def functions(gpio):
    """Set of (kind, instance, role) a GPIO supports."""
    out = {('gpio', None, None), ('pwm', pwm_output(gpio)[0], 'ab'[gpio % 2])}
    out.add(('spi', (gpio // 8) % 2, SPI_ROLES[gpio % 4]))
    uart = ((gpio + 4) // 8) % 2
    out.add(('uart', uart, UART_ROLES[gpio % 4]))
    if gpio % 4 in (2, 3):  # F11 UART_AUX: TX/RX on the CTS/RTS positions
        out.add(('uart', uart, ('tx', 'rx')[gpio % 4 - 2]))
    out.add(('i2c', (gpio // 2) % 2, ('sda', 'scl')[gpio % 2]))
    if adc_channel(gpio) is not None:
        out.add(('adc', adc_channel(gpio), None))
    return out


def allows(gpio, kind, instance=None, role=None):
    """Whether a GPIO can carry a signal needing kind/instance/role."""
    if kind in ('gpio', 'pio'):
        return True
    return any(k == kind and (instance is None or i == instance) and (role is None or r == role)
               for k, i, r in functions(gpio))
