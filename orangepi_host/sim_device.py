"""Time-based model of the local STM32, without a serial connection."""

from collections import deque
from dataclasses import dataclass
from math import ceil, floor, hypot, inf, isfinite

from firmware_protocol import AxisState, TrayState, format_status


STEPS_PER_MM = 80
MAX_STEPS = 260 * STEPS_PER_MM
MIN_SPEED, MAX_SPEED = 100, 12000
Z_UP, Z_DOWN = 2500, 500


@dataclass
class Motion:
    ticket: int
    started: float
    ends: float
    initial: int = 0
    target: int = 0
    interrupt_at: float = inf
    stalled: bool = False

    def position(self, now):
        fraction = min(1, (now - self.started) / (self.ends - self.started))
        return round(self.initial + (self.target - self.initial) * fraction)


class CommandError(ValueError):
    pass


def steps(mm):
    value = mm * STEPS_PER_MM
    return floor(value + 0.5) if value >= 0 else ceil(value - 0.5)


def number(raw, reason="FORMAT"):
    try:
        value = float(raw)
    except ValueError:
        raise CommandError(reason) from None
    if not isfinite(value):
        raise CommandError(reason)
    return value


class SimDevice:
    def __init__(self):
        self.axes = {axis: dict(pos_steps=0, pos_mm=0.0, target=0, state=AxisState.IDLE,
                               enabled=1, homed=0, min=1, max=0) for axis in ("X", "Y")}
        self.z = dict(pulse_us=1500, target_us=1500, enabled=1, busy=0, estop=0, feedback="NONE")
        self.tray = dict(state=TrayState.IDLE, direction=0, speed=0, pulse_us=1500,
                         remaining_ms=0, feedback="OPEN_LOOP")
        self.active = {}
        self.z_queue = deque()
        self.outcomes = []
        self.faults = {}

    def inject(self, command, fault):
        if fault not in ("reject", "ack_timeout", "hang", "interrupt"):
            raise ValueError("unknown simulated fault")
        self.faults[command] = fault

    def status(self, command):
        if command == "TRAY STATUS":
            return format_status("TRAY", self.tray)
        return "\n".join(format_status(axis, data) for axis, data in (*self.axes.items(), ("Z", self.z)))

    def advance(self, now):
        for resource in tuple(self.active):
            while resource in self.active:
                motion = self.active[resource]
                if motion.stalled:
                    break
                at = min(now, motion.interrupt_at)
                if resource in self.axes:
                    self._set_position(resource, motion.position(at))
                elif resource == "Z":
                    self.z["pulse_us"] = motion.position(at)
                else:
                    self.tray["remaining_ms"] = ceil(max(0, motion.ends - at) * 1000)
                if at >= motion.interrupt_at:
                    self.stop((resource,))
                    break
                if at < motion.ends:
                    break
                del self.active[resource]
                if resource in self.axes:
                    axis = self.axes[resource]
                    if axis["state"] == AxisState.HOMING:
                        axis["homed"] = 1
                    axis["state"] = AxisState.IDLE
                elif resource == "Z":
                    self.z["busy"] = 0
                    if self.z_queue:
                        self._z(*self.z_queue.popleft(), now=motion.ends)
                else:
                    self._tray_idle()
                if not self.pending(motion.ticket):
                    self.outcomes.append((motion.ticket, "COMPLETED"))
        outcomes, self.outcomes = self.outcomes, []
        return outcomes

    def pending(self, ticket):
        return (any(move.ticket == ticket for move in self.active.values())
                or any(item[0] == ticket for item in self.z_queue))

    def stop(self, resources):
        interrupted = set()
        for resource in resources:
            motion = self.active.pop(resource, None)
            if motion:
                interrupted.add(motion.ticket)
            if resource in self.axes:
                axis = self.axes[resource]
                axis["target"] = axis["pos_steps"]
                if axis["state"] in (AxisState.MOVING, AxisState.HOMING):
                    axis["state"] = AxisState.IDLE
            elif resource == "Z":
                interrupted.update(item[0] for item in self.z_queue)
                self.z_queue.clear()
                self.z.update(busy=0, target_us=self.z["pulse_us"])
            elif self.tray["state"] != TrayState.ESTOP:
                self._tray_idle()
        self.outcomes.extend((ticket, "INTERRUPTED") for ticket in sorted(interrupted))

    def _set_position(self, axis, position):
        self.axes[axis].update(pos_steps=position, pos_mm=position / STEPS_PER_MM,
                               min=int(position <= 0), max=int(position >= MAX_STEPS))

    def _axis(self, axis, ticket, target, duration, now, homing=False):
        data = self.axes[axis]
        self.active[axis] = Motion(ticket, now, now + duration, data["pos_steps"], target)
        data.update(target=target, state=AxisState.HOMING if homing else AxisState.MOVING)
        if homing:
            data["homed"] = 0

    def _z(self, ticket, pulse, duration, *, now):
        if "Z" in self.active:
            self.z_queue.append((ticket, pulse, duration))
        else:
            self.active["Z"] = Motion(ticket, now, now + duration, self.z["pulse_us"], pulse)
            self.z.update(target_us=pulse, busy=1)

    def _check_z(self, pulse, duration, reason="REJECTED"):
        if (not 500 <= pulse <= 2500 or not 20 <= duration <= 30000 or
                self.z["estop"] or not self.z["enabled"] or len(self.z_queue) >= 16):
            raise CommandError(reason)

    def _tray_idle(self):
        self.tray.update(state=TrayState.IDLE, direction=0, speed=0, pulse_us=1500, remaining_ms=0)

    def _tray(self, ticket, direction, speed, duration, now):
        if direction not in ("CW", "CCW") or not 1 <= duration <= 30000:
            raise CommandError("REJECTED")
        self.stop(("TRAY",))
        self.active["TRAY"] = Motion(ticket, now, now + duration / 1000)
        span = 25 + speed * 475 // 100
        self.tray.update(state=TrayState.RUNNING, direction=1 if direction == "CW" else 2,
                         pulse_us=1500 + (span if direction == "CW" else -span),
                         speed=speed, remaining_ms=duration)

    def _axis_target(self, axis, value, relative):
        data = self.axes[axis]
        target = value + data["pos_steps"] if relative else value
        if not data["enabled"]:
            raise CommandError("AXIS_DISABLED")
        if data["state"] not in (AxisState.IDLE, AxisState.LIMIT):
            raise CommandError(f"{axis}_BUSY")
        if not relative and not data["homed"]:
            raise CommandError(f"{axis}_NOT_HOMED")
        if (abs(value) > MAX_STEPS or abs(target) > 2**31 - 1 or
                (data["homed"] and not 0 <= target <= MAX_STEPS)):
            raise CommandError("RANGE")
        delta = target - data["pos_steps"]
        if delta < 0 and data["min"]:
            raise CommandError(f"{axis}_LIMIT_MIN")
        if delta > 0 and data["max"]:
            raise CommandError(f"{axis}_LIMIT_MAX")
        return target, abs(delta)

    def execute(self, command, ticket, now):
        if command in ("STATUS", "TRAY STATUS"):
            return self.status(command)
        fault = self.faults.pop(command, None)
        if fault == "reject":
            return "ERR INJECTED"
        try:
            self._dispatch(command.split(), ticket, now)
        except CommandError as exc:
            return f"ERR {exc}"
        except (ValueError, OverflowError):
            return "ERR FORMAT"
        for motion in self.active.values():
            if motion.ticket == ticket:
                if fault == "hang":
                    motion.stalled = True
                if fault == "interrupt":
                    motion.interrupt_at = now + (motion.ends - now) / 2
        return "" if fault == "ack_timeout" else "ACK"

    def _dispatch(self, args, ticket, now):
        name, *params = args
        if name == "ESTOP" and not params:
            self.stop(("X", "Y", "Z", "TRAY"))
            for data in self.axes.values():
                data.update(state=AxisState.ESTOP, enabled=0, homed=0)
            self.z.update(estop=1, enabled=0)
            self.tray["state"] = TrayState.ESTOP
        elif name == "CLEAR" and not params:
            if self.z["estop"]:
                for data in self.axes.values():
                    data.update(state=AxisState.IDLE, enabled=1)
                self.z.update(estop=0, enabled=1)
                self._tray_idle()
        elif name == "STOP" and params in (["ALL"], ["X"], ["Y"], ["Z"]):
            self.stop(("X", "Y", "Z", "TRAY") if params == ["ALL"] else params)
        elif name == "TRAY" and params == ["STOP"]:
            self.stop(("TRAY",))
        elif name == "DISABLE" and params in (["ALL"], ["X"], ["Y"]):
            for axis in self.axes if params == ["ALL"] else params:
                self.axes[axis]["enabled"] = 0
        elif self.z["estop"]:
            raise CommandError("ESTOP_ACTIVE")
        elif name == "ENABLE" and params in (["ALL"], ["X"], ["Y"], ["Z"]):
            for resource in ("X", "Y", "Z") if params == ["ALL"] else params:
                (self.z if resource == "Z" else self.axes[resource])["enabled"] = 1
        elif name in ("HOME", "SET_ZERO") and params in ([], ["ALL"], ["X"], ["Y"]):
            if name == "HOME" and not params:
                raise CommandError("FORMAT")
            axes = tuple(self.axes) if not params or params == ["ALL"] else params
            if any(axis in self.active for axis in axes):
                raise CommandError("REJECTED")
            if name == "HOME" and any(not self.axes[axis]["enabled"] for axis in axes):
                raise CommandError("AXIS_DISABLED")
            for axis in axes:
                if name == "HOME":
                    self._axis(axis, ticket, 0, abs(self.axes[axis]["pos_steps"]) / 300 + 0.25,
                               now, homing=True)
                else:
                    self._set_position(axis, 0)
                    self.axes[axis].update(homed=1, target=0, state=AxisState.IDLE)
        elif name == "TRAY" and params:
            self._tray_command(params, ticket, now)
        elif (name == "Z" and params in (["UP"], ["DOWN"])) or (name == "SERVO" and len(params) == 3 and params[0] == "Z"):
            pulse, duration = ((Z_UP if params[0] == "UP" else Z_DOWN, 700) if name == "Z"
                               else (int(params[1]), int(params[2])))
            self._check_z(pulse, duration)
            self._z(ticket, pulse, duration / 1000, now=now)
        elif name in ("MOVE", "GOTO", "MOVE_MM", "GOTO_MM") and len(params) == 3 and params[0] in self.axes:
            axis, raw, raw_speed = params
            in_mm = name.endswith("_MM")
            value = steps(number(raw, "RANGE")) if in_mm else int(raw)
            speed = number(raw_speed, "SPEED") * (STEPS_PER_MM if in_mm else 1)
            target, distance = self._axis_target(axis, value, name.startswith("MOVE"))
            if not MIN_SPEED <= speed <= MAX_SPEED:
                raise CommandError("SPEED")
            if distance:
                self._axis(axis, ticket, target, distance / speed, now)
        elif name in ("MOVE_XYZ", "GOTO_XYZ") and len(params) in (4, 5):
            self._xyz(params, name == "MOVE_XYZ", ticket, now)
        else:
            raise CommandError("FORMAT")

    def _tray_command(self, params, ticket, now):
        direction = params[0]
        if direction in ("CW", "CCW") and len(params) in (2, 3):
            speed = int(params[1])
            duration = int(params[2]) if len(params) == 3 else 1000
        elif direction == "ANGLE" and len(params) in (3, 4):
            direction, angle = params[1], number(params[2])
            speed = int(params[3]) if len(params) == 4 else 50
            duration = floor(angle * 1200 / max(1, speed) + 0.5)
        else:
            raise CommandError("FORMAT")
        if not 1 <= speed <= 100 or not 1 <= duration <= 30000:
            raise CommandError("FORMAT")
        self._tray(ticket, direction, speed, duration, now)

    def _xyz(self, params, relative, ticket, now):
        x, y, pulse, speed, *duration = params
        speed = number(speed, "SPEED") * STEPS_PER_MM
        if not MIN_SPEED <= speed <= MAX_SPEED:
            raise CommandError("SPEED")
        pulse, ms = int(pulse), int(duration[0]) if duration else 700
        self._check_z(pulse, ms, "Z_REJECTED")
        targets = {axis: self._axis_target(axis, steps(number(raw)), relative)
                   for axis, raw in (("X", x), ("Y", y))}
        distance = hypot(*(distance for _, distance in targets.values()))
        for axis, (target, delta) in targets.items():
            if delta:
                axis_speed = max(MIN_SPEED, speed * (delta / distance))
                self._axis(axis, ticket, target, delta / axis_speed, now)
        self._z(ticket, pulse, ms / 1000, now=now)
