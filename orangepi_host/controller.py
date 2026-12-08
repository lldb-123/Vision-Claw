#!/usr/bin/env python3
"""Single command writer and thread-safe snapshots for the Orange Pi host."""

from collections import deque
from copy import deepcopy
from dataclasses import asdict, dataclass, field
import threading
import time

from firmware_protocol import parse_status
from sim_device import SimDevice
from sorting_engine import SortingRound

try:
    import serial
except ImportError:
    serial = None


QUERIES = {"STATUS": ("X", "Y", "Z"), "TRAY STATUS": ("TRAY",)}
STOPS = {"STOP ALL", "STOP X", "STOP Y", "STOP Z", "TRAY STOP", "ESTOP"}
PENDING = {"QUEUED", "ACCEPTED"}


@dataclass
class Command:
    id: int
    command: str
    phase: str = "QUEUED"
    reply: str = ""
    transitions: list[str] = field(default_factory=lambda: ["QUEUED"])

    def mark(self, phase):
        self.phase = phase
        self.transitions.append(phase)


class Controller:
    def __init__(self, device="/dev/ttyS3", baud=115200, simulation=False, poll_s=1.0,
                 *, clock=time.monotonic, autostart=True, demo="single"):
        if not simulation and serial is None:
            raise RuntimeError("串口模式需要 pyserial，请安装 pyserial 或显式指定 --simulation")
        self.device, self.baud, self.poll_s = device, baud, poll_s
        self.simulation, self.clock = simulation, clock
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._port = None
        self._next_poll = 0.0
        self._queue = deque()
        self._stops = deque()
        self.commands = {}
        self._sequence = 0
        self._last_command = None
        self.sim = SimDevice() if simulation else None
        self.round = SortingRound(self, demo) if simulation else None
        self._state = dict(connected=simulation, simulation=simulation, last_reply="", last_error="",
                           updated_at=time.time(), axes=deepcopy(SimDevice().axes),
                           z=dict(pulse_us=1500, target_us=1500, enabled=0, busy=0, estop=0, feedback="NONE"),
                           tray=dict(state=0, direction=0, speed=0, pulse_us=1500, remaining_ms=0,
                                     feedback="OPEN_LOOP"))
        if self.sim:
            self._refresh_sim_state()
        self._thread = None
        if autostart:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def snapshot(self):
        with self._lock:
            return {**deepcopy(self._state), "command_status": self.command_status(self._last_command),
                    "sorting": self.round.snapshot(self.clock()) if self.round else None}

    def display_snapshot(self):
        with self._lock:
            return self.round.snapshot(self.clock(), include_history=False)

    def command_status(self, ticket):
        with self._lock:
            record = self.commands.get(ticket)
            return asdict(record) if record else None

    def send(self, command):
        self.enqueue(command)
        return "QUEUED"

    def enqueue(self, command):
        if not isinstance(command, str):
            raise ValueError("invalid command")
        command = " ".join(command.split())
        if not command or not command.isascii() or len(command) > 120:
            raise ValueError("invalid command")
        with self._lock:
            if self.round and self.round.running and command not in QUERIES:
                if command not in {"ESTOP", "STOP ALL"}:
                    raise RuntimeError("分拣期间仅允许查询、全部停止和急停")
                self.round.abort("ESTOP" if command == "ESTOP" else "STOPPED", stop=False)
            elif self.round and (command == "ESTOP" or command.startswith("TRAY ") and command not in QUERIES):
                self.round.current_bin = None
            if not self.sim and not self._state["connected"]:
                raise RuntimeError("串口尚未就绪")
            return self.submit(command)

    def submit(self, command):
        """Queue a validated internal command while holding the controller lock."""
        urgent = command in STOPS
        if urgent:
            self._cancel_queued()
            if command == "ESTOP":
                while self._stops:
                    self._mark(self._stops.popleft(), "CANCELLED", "replaced by stop")
        if len(self._queue) + len(self._stops) >= 32:
            raise RuntimeError("命令队列已满")
        self._sequence += 1
        ticket = self._sequence
        self.commands[ticket] = Command(ticket, command)
        if command == "ESTOP":
            self._stops.appendleft(ticket)
        else:
            (self._stops if urgent else self._queue).append(ticket)
        self._last_command = ticket
        self._wake.set()
        return ticket

    def start_demo(self):
        with self._lock:
            if not self.round:
                raise RuntimeError("分拣演示需要模拟模式")
            if (self._queue or self._stops or self.sim.active or self._state["z"]["estop"]):
                raise RuntimeError("模拟执行器尚未空闲或急停未解除")
            self.round.start(self.clock())
            self._wake.set()
            return self.round.snapshot(self.clock())

    def acknowledge_display(self, round_id, sequence):
        with self._lock:
            accepted = self.round is not None and self.round.acknowledge(round_id, sequence, self.clock())
            self._wake.set()
            return accepted

    def close(self):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join()
        self._close_port()

    def _run(self):
        while not self._stop.is_set():
            self._wake.clear()
            self.pump()
            self._wake.wait(0.02 if self.sim else 0.05)

    def pump(self):
        with self._lock:
            if self.sim:
                now = self.clock()
                self._advance_sim(now)
                self.round.tick(now)
                self._process_next(now)
                self._advance_sim(now)
            else:
                # Serial I/O is performed only by this worker. Release the lock
                # during I/O so a pending stop can be queued immediately.
                ticket = self._next_command()
        if not self.sim:
            if ticket is not None:
                self._execute_serial(ticket)
            elif self.clock() >= self._next_poll:
                self._poll_serial()

    def _next_command(self):
        if self._stops:
            return self._stops.popleft()
        return self._queue.popleft() if self._queue else None

    def _process_next(self, now):
        ticket = self._next_command()
        if ticket is None:
            return
        command = self.commands[ticket].command
        reply = self.sim.execute(command, ticket, now)
        self._record_reply(ticket, reply)
        if reply == "ACK" and not self.sim.pending(ticket):
            self._mark(ticket, "COMPLETED")

    def _advance_sim(self, now):
        for ticket, outcome in self.sim.advance(now):
            self._mark(ticket, outcome)
        self._refresh_sim_state()

    def _refresh_sim_state(self):
        self._state.update(axes=deepcopy(self.sim.axes), z=self.sim.z.copy(), tray=self.sim.tray.copy(),
                           updated_at=time.time())

    def _mark(self, ticket, phase, reply=None):
        record = self.commands.get(ticket)
        if record and record.phase in PENDING:
            record.mark(phase)
            if reply is not None:
                record.reply = reply
        if len(self.commands) > 128:
            oldest = next((key for key, value in self.commands.items()
                           if value.phase != "QUEUED" and (self.sim is None or not self.sim.pending(key))), None)
            if oldest is not None:
                del self.commands[oldest]

    def _cancel_queued(self):
        while self._queue:
            self._mark(self._queue.popleft(), "CANCELLED", "cancelled by stop or disconnect")

    def _record_reply(self, ticket, reply):
        self._state.update(last_reply=reply, last_error="", updated_at=time.time())
        if not reply:
            self._mark(ticket, "TIMED_OUT", "ERR TIMEOUT")
            self._state["last_error"] = "ERR TIMEOUT"
        elif reply == "ACK":
            self._mark(ticket, "ACCEPTED", reply)
        elif reply.startswith("ERR"):
            self._mark(ticket, "REJECTED", reply)
            self._state["last_error"] = reply
        else:
            self._mark(ticket, "COMPLETED", reply)

    def _close_port(self):
        if self._port is not None:
            try:
                self._port.close()
            finally:
                self._port = None

    def _serial_failed(self, exc):
        try:
            self._close_port()
        except OSError:
            pass
        with self._lock:
            self._state.update(connected=False, last_error=str(exc), updated_at=time.time())
            self._cancel_queued()
        self._next_poll = self.clock() + max(1, self.poll_s)

    def _poll_serial(self):
        self._next_poll = self.clock() + self.poll_s
        try:
            if self._port is None:
                self._port = serial.Serial(self.device, self.baud, timeout=0.02, write_timeout=0.2)
                self._port.reset_input_buffer()
            parts = parse_status(self._serial("STATUS"), QUERIES["STATUS"])
            parts.update(parse_status(self._serial("TRAY STATUS"), QUERIES["TRAY STATUS"]))
            with self._lock:
                self._publish_status(parts)
                self._state["connected"] = True
        except (OSError, ValueError, TimeoutError) as exc:
            self._serial_failed(exc)

    def _execute_serial(self, ticket):
        command = self.commands[ticket].command
        try:
            reply = self._serial(command)
            with self._lock:
                if command in QUERIES and not reply.startswith("ERR"):
                    self._publish_status(parse_status(reply, QUERIES[command]))
                self._record_reply(ticket, reply)
        except (OSError, ValueError, TimeoutError) as exc:
            with self._lock:
                self._mark(ticket, "TIMED_OUT" if isinstance(exc, TimeoutError) else "UNKNOWN", str(exc))
            self._serial_failed(exc)

    def _publish_status(self, parts):
        for part, values in parts.items():
            if part in ("X", "Y"):
                self._state["axes"][part] = values
            else:
                self._state[part.lower()] = values
        self._state["updated_at"] = time.time()

    def _serial(self, command):
        if self._port is None:
            raise OSError("ERR SERIAL_DISCONNECTED")
        self._port.write((command + "\r\n").encode("ascii"))
        expected = QUERIES.get(command)
        deadline = self.clock() + 0.2
        buffer = bytearray()
        lines = []
        while self.clock() < deadline:
            buffer.extend(self._port.read_until(b"\n", size=256))
            if not buffer.endswith(b"\n"):
                if len(buffer) > 256:
                    raise ValueError("oversized serial reply")
                continue
            line = buffer.decode("ascii").strip()
            buffer.clear()
            if line == "ERR" or line.startswith("ERR ") or (line == "ACK" and not expected):
                return line
            if expected and line.startswith("STATUS "):
                lines.append(line)
                if len(lines) == len(expected):
                    return "\n".join(lines)
        raise TimeoutError(f"ERR TIMEOUT: {command}")
