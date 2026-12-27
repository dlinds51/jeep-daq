from email.message import Message
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
import json

import pidata
from rear_camera import Camera, PRESET


class CameraTests(TestCase):
    def setUp(self):
        self.cam = Camera(pidata.REAR)
        self.device = dict(framesize=6, quality=10, brightness=1)
        self.requests = []

        def control(path):
            self.requests.append(path)
            if path == "/status":
                return json.dumps(self.device).encode()
            key, value = path.split("var=")[1].split("&val=")
            self.device[key] = int(value)
            return b""

        self.cam.control = control

    def test_after_power_loss(self):
        self.cam.configure()
        self.assertEqual(self.requests, ["/status", "/control?var=quality&val=15",
                                         "/control?var=framesize&val=13", "/status"])
        self.assertEqual(self.device, dict(PRESET, brightness=1))
        self.requests.clear()
        self.cam.configure()
        self.assertEqual(self.requests, ["/status"])

    def test_partial_reset(self):
        self.device["framesize"] = 13
        self.cam.configure()
        self.assertEqual(self.requests, ["/status", "/control?var=quality&val=15", "/status"])

    def test_reconnect_after_reset(self):
        attempts = []
        def receive():
            attempts.append(self.device.copy())
            if len(attempts) == 1:
                self.device.update(framesize=6, quality=10)
                raise EOFError("Power loss")
            self.cam.stop.set()
        with patch.object(self.cam, "receive", receive), patch.object(self.cam.stop, "wait"):
            self.cam.run()
        self.assertEqual(attempts, [dict(PRESET, brightness=1)] * 2)
        self.assertEqual(self.cam.reconnects, 1)

    def test_bad_readback_prevents_wrong_stream(self):
        self.cam.control = lambda path: json.dumps(self.device)
        with patch.object(self.cam, "receive") as receive, patch.object(
                self.cam.stop, "wait", side_effect=lambda _: self.cam.stop.set()):
            self.cam.run()
        self.assertEqual(self.cam.snapshot()["status"], "RETRYING HD")
        receive.assert_not_called()

    def test_real_parser_and_stream_port(self):
        body = BytesIO(b"--cam\r\nContent-Length: 4\r\n\r\n\xff\xd8\xff\xd9\r\n--cam--\r\n")
        body.status = 200
        body.headers = Message()
        body.headers["Content-Type"] = "multipart/x-mixed-replace; boundary=cam"
        with patch("rear_camera.HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = body
            with self.assertRaises(EOFError):
                self.cam.receive()
            conn.assert_called_once_with("192.168.50.101", 81, timeout=3)
            conn.return_value.request.assert_called_once_with("GET", "/stream")
        self.assertEqual(self.cam.snapshot()["total"], 1)

    def test_stop_during_setup(self):
        def during_status(path):
            self.requests.append(path)
            self.cam.stop.set()
            return json.dumps(self.device)
        self.cam.control = during_status
        with patch.object(self.cam, "receive") as receive:
            self.cam.run()
        self.assertEqual(self.requests, ["/status"])
        receive.assert_not_called()

    def test_camera_offline_then_boots(self):
        actual_settings = self.cam.settings
        def after_boot():
            if not self.requests:
                self.requests.append("camera offline")
                raise TimeoutError("Camera booting")
            return actual_settings()
        with patch.object(self.cam, "settings", after_boot), patch.object(
                self.cam, "receive", self.cam.stop.set), patch.object(self.cam.stop, "wait") as retry:
            self.cam.run()
        retry.assert_called_once_with(1)
        self.assertEqual(self.device, dict(PRESET, brightness=1))
        self.assertEqual(self.cam.reconnects, 1)
