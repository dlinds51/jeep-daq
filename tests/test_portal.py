import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import portal
from test_pidata import request


class HomeTests(unittest.TestCase):
    def setUp(self):
        self.modules = portal.Modules()
        self.server = SimpleNamespace(modules=self.modules)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(self.modules.set_enabled, "sensors", False, shutdown=True)
        self.addCleanup(self.modules.set_enabled, "video", False, shutdown=True)
        self.factory = self.enterContext(patch("portal.hardware",
                                      side_effect=lambda: portal.voltage.DAQ(True, tmp.name)))

    def http(self, path, body=None, origin=portal.ORIGIN):
        headers = f"Host: 192.168.50.1:8080\r\nOrigin: {origin}\r\nX-PiData-Request: 1\r\n"
        return request(self.server, path, body, handler=portal.Handler, extra=headers)

    def control(self, name, enabled):
        return self.http("/api/modules", dict(name=name, enabled=enabled))

    def test_idle_and_origin(self):
        self.assertIn(b"Jeep controls", self.http("/").read())
        for path in ("/dashboard", "/video"):
            self.assertEqual(self.http(path).status, 303)
        self.assertEqual(self.http("/api/modules", dict(name="sensors", enabled=True), "https://example.org").status, 403)
        self.assertEqual(self.control("sensors", "false").status, 400)
        self.assertFalse(self.factory.called)
        self.assertEqual(json.loads(self.http("/api/modules").read()), dict(sensors=False, video=False))

    def test_recording_and_trigger_cannot_be_interrupted(self):
        self.assertEqual(self.control("sensors", True).status, 200)
        self.assertEqual(self.control("sensors", True).status, 200)
        self.factory.assert_called_once()
        self.assertIn(b"PiData home", self.http("/dashboard").read())
        self.assertEqual(self.http("/api/state").status, 200)
        self.assertEqual(self.http("/api/record/start", {}).status, 200)
        self.assertEqual(self.control("sensors", False).status, 409)
        self.assertEqual(self.http("/api/record/stop", {}).status, 200)
        trigger = dict(channel=0, threshold=-10, edge="below", pre=2, post=2)
        self.assertEqual(self.http("/api/trigger/arm", trigger).status, 200)
        self.assertEqual(self.control("sensors", False).status, 409)
        self.assertEqual(self.http("/api/trigger/cancel", {}).status, 200)
        self.assertEqual(self.control("sensors", False).status, 200)
        self.assertEqual(self.http("/api/state").status, 409)

    @patch("portal.pidata.Camera")
    def test_video_alone(self, camera):
        cam = camera.return_value
        cam.snapshot.return_value = dict(status="CONNECTING", fps=0, latest=None)
        self.assertEqual(self.control("video", True).status, 200)
        self.assertIn(b"rearFrame", self.http("/video").read())
        self.assertEqual(self.http("/api/rear.jpg").status, 503)
        self.assertFalse(self.factory.called)
        self.control("sensors", True)
        self.assertIn(b"rearFrame", self.http("/dashboard").read())
        self.control("sensors", False)
        self.assertTrue(json.loads(self.http("/api/modules").read())["video"])
        self.control("video", False)
        cam.stop.set.assert_called_once()
