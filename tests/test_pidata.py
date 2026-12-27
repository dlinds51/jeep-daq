"""In-memory HTTP, MJPEG and voltage tests. No network, GPIO, or live data."""
import csv
from email.message import Message
from http.client import HTTPResponse
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image
import pidata
from handoff.code import pidata_camera_bench as bench
from handoff.code import pidata_message_panel as panel


class MemorySocket:
    def __init__(self, data):
        self.data = data
        self.sent = bytearray()

    def makefile(self, *args):
        return BytesIO(self.data)

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        self.sent.extend(data)


def request(server, path, data=None, tag=None, handler=pidata.Handler, extra=""):
    method = "GET" if data is None else "POST"
    body = b"" if data is None else json.dumps(data).encode()
    headers = f"{method} {path} HTTP/1.0\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
    if tag:
        headers += f"If-None-Match: {tag}\r\n"
    connection = MemorySocket((headers + extra + "\r\n").encode() + body)
    with patch.object(pidata.Handler, "log_message"):
        handler(connection, ("127.0.0.1", 1001), server)
    response = HTTPResponse(MemorySocket(connection.sent))
    response.begin()
    return response


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        daq = pidata.voltage.DAQ(True, tmp.name)
        self.addCleanup(daq.close)
        self.server = SimpleNamespace(daq=daq, camera=bench.Camera(pidata.REAR),
                                      panel_url="http://127.0.0.1:8088/", page=pidata.page(True, True))

    def test_routes_and_preview(self):
        html = request(self.server, "/").read()
        self.assertIn(b"Live voltage", html)
        self.assertIn(b"Rear camera", html)
        self.assertEqual(request(self.server, "/panel").getheader("Location"), self.server.panel_url)
        controller = panel.Controller()
        controller.set_message(panel.validate({"message": "PiData"}))
        self.assertFalse(controller.get_state()["hardware"])
        self.assertEqual(Image.open(BytesIO(controller.preview)).size, (32, 16))
        self.assertEqual(pidata.page(False, False), pidata.voltage.HTML)

    def test_record_trigger_with_camera_disconnected(self):
        s = self.server
        self.assertEqual(request(s, "/api/rear.jpg").status, 503)
        config = dict(pidata.voltage.DEFAULT_CONFIG, rate=50)
        self.assertEqual(request(s, "/api/config", config).status, 200)
        self.assertEqual(request(s, "/api/record/start", {}).status, 200)
        trigger = dict(channel=0, edge="above", threshold=0, pre=0, post=0.1)
        self.assertEqual(request(s, "/api/trigger/arm", trigger).status, 200)
        end = time.monotonic() + 3
        while time.monotonic() < end:
            state = json.loads(request(s, "/api/state").read())
            if state["trigger"]["status"] == "complete":
                break
            time.sleep(0.02)
        self.assertEqual(state["trigger"]["status"], "complete")
        self.assertTrue(state["demo"])
        self.assertEqual(len(state["latest"][4]), 4)
        self.assertEqual(request(s, "/api/record/stop", {}).status, 200)
        self.assertEqual(len(json.loads(request(s, "/api/files").read())), 2)
        for path in Path(s.daq.directory).glob("*.csv"):
            self.assertTrue(json.loads(Path(str(path)+".json").read_text())["demo"])
            with path.open() as stream:
                header, *rows = csv.reader(stream)
            self.assertEqual(len(header), 16)
            self.assertEqual(sum(int(row[3]) for row in rows), 1)

    def test_mjpeg_fresh_duplicate_stale(self):
        output = BytesIO()
        Image.new("RGB", (320, 240), "green").save(output, "JPEG")
        jpeg = output.getvalue()
        stream = BytesIO(b"--pic\r\nContent-Length: %d\r\n\r\n" % len(jpeg) + jpeg + b"\r\n--pic--\r\n")
        stream.headers = Message()
        stream.headers["Content-Type"] = "multipart/x-mixed-replace; boundary=pic"
        frame, = bench.iter_jpegs(stream)
        camera = self.server.camera
        camera.latest = (1, frame, time.monotonic())
        camera.status = "LIVE"
        path = "/api/rear.jpg"
        result = request(self.server, path)
        self.assertEqual(result.read(), jpeg)
        self.assertTrue(result.getheader("X-Receive-UTC"))
        self.assertEqual(request(self.server, path, tag=result.getheader("ETag")).status, 304)
        camera.latest = (1, frame, time.monotonic() - 2)
        stale = request(self.server, path)
        self.assertEqual(stale.status, 503)
        self.assertEqual(json.loads(stale.read())["status"], "STALE")
