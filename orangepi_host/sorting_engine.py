"""Deterministic sorting round driven by the simulator and mock vision."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path
from uuid import uuid4

from firmware_protocol import AxisState, TrayState


CONFIG = Path(__file__).with_name("config") / "simulation.json"
RUNNING = {"HOMING", "Z_UP", "POSITIONING", "TRAY_SETTLE", "Z_DOWN", "PUSHING",
           "RETRACTING", "PARKING", "VERIFY_DROP", "DISPLAY_ACK"}
DROP_WINDOW = {"PUSHING", "RETRACTING", "PARKING", "VERIFY_DROP"}


@dataclass(frozen=True)
class Target:
    category: tuple[str, str, str, str]
    name: str
    image: str
    approach: tuple[int, int]
    push_end: tuple[int, int]


class MockVision:
    CATEGORIES = (
        ("red", "none", "红色圆锥", "red"),
        ("blue", "none", "蓝色圆锥", "blue"),
        ("navyblue", "none", "深蓝色圆锥", "navyblue"),
        ("black", "none", "黑色圆锥", "black"),
        ("white", "none", "白色圆锥", "white"),
        ("red", "stain", "红色圆锥·模拟污渍", "red"),
    )

    def __init__(self, demo):
        samples = self.CATEGORIES[:1] if demo == "single" else self.CATEGORIES * 3
        self.targets = [Target(("cone", color, info, ""), name, f"/demo-images/{image}.png",
                               (25 + 2 * (i % 6), 34), (44, 34))
                        for i, (color, info, name, image) in enumerate(samples)]
        self.outcome = "success"

    def detect(self, index):
        if index == len(self.targets):
            return None
        if self.outcome == "vision_error":
            raise RuntimeError("VISION_ERROR")
        return self.targets[index]

    def target_absent(self):
        if self.outcome == "verify_error":
            raise RuntimeError("VISION_ERROR")
        return self.outcome in {"success", "duplicate_drop", "missing_edge"}


@dataclass(frozen=True)
class Result:
    round_id: str
    sequence: int
    name: str
    image: str
    bin: int
    total: int


def tray_delta(current, target):
    # The 180-degree tie always uses clockwise motion.
    return (target - current + 2) % 6 - 2


class SortingRound:
    def __init__(self, host, demo):
        self.host = host
        self.demo = demo
        self.vision = MockVision(demo)
        self.config = self._read_config()
        self.current_bin = self.config["initial_bin"][demo]
        self.phase = "IDLE"
        self.round_id = None
        self.started = self.ended = None
        self.total = 0
        self.catalog = {}
        self.bin_counts = [0] * 6
        self.result = None
        self.trace = []
        self.reason = ""
        self.tray_target = None
        self.target = None
        self.bin = None
        self.actions = ()
        self.step_deadline = 0.0
        self.ready_at = 0.0
        self.drop_ids = set()
        self.mock_edges_emitted = False
        self.acked = False
        self.display_attempt = 0

    @staticmethod
    def _read_config():
        with CONFIG.open(encoding="utf-8") as file:
            return json.load(file)

    @property
    def running(self):
        return self.phase in RUNNING

    def start(self, now):
        if self.phase not in {"IDLE", "FINISHED"}:
            raise RuntimeError("当前轮次不可启动")
        if self.current_bin is None:
            raise RuntimeError("模拟盒号不可信，请重启模拟服务以恢复初始位置")
        self.round_id = uuid4().hex
        self.started, self.ended = now, None
        self.total = 0
        self.catalog.clear()
        self.bin_counts = [0] * 6
        self.result = None
        self.trace.clear()
        self.reason = ""
        self.display_attempt = 0
        if self.host.sim.z["pulse_us"] != self.config["z_up_us"]:
            self._servo("Z_UP", "z_up_us", now)
        else:
            self._home(now)

    def _home(self, now):
        if not all(axis["enabled"] for axis in self.host.sim.axes.values()):
            self.host.submit("ENABLE ALL")
        self._command("HOMING", "HOME ALL", now, timeout=self.config["home_timeout_s"])

    def abort(self, reason, *, stop=True):
        now = self.host.clock()
        if self.tray_target is not None or reason == "ESTOP":
            self.current_bin = None
        self.tray_target = None
        self.reason, self.ended = reason, now
        phase = reason if reason in {"ESTOP", "STOPPED", "DEADLINE", "DISPLAY_ERROR"} else "ERROR"
        self._phase(phase, now)
        if stop:
            self.host.submit("STOP ALL")

    def acknowledge(self, round_id, sequence, now):
        if (self.phase != "DISPLAY_ACK" or self.acked or self.result is None
                or round_id != self.result.round_id or sequence != self.result.sequence
                or now >= self.started + self.config["round_limit_s"] or now >= self.step_deadline):
            return False
        self.acked = True
        self._trace("DISPLAY_CONFIRMED", now)
        return True

    def drop_edge(self, round_id, sequence, event_id, now):
        if (self.phase not in DROP_WINDOW or round_id != self.round_id or sequence != self.total + 1
                or event_id in self.drop_ids or now >= self.started + self.config["round_limit_s"]):
            return False
        if self.phase == "PUSHING" and self.host.commands[self.actions[0]].phase not in {"ACCEPTED", "COMPLETED"}:
            return False
        self.drop_ids.add(event_id)
        self._trace("DROP_EDGE", now)
        return True

    def snapshot(self, now, *, include_history=True):
        names = {value[0]: value[1] for value in self.catalog.values()}
        state = dict(round_id=self.round_id, state=self.phase, reason=self.reason, total=self.total,
                     result=asdict(self.result) if self.result else None, current_bin=self.current_bin,
                     bins=[dict(bin=index, name=names.get(index), count=count)
                           for index, count in enumerate(self.bin_counts, 1)],
                     display_attempt=self.display_attempt,
                     awaiting_display=self.phase == "DISPLAY_ACK" and not self.acked,
                     elapsed_s=round(self._elapsed(now), 2), limit_s=self.config["round_limit_s"])
        if include_history:
            state["history"] = [entry.copy() for entry in self.trace]
        return state

    def _elapsed(self, now):
        if self.started is None:
            return 0.0
        return min(self.config["round_limit_s"], (self.ended if self.ended is not None else now) - self.started)

    def _trace(self, event, now):
        displaying = self.phase in {"DISPLAY_ACK", "DISPLAY_ERROR", "FINISHED"}
        sequence = self.total if displaying else self.total + 1
        self.trace.append(dict(round_id=self.round_id, sequence=sequence, event=event,
                               elapsed_s=round(self._elapsed(now), 3)))

    def _phase(self, phase, now):
        self.phase = phase
        self.actions = ()
        self._trace(phase, now)

    def _command(self, phase, command, now, *, timeout=None):
        self._phase(phase, now)
        self.actions = (self.host.submit(command),)
        self.step_deadline = now + (timeout if timeout is not None else self.config["action_timeout_s"])

    def _servo(self, phase, key, now):
        pulse, ms = self.config[key], self.config["z_ms"]
        self._command(phase, f"SERVO Z {pulse} {ms}", now)

    def _xy(self, phase, point, z_key, speed_key, now):
        z = self.host.sim.z
        expected_pulse = self.config[z_key]
        if z["busy"] or z["pulse_us"] != expected_pulse:
            self.abort("Z_INTERLOCK")
            return
        if any(not 0 <= coordinate <= self.config["axis_max_mm"] for coordinate in point):
            self.abort("PATH_OUT_OF_RANGE")
            return
        x, y = point
        self._command(phase, f"GOTO_XYZ {x} {y} {expected_pulse} {self.config[speed_key]} 20", now)

    def _next_target(self, now):
        try:
            self.target = self.vision.detect(self.total)
        except RuntimeError as exc:
            self.abort(str(exc))
            return
        if self.target is None:
            self.ended = now
            self._phase("FINISHED", now)
            return
        if self.target.category not in self.catalog:
            if len(self.catalog) == 6:
                self.abort("NO_FREE_BIN")
                return
            self.catalog[self.target.category] = (len(self.catalog) + 1, self.target.name)
        self.bin = self.catalog[self.target.category][0]
        self._xy("POSITIONING", self.target.approach, "z_up_us", "travel_mm_s", now)
        if not self.running:
            return
        delta = tray_delta(self.current_bin, self.bin)
        if delta:
            direction = "CW" if delta > 0 else "CCW"
            duration = self.config["tray"][direction][abs(delta) - 1]
            self.tray_target = self.bin
            self.actions += (self.host.submit(f"TRAY {direction} {self.config['tray']['speed']} {duration}"),)

    def tick(self, now):
        if not self.running:
            return
        if now >= self.started + self.config["round_limit_s"]:
            self.abort("DEADLINE")
            return
        if self.host.sim.z["estop"]:
            self.abort("ESTOP", stop=False)
            return
        if self.phase == "PUSHING" and not self.mock_edges_emitted and now >= self.ready_at:
            command = self.host.commands[self.actions[0]]
            if command.phase in {"ACCEPTED", "COMPLETED"}:
                self._emit_mock_edges(now)
        if self.actions:
            for ticket in self.actions:
                command = self.host.commands[ticket]
                if command.phase in {"REJECTED", "TIMED_OUT", "INTERRUPTED", "CANCELLED"}:
                    self.abort(f"ACTION_{command.phase}: {command.command}")
                    return
            if now >= self.step_deadline:
                self.abort(f"ACTION_TIMEOUT: {self.phase}")
                return
            if any(self.host.commands[ticket].phase != "COMPLETED" for ticket in self.actions):
                return

        if self.phase == "Z_UP":
            self._home(now)
        elif self.phase == "HOMING":
            if any(axis["state"] != AxisState.IDLE or not axis["homed"] for axis in self.host.sim.axes.values()):
                self.abort("HOME_INCOMPLETE")
            else:
                self._next_target(now)
        elif self.phase == "POSITIONING":
            if self.tray_target is not None:
                self._phase("TRAY_SETTLE", now)
                self.ready_at = now + self.config["tray"]["settle_s"]
            else:
                self._lower_z(now)
        elif self.phase == "TRAY_SETTLE" and now >= self.ready_at:
            if self._tray_idle():
                self.current_bin, self.tray_target = self.tray_target, None
                self._lower_z(now)
            else:
                self.abort("TRAY_INTERLOCK")
        elif self.phase == "Z_DOWN":
            self.drop_ids.clear()
            self.mock_edges_emitted = False
            self.ready_at = now + self.config["mock_edge_s"]
            self._xy("PUSHING", self.target.push_end, "z_down_us", "push_mm_s", now)
        elif self.phase == "PUSHING":
            self._servo("RETRACTING", "z_up_us", now)
        elif self.phase == "RETRACTING":
            self._xy("PARKING", self.config["park_mm"], "z_up_us", "travel_mm_s", now)
        elif self.phase == "PARKING":
            self._phase("VERIFY_DROP", now)
            self.ready_at = now + self.config["verify_settle_s"]
        elif self.phase == "VERIFY_DROP" and now >= self.ready_at:
            self._verify_drop(now)
        elif self.phase == "DISPLAY_ACK":
            self._wait_display(now)

    def _tray_idle(self):
        return self.host.sim.tray["state"] == TrayState.IDLE

    def _lower_z(self, now):
        if not self._tray_idle() or self.current_bin != self.bin:
            self.abort("TRAY_INTERLOCK")
        else:
            self._servo("Z_DOWN", "z_down_us", now)

    def _emit_mock_edges(self, now):
        self.mock_edges_emitted = True
        event_count = {"success": 1, "duplicate_drop": 2, "target_present": 1, "verify_error": 1}
        for event in range(event_count.get(self.vision.outcome, 0)):
            self.drop_edge(self.round_id, self.total + 1, f"mock-{event}", now)

    def _verify_drop(self, now):
        try:
            absent = self.vision.target_absent()
        except RuntimeError as exc:
            self.abort(str(exc))
            return
        if len(self.drop_ids) != 1 or not absent:
            self.abort("NO_DROP" if not self.drop_ids and not absent else "DROP_UNCERTAIN")
            return
        self.total += 1
        self.bin_counts[self.bin - 1] += 1
        self.result = Result(self.round_id, self.total, self.target.name, self.target.image, self.bin, self.total)
        self.acked = False
        self.display_attempt = 1
        self.step_deadline = now + self.config["display_ack_s"]
        self._phase("DISPLAY_ACK", now)

    def _wait_display(self, now):
        if self.acked:
            self._next_target(now)
        elif now >= self.step_deadline:
            if self.display_attempt >= self.config["display_attempts"]:
                self.abort("DISPLAY_ERROR")
            else:
                self.display_attempt += 1
                self.step_deadline = now + self.config["display_ack_s"]
                self._trace("DISPLAY_RETRY", now)
