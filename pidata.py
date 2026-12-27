"""Combined PiData bench dashboard. Run instead of jeep_dashboard.py, never alongside it."""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from pathlib import Path
import secrets
import threading
import time
from urllib.parse import urlsplit

import jeep_dashboard as voltage
from handoff.code.pidata_camera_bench import STALE
from rear_camera import Camera

ROOT = Path(__file__).resolve().parent
LAN = "192.168.50.1"
REAR = "http://192.168.50.101:81/stream"


def page(camera, panel):
    insert = ""
    if panel:
        insert += ('<p><a href="/panel" target="_blank" rel="noopener">'
                   'Open LED message preview ↗</a></p>')
    if camera:
        insert += (ROOT / "rear.html").read_text(encoding="utf-8")
    anchor = '<div class="layout">'
    if anchor not in voltage.HTML:
        raise RuntimeError("Check dashboard layout before inserting PiData controls.")
    return voltage.HTML.replace(anchor, insert + anchor, 1)


class Handler(voltage.Handler):
    def log_message(self, fmt, *args):
        if self.path != "/api/rear.jpg":
            super().log_message(fmt, *args)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            return self.respond(self.server.page, content_type="text/html; charset=utf-8")
        if path == "/panel" and self.server.panel_url:
            return self.respond(b"", 303, "text/plain", {"Location": self.server.panel_url})
        if path == "/api/rear.jpg" and self.server.camera:
            return self.rear_frame(self.server.camera)
        return super().do_GET()

    def rear_frame(self, camera):
        s = camera.snapshot()
        if s["status"] != "LIVE" or not s["latest"]:
            return self.respond({"status": s["status"]}, 503)
        number, jpeg, received = s["latest"]
        age = max(0, time.monotonic() - received)
        if age >= STALE:
            return self.respond({"status": "STALE"}, 503)
        session = getattr(camera, "session_id", id(camera))
        etag = f'"{session}-{number}"'
        if self.headers.get("If-None-Match") == etag:
            return self.respond(b"", 304, "image/jpeg", {"ETag": etag})
        return self.respond(jpeg, content_type="image/jpeg", headers={
            "ETag": etag, "X-Receive-FPS": f'{s["fps"]:.1f}',
            "X-Age-Ms": str(round(age * 1000)),
            "X-Receive-UTC": voltage.utc_text(time.time() - age),
            "X-Reconnects": str(s["reconnects"]),
        })


def preview(stack, bind):
    from handoff.code import pidata_message_panel as panel
    controller = panel.Controller()  # No GPIO or physical display driver.
    password = secrets.token_urlsafe(12) if bind == LAN else None
    server = stack.enter_context(ThreadingHTTPServer(
        (bind, panel.PORT), panel.make_handler(controller, password)))
    controller.thread.start()
    stack.callback(controller.thread.join, 2)
    stack.callback(controller.stop.set)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stack.callback(server.shutdown)
    if password:
        print(f"Preview only. Username pidata, one-session password {password}")
    return f"http://{bind}:{panel.PORT}/"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hardware", action="store_true", help="Use INA260s instead of simulated voltages")
    parser.add_argument("--jeep", action="store_true", help=f"Bind to {LAN} instead of loopback")
    parser.add_argument("--rear", action="store_true", help="Read the Jeep rear camera at .101")
    parser.add_argument("--panel-preview", action="store_true", help="Start the LED preview on 8088")
    args = parser.parse_args()
    if args.rear and not args.jeep:
        parser.error("--rear requires the Jeep LAN (--jeep)")
    bind = LAN if args.jeep else "127.0.0.1"
    directory = ROOT / ("daq_data" if args.hardware else "daq_demo_data")
    with ExitStack() as stack:
        # Bind before starting acquisition so a missing AP or busy port fails early.
        server = stack.enter_context(ThreadingHTTPServer((bind, 8080), Handler))
        server.page = page(args.rear, args.panel_preview)
        server.panel_url = preview(stack, bind) if args.panel_preview else None
        server.daq = voltage.DAQ(not args.hardware, directory)
        stack.callback(server.daq.close)
        server.camera = Camera(REAR) if args.rear else None
        if server.camera:
            server.camera.thread.start()
            stack.callback(server.camera.thread.join, 4)
            stack.callback(server.camera.stop.set)
        mode = "INA260" if args.hardware else "SIMULATED voltages"
        print(f"PiData · {mode} · http://{bind}:8080/ · trusted clients only · Ctrl+C to stop", flush=True)
        server.serve_forever(poll_interval=0.25)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("PiData stopped.")
    except (RuntimeError, OSError) as exc:
        raise SystemExit(str(exc))
