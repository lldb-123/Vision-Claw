"""Replies produced by the current local STM32 firmware."""

from enum import IntEnum
from math import isfinite


class AxisState(IntEnum):
    IDLE = 0
    MOVING = 1
    HOMING = 2
    LIMIT = 3
    ESTOP = 4
    FAULT = 5


class TrayState(IntEnum):
    IDLE = 0
    RUNNING = 1
    ESTOP = 2


AXIS_FIELDS = dict(pos_steps=int, pos_mm=float, target=int, state=AxisState,
                   enabled=int, homed=int, min=int, max=int)
STATUS_FIELDS = {
    "X": AXIS_FIELDS,
    "Y": AXIS_FIELDS,
    "Z": dict(pulse_us=int, target_us=int, enabled=int, busy=int, estop=int,
              feedback=str),
    "TRAY": dict(state=TrayState, dir=int, speed=int, pulse_us=int,
                 remaining_ms=int, feedback=str),
}


def parse_status(reply, expected):
    result = {}
    for line in reply.splitlines():
        words = line.split()
        if len(words) < 3 or words[0] != "STATUS":
            raise ValueError(f"invalid status line: {line}")
        part = words[1]
        if part not in expected or part in result:
            raise ValueError(f"unexpected status section: {part}")
        fields = STATUS_FIELDS[part]
        values = {}
        for word in words[2:]:
            key, separator, raw = word.partition("=")
            if not separator or not raw or key in values or key not in fields:
                raise ValueError(f"invalid status field: {word}")
            convert = fields[key]
            values[key] = convert(int(raw)) if issubclass(convert, IntEnum) else convert(raw)
        if values.keys() != fields.keys():
            raise ValueError(f"incomplete status section: {part}")
        for flag in ("enabled", "homed", "min", "max", "busy", "estop"):
            if flag in values and values[flag] not in (0, 1):
                raise ValueError(f"invalid status flag: {flag}")
        if part in ("X", "Y") and not isfinite(values["pos_mm"]):
            raise ValueError("non-finite axis position")
        if part == "TRAY":
            values["direction"] = values.pop("dir")
        result[part] = values
    if result.keys() != set(expected):
        raise ValueError("incomplete status reply")
    return result


def format_status(section, fields):
    values = []
    for key in STATUS_FIELDS[section]:
        value = fields["direction" if key == "dir" else key]
        values.append(f"{key}={int(value) if isinstance(value, IntEnum) else value}")
    return f"STATUS {section} " + " ".join(values)
