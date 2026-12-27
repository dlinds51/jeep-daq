import configparser
import unittest
import uuid
from unittest.mock import patch, Mock
import jeep_lan as lan


SSH = "192.168.0.9 50300 192.168.0.70 22"
ETH = {"192.168.0.70"}
SESSION = '0 0 192.168.0.70:22 192.168.0.9:50300 users:(("sshd-session",pid=77,fd=4))'
WIFI = '0 0 [::ffff:192.168.0.61]:22 [::ffff:192.168.0.9]:50400'


class LanTests(unittest.TestCase):
    def test_real_offline_profile_and_dnsmasq(self):
        for channel in (1, 6, 11):
            profile = configparser.ConfigParser()
            profile.read_string(lan.validate(lan.profile(channel, str(uuid.uuid4()))))
            self.assertFalse(profile.getboolean("connection", "autoconnect"))
            self.assertEqual(profile["connection"]["interface-name"], "wlan0")
            self.assertEqual(profile["wifi"]["mode"], "ap")
            self.assertEqual(profile["wifi"]["channel"], str(channel))
            self.assertEqual(profile["wifi"]["channel-width"], "20")
            self.assertEqual(profile["wifi-security"]["proto"], "rsn;")
            self.assertNotIn("psk", profile["wifi-security"])
            self.assertEqual(profile["ipv4"]["method"], "manual")
            self.assertEqual(profile["ipv4"]["address1"], "192.168.50.1/24")
            self.assertTrue(profile.getboolean("ipv4", "never-default"))
            self.assertIn("--dhcp-option=3", lan.DNSMASQ)
            self.assertIn("--dhcp-option=6", lan.DNSMASQ)

    def test_exact_wired_session(self):
        lan.check_sessions(SESSION, SSH, ETH)
        for sockets in ("", WIFI, SESSION+"\n"+WIFI, SESSION.replace("50300", "50100")):
            with self.assertRaises(RuntimeError):
                lan.check_sessions(sockets, SSH, ETH)
        with self.assertRaises(RuntimeError):
            lan.check_sessions(WIFI, "", ETH)

    def test_conflicts(self):
        lan.check_subnet([{"dst": "default"}, {"dst": "192.168.0.0/24"}])
        for dst in ("192.168.50.1", "192.168.50.0/24", "192.168.0.0/16"):
            with self.assertRaises(RuntimeError):
                lan.check_subnet([{"dst": dst}])

    @patch("jeep_lan.run")
    @patch("jeep_lan.Path.read_text", return_value="1")
    def test_wrong_return_route(self, _carrier, run):
        run.side_effect = ['[{"addr_info":[{"local":"192.168.0.70"}]}]', '[{"dev":"wlan0"}]']
        with self.assertRaisesRegex(RuntimeError, "return route"):
            lan.check_access(SSH)

    @patch("jeep_lan.run")
    @patch("jeep_lan.Path.read_text", return_value="1")
    def test_pi_ssh_to_itself(self, _carrier, run):
        run.return_value = '[{"addr_info":[{"local":"192.168.0.67"}]}]'
        with self.assertRaisesRegex(RuntimeError, "originates on PiData"):
            lan.check_access("192.168.0.67 33896 192.168.0.67 22")

    def test_rollback_and_cleanup(self):
        # No live network commands, signals, or sockets during lifecycle tests.
        for outcome in ("timeout", "confirmed", "activation failure"):
            with self.subTest(outcome=outcome):
                self.simulate(outcome)

    def simulate(self, outcome):
        manager, dhcp = Mock(), Mock()
        manager.CheckpointRollback.return_value = {}
        dhcp.poll.return_value = None
        calls = []

        def run(*args, stdin=None):
            calls.append(args)
            if "passwd-file" in args:
                self.assertIn("test-only-pass", stdin)
                if outcome == "activation failure":
                    raise RuntimeError("simulated error")
            if "UUID" in args:
                return "unique-id"
            if "GENERAL.CON-UUID" in args:
                return "old-profile"
            return ""

        with (patch("dbus.SystemBus"), patch("dbus.Interface", return_value=manager),
              patch("jeep_lan.preflight"), patch("jeep_lan.check_access"),
              patch("jeep_lan.check_ap"), patch("jeep_lan.run", side_effect=run),
              patch("jeep_lan.signal.signal"), patch("jeep_lan.time.sleep", side_effect=[None, KeyboardInterrupt]),
              patch("jeep_lan.getpass.getpass", return_value="test-only-pass"),
              patch("jeep_lan.subprocess.Popen", return_value=dhcp),
              patch("jeep_lan.select.select", return_value=([1] if outcome=="confirmed" else [], [], [])),
              patch("builtins.input", return_value="KEEP"), patch("builtins.print"),
              self.assertRaises(KeyboardInterrupt if outcome=="confirmed" else RuntimeError)):
            lan.start(SSH, lan.profile(6, "unique-id"), "unique-id")
        self.assertNotIn("test-only-pass", repr(calls))
        self.assertIn(("nmcli", "connection", "delete", "uuid", "unique-id"), calls)
        self.assertEqual(manager.CheckpointDestroy.called, outcome == "confirmed")
        self.assertEqual(manager.CheckpointRollback.called, outcome != "confirmed")
        self.assertEqual(dhcp.terminate.called, outcome != "activation failure")
