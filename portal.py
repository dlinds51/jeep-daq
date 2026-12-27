"""PiData's local control page. No devices are opened until a user starts them."""
import json
import subprocess
import threading
import time
from types import SimpleNamespace
from http.server import ThreadingHTTPServer
from urllib.parse import urlsplit

import pidata
from pidata import voltage

HOME = pidata.ROOT / "home.html"
ORIGIN = f"http://{pidata.LAN}:8080"


def hardware():
    busy = subprocess.run(["/usr/bin/fuser", "-s", "/dev/i2c-1"], timeout=3)
    if busy.returncode == 0:
        raise RuntimeError("Another process is using I²C. Stop that logger first.")
    return voltage.DAQ(False, pidata.ROOT / "daq_data")


class Modules:
    def __init__(self):
        self.lock = threading.RLock()
        self.daq = self.camera = None

    def status(self):
        with self.lock:
            daq, camera = self.daq, self.camera
            result = dict(sensors=bool(daq), video=bool(camera))
            if daq:
                with daq.lock:
                    result.update(recording=bool(daq.record), trigger=daq.trigger["status"],
                                  channels=sum(v is not None for v in daq.latest[4]) if daq.latest else 0,
                                  rate=daq.config["rate"])
            if camera:
                s = camera.snapshot()
                result.update(stream=s["status"], fps=round(s["fps"], 1))
            return result

    def set_enabled(self, name, enabled, shutdown=False):
        with self.lock:
            if name == "sensors":
                if enabled and not self.daq:
                    self.daq = hardware()
                elif not enabled and self.daq:
                    daq = self.daq
                    with daq.lock:
                        if not shutdown and (daq.record or daq.trigger["status"] in ("armed", "capturing")):
                            raise RuntimeError("Stop recording and disarm the trigger on the dashboard first.")
                    daq.close()
                    if daq.thread.is_alive():
                        raise RuntimeError("Still stopping acquisition. Try again in a moment.")
                    if not daq.source.demo:
                        daq.source.i2c.deinit()
                    self.daq = None
            elif name == "video":
                if enabled and not self.camera:
                    camera = pidata.Camera(pidata.REAR)
                    camera.session_id = str(time.time_ns())
                    camera.thread.start()
                    self.camera = camera
                elif not enabled and self.camera:
                    self.camera.stop.set()
                    self.camera = None
            else:
                raise ValueError("Unknown module")


NAV = '<a href="/" style="color:#88dfc1;display:inline-block;margin:0 0 18px;font-weight:600">← PiData home</a>'


def view(video_only, camera_on):
    html = pidata.page(camera_on, False)
    if video_only:
        head = html.split('<main class="shell">', 1)[0]
        return (head.replace("Voltage DAQ", "Rear camera") + '<main class="shell">' + NAV +
                (pidata.ROOT / "rear.html").read_text() + '</main></body></html>')
    return html.replace('<main class="shell">', '<main class="shell">' + NAV, 1)


class Handler(pidata.Handler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, fmt, *args):
        if self.path != "/api/modules":
            super().log_message(fmt, *args)

    def html(self, body):
        self.respond(body, content_type="text/html; charset=utf-8",
                     headers={"X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"})

    def do_GET(self):
        path = urlsplit(self.path).path
        modules = self.server.modules
        if path == "/":
            return self.html(HOME.read_text())
        if path == "/api/modules":
            return self.respond(modules.status())
        with modules.lock:
            daq, camera = modules.daq, modules.camera
        if path in ("/dashboard", "/video"):
            if not (camera if path == "/video" else daq):
                return self.respond(b"", 303, "text/plain", {"Location": "/"})
            return self.html(view(path == "/video", bool(camera)))
        if path == "/api/rear.jpg":
            if not camera:
                return self.respond({"status": "Video off"}, 503)
            return self.rear_frame(camera)
        if not daq:
            return self.respond({"error": "Start sensors from PiData home."}, 409)
        # Keep this request on the same DAQ even if another browser stops it.
        self._daq_request(daq, voltage.Handler.do_GET)

    def _daq_request(self, daq, route):
        original = self.server
        try:
            self.server = SimpleNamespace(daq=daq)
            return route(self)
        finally:
            self.server = original

    def do_POST(self):
        modules = self.server.modules
        if self.headers.get("Host") != ORIGIN[7:] or self.headers.get("Origin", ORIGIN) != ORIGIN:
            self.close_connection = True
            return self.respond({"error": "Use the PiData LAN address."}, 403)
        if urlsplit(self.path).path == "/api/modules":
            self.close_connection = True
            try:
                n = int(self.headers.get("Content-Length", 0))
                if not (0 < n <= 256 and self.headers.get_content_type() == "application/json"
                        and self.headers.get("X-PiData-Request") == "1"):
                    raise ValueError("Expected a PiData control request.")
                data = json.loads(self.rfile.read(n))
                if not isinstance(data, dict) or type(data.get("enabled")) is not bool:
                    raise ValueError("Choose start or stop.")
                modules.set_enabled(data.get("name"), data["enabled"])
                return self.respond(modules.status())
            except ValueError as exc:
                return self.respond({"error": str(exc)}, 400)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                return self.respond({"error": str(exc)}, 409)
        with modules.lock:
            if not modules.daq:
                self.close_connection = True
                return self.respond({"error": "Sensors are off."}, 409)
            return self._daq_request(modules.daq, voltage.Handler.do_POST)


def main():
    modules = Modules()
    with ThreadingHTTPServer((pidata.LAN, 8080), Handler) as server:
        server.modules = modules
        try:
            server.serve_forever(poll_interval=0.25)
        except KeyboardInterrupt:
            pass
        finally:
            modules.set_enabled("video", False, shutdown=True)
            modules.set_enabled("sensors", False, shutdown=True)


if __name__ == "__main__":
    main()
