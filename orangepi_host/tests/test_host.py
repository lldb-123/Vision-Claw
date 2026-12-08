from collections import deque
import json
import re
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from controller import Controller
from firmware_protocol import AxisState, TrayState, parse_status
from server import HostServer
from sorting_engine import tray_delta


AXES = "\r\n".join([
    "STATUS X pos_steps=800 pos_mm=10.00 target=1600 state=1 enabled=1 homed=1 min=0 max=0",
    "STATUS Y pos_steps=1480 pos_mm=18.50 target=1480 state=0 enabled=1 homed=1 min=0 max=0",
    "STATUS Z pulse_us=1690 target_us=2500 enabled=1 busy=1 estop=0 feedback=NONE",
])
TRAY = "STATUS TRAY state=1 dir=2 speed=25 pulse_us=1357 remaining_ms=340 feedback=OPEN_LOOP"


class ProtocolTest(unittest.TestCase):
    def test_local_firmware_status(self):
        sections = parse_status(AXES, ("X", "Y", "Z"))
        self.assertEqual(sections["X"]["state"], AxisState.MOVING)
        self.assertEqual(sections["Y"]["pos_mm"], 18.5)
        self.assertEqual(sections["Z"]["busy"], 1)
        tray = parse_status(TRAY, ("TRAY",))["TRAY"]
        self.assertEqual(tray["direction"], 2)
        self.assertEqual(tray["state"], TrayState.RUNNING)

    def test_status_rejects_missing_and_malformed_sections(self):
        for sample in (AXES.splitlines()[0], AXES.replace("state=1", "state=27"),
                       AXES.replace("pos_mm=10.00", "pos_mm=nan"), AXES + "\r\nSTATUS END"):
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                parse_status(sample, ("X", "Y", "Z"))

    def test_serial_reads_current_firmware_queries_and_preserves_acceptance_only(self):
        responses = {b"STATUS\r\n": AXES, b"TRAY STATUS\r\n": TRAY, b"HOME ALL\r\n": "ACK"}
        received = deque()
        sent = []
        port = Mock()

        def write(command):
            sent.append(command)
            received.extend((line + "\r\n").encode() for line in responses[command].splitlines())

        port.write.side_effect = write
        port.read_until.side_effect = lambda *_args, **_kwargs: received.popleft()
        with patch("controller.serial") as driver:
            driver.Serial.return_value = port
            controller = Controller(autostart=False)
            self.addCleanup(controller.close)
            controller.pump()
            self.assertEqual(sent, [b"STATUS\r\n", b"TRAY STATUS\r\n"])
            self.assertTrue(controller.snapshot()["connected"])
            self.assertEqual(controller.snapshot()["tray"]["state"], TrayState.RUNNING)
            ticket = controller.enqueue("HOME ALL")
            controller.pump()
            self.assertEqual(controller.command_status(ticket)["transitions"], ["QUEUED", "ACCEPTED"])
            self.assertEqual(sent[-1], b"HOME ALL\r\n")


class SimClockTestCase(unittest.TestCase):
    def create_controller(self, demo="single"):
        self.now = 100.0
        return Controller(simulation=True, demo=demo, autostart=False, clock=lambda: self.now)

    def advance(self, host, seconds):
        self.now += seconds
        host.pump()

    def until(self, host, predicate, *, acknowledge=False, ticks=10000):
        for _ in range(ticks):
            self.advance(host, 0.05)
            state = host.display_snapshot()
            if predicate(state):
                return state
            if state["awaiting_display"] and acknowledge:
                host.acknowledge_display(state["round_id"], state["result"]["sequence"])
        self.fail(f"stage did not arrive: {host.display_snapshot()}")


class SimulationTest(SimClockTestCase):
    def test_home_xyz_and_status_distinguish_queue_accept_and_completion(self):
        host = self.create_controller()
        home = host.enqueue("HOME ALL")
        self.assertEqual(host.command_status(home)["phase"], "QUEUED")
        host.pump()
        self.assertEqual(host.command_status(home)["phase"], "ACCEPTED")
        self.assertEqual(host.snapshot()["axes"]["Y"]["state"], AxisState.HOMING)
        self.advance(host, 0.3)
        self.assertEqual(host.command_status(home)["transitions"], ["QUEUED", "ACCEPTED", "COMPLETED"])
        move = host.enqueue("GOTO_XYZ 14 22 2500 35 500")
        host.pump()
        self.assertEqual(host.snapshot()["z"]["busy"], 1)
        self.advance(host, 1)
        state = host.snapshot()
        self.assertEqual((state["axes"]["X"]["pos_mm"], state["axes"]["Y"]["pos_mm"]), (14, 22))
        self.assertEqual(state["z"]["pulse_us"], 2500)
        self.assertEqual(host.command_status(move)["phase"], "COMPLETED")
        status = host.enqueue("TRAY STATUS")
        host.pump()
        self.assertIn("STATUS TRAY", host.command_status(status)["reply"])

    def test_stop_cancels_queued_commands_interrupts_motion_and_estop_latches(self):
        host = self.create_controller()
        servo = host.enqueue("SERVO Z 500 800")
        host.pump()
        queued_servo = host.enqueue("SERVO Z 2000 800")
        host.pump()
        tray = host.enqueue("TRAY CW 25 1000")
        host.pump()
        self.assertGreater(host.snapshot()["tray"]["remaining_ms"], 0)
        queued_tray = host.enqueue("TRAY CW 25 1000")
        host.enqueue("STOP ALL")
        self.advance(host, 0.25)
        self.assertEqual(host.command_status(queued_tray)["phase"], "CANCELLED")
        self.assertEqual(host.command_status(tray)["phase"], "INTERRUPTED")
        self.assertEqual(host.command_status(servo)["phase"], "INTERRUPTED")
        self.assertEqual(host.command_status(queued_servo)["phase"], "INTERRUPTED")
        pulse = host.snapshot()["z"]["pulse_us"]
        self.advance(host, 1)
        self.assertEqual(host.snapshot()["z"]["pulse_us"], pulse)
        host.enqueue("ESTOP")
        host.enqueue("STOP ALL")
        host.pump()
        self.assertEqual(host.snapshot()["tray"]["state"], TrayState.ESTOP)
        host.pump()
        rejected = host.enqueue("HOME ALL")
        host.pump()
        self.assertEqual(host.command_status(rejected)["reply"], "ERR ESTOP_ACTIVE")
        host.enqueue("CLEAR")
        host.pump()
        self.assertEqual(host.snapshot()["z"]["estop"], 0)

    def test_malformed_commands_and_injected_rejection(self):
        host = self.create_controller()
        for command in ("TRAY CCW 101 500", "SERVO Z xx 500", "GOTO_XYZ 5 7 2500 nan", "NONEXISTENT"):
            with self.subTest(command=command):
                ticket = host.enqueue(command)
                host.pump()
                self.assertEqual(host.command_status(ticket)["phase"], "REJECTED")
        host.sim.inject("HOME ALL", "reject")
        ticket = host.enqueue("HOME ALL")
        host.pump()
        self.assertEqual(host.command_status(ticket)["reply"], "ERR INJECTED")

    def test_single_round_waits_for_matching_receipt_and_is_idempotent(self):
        host = self.create_controller()
        started = host.start_demo()
        with self.assertRaises(RuntimeError):
            host.start_demo()
        self.assertFalse(host.round.drop_edge(started["round_id"], 1, "early", self.now))
        state = self.until(host, lambda state: state["awaiting_display"])
        result = state["result"]
        self.assertEqual((state["total"], result["sequence"], result["bin"]), (1, 1, 1))
        stages = [entry["event"] for entry in host.round.trace]
        self.assertLess(stages.index("TRAY_SETTLE"), stages.index("Z_DOWN"))
        self.assertLess(stages.index("DROP_EDGE"), stages.index("DISPLAY_ACK"))
        self.assertFalse(host.acknowledge_display("old_round", 1))
        self.assertFalse(host.acknowledge_display(result["round_id"], 2))
        self.assertTrue(host.acknowledge_display(result["round_id"], 1))
        self.assertFalse(host.acknowledge_display(result["round_id"], 1))
        self.assertFalse(host.round.drop_edge(result["round_id"], 1, "late", self.now))
        host.pump()
        self.assertEqual(host.display_snapshot()["state"], "FINISHED")
        self.assertEqual(host.display_snapshot()["total"], 1)

    def test_retransmitted_drop_event_does_not_count_twice(self):
        host = self.create_controller()
        host.round.vision.outcome = "missing_edge"
        host.start_demo()
        state = self.until(host, lambda state: state["state"] == "PUSHING")
        self.assertTrue(host.round.drop_edge(state["round_id"], 1, "event-1", self.now))
        self.assertFalse(host.round.drop_edge(state["round_id"], 1, "event-1", self.now))
        self.assertEqual(self.until(host, lambda state: state["awaiting_display"])["total"], 1)

    def test_multi_item_round_maintains_six_stable_bins(self):
        host = self.create_controller("full")
        host.start_demo()
        state = self.until(host, lambda state: not host.round.running, acknowledge=True)
        self.assertEqual(state["state"], "FINISHED")
        self.assertEqual(state["total"], 18)
        self.assertEqual([item["count"] for item in state["bins"]], [3] * 6)
        self.assertLess(state["elapsed_s"], 180)
        self.assertEqual(tray_delta(1, 4), 3)
        self.assertEqual(tray_delta(1, 6), -1)

    def test_failed_vision_and_inconclusive_drop_do_not_increment(self):
        cases = {"missing_edge": "DROP_UNCERTAIN", "duplicate_drop": "DROP_UNCERTAIN",
                 "target_present": "DROP_UNCERTAIN", "no_drop": "NO_DROP",
                 "vision_error": "VISION_ERROR", "verify_error": "VISION_ERROR"}
        for scenario, reason in cases.items():
            with self.subTest(scenario=scenario):
                host = self.create_controller()
                host.round.vision.outcome = scenario
                host.start_demo()
                state = self.until(host, lambda state: not host.round.running)
                self.assertEqual(state["reason"], reason)
                self.assertEqual(state["total"], 0)
                self.assertIsNone(state["result"])

    def test_no_reply_and_interruption_never_reissue_tray_command(self):
        command = "TRAY CW 25 500"
        for fault, reason in (("ack_timeout", "ACTION_TIMED_OUT"), ("interrupt", "ACTION_INTERRUPTED"),
                              ("hang", "ACTION_TIMEOUT")):
            with self.subTest(fault=fault):
                host = self.create_controller()
                host.sim.inject(command, fault)
                host.start_demo()
                state = self.until(host, lambda state: not host.round.running)
                self.assertTrue(state["reason"].startswith(reason))
                self.assertIsNone(state["current_bin"])
                self.assertEqual(state["total"], 0)
                self.assertEqual(host.snapshot()["tray"]["state"], TrayState.IDLE)
                self.assertEqual(sum(record.command == command for record in host.commands.values()), 1)

    def test_display_timeout_retains_result_and_does_not_start_next_item(self):
        host = self.create_controller("full")
        host.start_demo()
        state = self.until(host, lambda state: state["awaiting_display"])
        last = state["result"]
        state = self.until(host, lambda state: not host.round.running)
        self.assertEqual(state["state"], "DISPLAY_ERROR")
        self.assertEqual(state["display_attempt"], 2)
        self.assertEqual(state["result"], last)
        self.assertEqual(state["total"], 1)
        self.assertFalse(host.acknowledge_display(last["round_id"], last["sequence"]))

    def test_deadline_and_estop_prohibit_new_motion(self):
        host = self.create_controller()
        host.start_demo()
        self.until(host, lambda state: state["state"] == "POSITIONING")
        with self.assertRaises(RuntimeError):
            host.enqueue("MOVE_MM X 10 5")
        before = len(host.commands)
        self.advance(host, 180)
        self.assertEqual(host.display_snapshot()["state"], "DEADLINE")
        self.assertEqual([r.command for r in list(host.commands.values())[before:]], ["STOP ALL"])
        self.advance(host, 1)
        self.assertFalse(host.sim.active)
        host = self.create_controller()
        host.start_demo()
        self.until(host, lambda state: state["state"] == "POSITIONING")
        host.enqueue("ESTOP")
        host.pump()
        self.assertEqual(host.display_snapshot()["state"], "ESTOP")
        self.assertIsNone(host.display_snapshot()["current_bin"])
        self.assertEqual(host.display_snapshot()["total"], 0)


class HttpTest(SimClockTestCase):
    def test_display_stream_and_receipt_http_routes(self):
        host = self.create_controller()
        with HostServer(("127.0.0.1", 0), host) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"

            def post(path, data):
                request = Request(base + path, json.dumps(data).encode(), headers={"Content-Type": "application/json"})
                return urlopen(request, timeout=2)

            try:
                with urlopen(base + "/display", timeout=2) as response:
                    html = response.read().decode()
                    token = re.search(r"token:'([\w-]+)'", html)[1]
                with post("/api/simulation/start", {}) as response:
                    self.assertEqual(response.status, 200)
                state = self.until(host, lambda state: state["awaiting_display"])
                with urlopen(base + "/api/display/events", timeout=2) as response:
                    event = json.loads(response.readline().decode().removeprefix("data: "))
                    self.assertEqual(event["result"], state["result"])
                with urlopen(base + event["result"]["image"], timeout=2) as response:
                    self.assertEqual(response.headers.get_content_type(), "image/png")
                receipt = dict(round_id=state["round_id"], sequence=1, token="wrong")
                with self.assertRaises(HTTPError) as exc:
                    post("/api/display/ack", receipt)
                self.assertEqual(exc.exception.code, 403)
                receipt["token"] = token
                with post("/api/display/ack", receipt) as response:
                    self.assertEqual(json.load(response), {"accepted": True})
                with self.assertRaises(HTTPError) as exc:
                    post("/api/display/ack", receipt)
                self.assertEqual(exc.exception.code, 409)
            finally:
                server.shutdown()
                thread.join()
