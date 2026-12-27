"""Apply the tested ESP32-CAM HD preset before opening each MJPEG stream."""
from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import time
from urllib.parse import urlsplit

from handoff.code.pidata_camera_bench import Camera as BenchCamera, iter_jpegs

# CameraWebServer's menu on this board maps 13 to 1280 x 720.
# Set compression first to avoid a burst of larger HD frames during a reset.
PRESET = {"quality": 15, "framesize": 13}


class Camera(BenchCamera):
    def __init__(self, url):
        super().__init__(url)
        self.endpoint = urlsplit(url)

    def control(self, path):
        with closing(HTTPConnection(self.endpoint.hostname, 80, timeout=2)) as conn:
            conn.request("GET", path)
            with conn.getresponse() as response:
                if response.status != 200:
                    raise OSError(f"Camera control returned HTTP {response.status}")
                return response.read(16384)

    def settings(self):
        values = json.loads(self.control("/status"))
        if not isinstance(values, dict) or not PRESET.keys() <= values.keys():
            raise ValueError("Camera did not report JPEG quality and frame size")
        return {key: values[key] for key in PRESET}

    def configure(self):
        current = self.settings()
        if current == PRESET:
            return
        for key, value in PRESET.items():
            if self.stop.is_set():
                return
            if current[key] != value:
                self.control(f"/control?var={key}&val={value}")
        if not self.stop.is_set() and self.settings() != PRESET:
            raise ValueError("Camera did not confirm HD and JPEG 15")

    def receive(self):
        with closing(HTTPConnection(self.endpoint.hostname, self.endpoint.port, timeout=3)) as conn:
            conn.request("GET", self.endpoint.path)
            with conn.getresponse() as stream:
                if stream.status != 200:
                    raise OSError(f"Stream returned HTTP {stream.status}")
                for jpeg in iter_jpegs(stream):
                    if self.stop.is_set():
                        return
                    now = time.monotonic()
                    with self.lock:
                        if self.started is None:
                            self.started = now
                        self.total += 1
                        self.latest = self.total, jpeg, now
                        self.samples.append((now, len(jpeg)))
                        self.trim(now)
                        self.status = "LIVE"
                raise EOFError("Camera stream ended")

    def run(self):
        # This is the existing reader thread. No camera I/O takes the DAQ lock.
        while not self.stop.is_set():
            with self.lock:
                self.status = "SETTING HD"
            try:
                self.configure()
                if self.stop.is_set():
                    return
                with self.lock:
                    self.status = "CONNECTING"
                self.receive()
            except (HTTPException, OSError, EOFError, ValueError) as error:
                if self.stop.is_set():
                    return
                with self.lock:
                    self.latest = self.started = None
                    self.samples.clear()
                    self.reconnects += 1
                    self.status = "RETRYING HD" if self.status == "SETTING HD" else "RECONNECTING"
                if self.reconnects == 1 or self.reconnects % 30 == 0:
                    print(f"Rear camera retry {self.reconnects}: {error}", flush=True)
                self.stop.wait(1)
