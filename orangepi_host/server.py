#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
from controller import Controller

HTML = r'''<!doctype html><html lang="zh-CN"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VisionClaw 上位控制</title><style>
:root{font-family:Arial,sans-serif;color:#e8eef7;background:#101722}body{margin:0;padding:16px;max-width:1100px;margin:auto}h1{font-size:24px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(290px,1fr));gap:12px}.card{background:#1b2635;border:1px solid #304157;border-radius:12px;padding:14px}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}button,input{font-size:18px;padding:10px;border-radius:8px;border:1px solid #50637b;background:#243449;color:#fff}button{cursor:pointer}button.danger{background:#a52b2b}.value{font-family:monospace;color:#a9e6bd}.muted{color:#9cadc2;font-size:13px}#log{white-space:pre-wrap;max-height:140px;overflow:auto;font-family:monospace;font-size:12px}</style>
<body><h1>VisionClaw 上位控制</h1><div class="card"><div id="conn">连接中</div><div class="muted">Z 轴为无位置反馈，托盘为开环控制</div></div><div class="grid"><div class="card"><h2>X 轴</h2><div id="x"></div><div class="row"><button onclick="cmd('ENABLE X')">使能</button><button onclick="cmd('HOME X')">回零</button><button onclick="move('X',-10)">← 10mm</button><button onclick="move('X',10)">10mm →</button></div></div><div class="card"><h2>Y 轴</h2><div id="y"></div><div class="row"><button onclick="cmd('ENABLE Y')">使能</button><button onclick="cmd('HOME Y')">回零</button><button onclick="move('Y',-10)">← 10mm</button><button onclick="move('Y',10)">10mm →</button></div></div><div class="card"><h2>Z 舵机</h2><div id="z"></div><div class="row"><button onclick="cmd('Z UP')">上升</button><button onclick="cmd('Z DOWN')">下降</button><button onclick="cmd('STOP Z')">停止</button><input id="pulse" type="number" value="1500" min="500" max="2500"><button onclick="cmd('SERVO Z '+document.querySelector('#pulse').value+' 700')">设置脉宽</button></div></div><div class="card"><h2>底部托盘</h2><div id="tray"></div><div class="row"><button onclick="cmd('TRAY CCW 20 1000')">逆时针</button><button onclick="cmd('TRAY CW 20 1000')">顺时针</button><button onclick="cmd('TRAY STOP')">停止</button></div></div></div><div class="card"><div class="row"><button class="danger" onclick="cmd('ESTOP')">急停</button><button onclick="cmd('CLEAR')">清除急停</button><button onclick="cmd('STATUS')">刷新状态</button></div><div id="log"></div></div><script>
async function api(path,body){let r=await fetch(path,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body||{})});let j=await r.json();log(j);return j}function cmd(command){return api('/api/command',{command})}function move(a,v){return cmd('MOVE_MM '+a+' '+v+' 5')}function log(v){let e=document.querySelector('#log');e.textContent=(new Date().toLocaleTimeString())+' '+JSON.stringify(v)+'\n'+e.textContent}function render(s){document.querySelector('#conn').textContent=(s.connected?'已连接':'未连接')+(s.simulation?' · 模拟模式':''); for(let a of ['x','y']){let d=s.axes[a.toUpperCase()];document.querySelector('#'+a).innerHTML=`位置 <b class=value>${d.pos_mm} mm</b> · 目标 ${d.target} · 状态 ${d.state}<br>使能 ${d.enabled?'是':'否'} · 已回零 ${d.homed?'是':'否'}`}document.querySelector('#z').innerHTML=`当前 ${s.z.pulse_us} μs · 目标 ${s.z.target_us} μs · 忙 ${s.z.busy?'是':'否'}`;document.querySelector('#tray').innerHTML=`状态 ${s.tray.state} · 速度 ${s.tray.speed} · 剩余 ${s.tray.remaining_ms} ms`}async function poll(){try{let s=await (await fetch('/api/state')).json();render(s)}catch(e){}}setInterval(poll,1000);poll();
</script></body></html>'''

STATIC = Path(__file__).with_name("static")
DEMO_PANEL = '''<div class="card"><h2>分拣模拟</h2><div class="row">
<button onclick="startDemo()">开始模拟并打开比赛显示</button>
<a href="/display" target="visionclaw-display" style="color:#a9e6bd">查看比赛显示</a></div>
<script>function startDemo(){window.open('/display','visionclaw-display');api('/api/simulation/start')}</script></div>'''
IMAGE_NAMES = {f"{name}.png" for name in ("red", "blue", "navyblue", "black", "white")}


class HostServer(ThreadingHTTPServer):
    def __init__(self, address, controller):
        super().__init__(address, Handler)
        self.controller = controller
        self.closing = threading.Event()
        self.display_token = secrets.token_urlsafe(32)

    def server_close(self):
        self.closing.set()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def _send(self, raw, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, data, status=200):
        self._send(json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8", status)

    def _local_display(self):
        port = self.server.server_port
        host = self.headers.get("Host")
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            hosts.update(("127.0.0.1", "localhost"))
        return self.client_address[0] == "127.0.0.1" and host in hosts

    def do_GET(self):
        path = urlparse(self.path).path
        controller = self.server.controller
        if path == "/":
            page = HTML
            if controller.round and self._local_display():
                page = page.replace('<div class="grid">', DEMO_PANEL + '<div class="grid">', 1)
            self._send(page.encode(), "text/html; charset=utf-8")
        elif path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        elif path == "/api/state":
            self._json(controller.snapshot())
        elif path.startswith("/api/commands/"):
            ticket = path.removeprefix("/api/commands/")
            command = controller.command_status(int(ticket)) if ticket.isascii() and ticket.isdecimal() and len(ticket) <= 15 else None
            self._json(command or {"error": "command not found"}, 200 if command else 404)
        elif controller.round and self._local_display():
            if path == "/display":
                page = (STATIC / "display.html").read_text(encoding="utf-8")
                self._send(page.replace("__DISPLAY_TOKEN__", self.server.display_token).encode(), "text/html; charset=utf-8")
            elif path == "/api/display/events":
                self._display_events()
            elif path.startswith("/demo-images/") and path.removeprefix("/demo-images/") in IMAGE_NAMES:
                image = STATIC / "demo-images" / path.removeprefix("/demo-images/")
                self._send(image.read_bytes(), "image/png")
            else:
                self._json({"error": "not found"}, 404)
        else:
            self._json({"error": "not found"}, 404)

    def _display_events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        previous = None
        heartbeat = 0
        try:
            while not self.server.closing.is_set():
                state = self.server.controller.display_snapshot()
                state["elapsed_s"] = int(state["elapsed_s"])
                if state != previous:
                    self.wfile.write(f"data: {json.dumps(state, ensure_ascii=False)}\n\n".encode())
                    previous = state
                    heartbeat = 0
                elif heartbeat >= 50:
                    self.wfile.write(b": heartbeat\n\n")
                    heartbeat = 0
                heartbeat += 1
                self.server.closing.wait(0.2)
        except OSError:
            pass

    def _request_json(self):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("expected application/json")
        size = int(self.headers.get("Content-Length", "0"))
        if not 1 <= size <= 4096:
            raise ValueError("invalid request body size")
        body = json.loads(self.rfile.read(size))
        if not isinstance(body, dict):
            raise ValueError("expected JSON object")
        return body

    def do_POST(self):
        path = urlparse(self.path).path
        controller = self.server.controller
        if path not in {"/api/command", "/api/simulation/start", "/api/display/ack"}:
            self._json({"error": "not found"}, 404)
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{self.headers.get('Host')}":
            self._json({"error": "invalid origin"}, 403)
            return
        if path != "/api/command" and (not controller.round or not self._local_display()):
            self._json({"error": "not found"}, 404)
            return
        try:
            body = self._request_json()
            if path == "/api/command":
                ticket = controller.enqueue(body["command"])
                self._json({"result": "QUEUED", "command": body["command"], "ticket": ticket})
            elif path == "/api/simulation/start":
                self._json(controller.start_demo())
            else:
                self._ack_display(body)
        except RuntimeError as exc:
            self._json({"error": str(exc)}, 409)
        except (KeyError, ValueError, TimeoutError) as exc:
            self._json({"error": str(exc)}, 400)

    def _ack_display(self, body):
        round_id, sequence, token = body["round_id"], body["sequence"], body["token"]
        if not isinstance(token, str) or not token.isascii() or not secrets.compare_digest(token, self.server.display_token):
            self._json({"error": "invalid display token"}, 403)
            return
        if not isinstance(round_id, str) or type(sequence) is not int:
            raise ValueError("invalid display receipt")
        accepted = self.server.controller.acknowledge_display(round_id, sequence)
        self._json({"accepted": accepted}, 200 if accepted else 409)

    def log_message(self, *_):
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--device", default=os.getenv("VISIONCLAW_SERIAL", "/dev/ttyS3"))
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.getenv("VISIONCLAW_PORT", "8080")))
    parser.add_argument("--simulation", action="store_true")
    parser.add_argument("--demo", choices=("single", "full"), default="single")
    args = parser.parse_args()
    if not args.simulation and args.demo != "single":
        parser.error("--demo 需要 --simulation")
    try:
        controller = Controller(args.device, simulation=args.simulation, demo=args.demo)
    except RuntimeError as exc:
        parser.error(str(exc))
    try:
        with HostServer((args.bind, args.port), controller) as server:
            print(f"VisionClaw host listening on http://{args.bind}:{server.server_port}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        controller.close()


if __name__ == "__main__":
    main()
