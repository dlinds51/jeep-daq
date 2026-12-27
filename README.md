# PiData · 2018 Wrangler JK

Join **PiData** Wi-Fi, stay connected when the phone reports no internet, and open **http://192.168.50.1:8080/**. Refresh any old demo tab. The landing page, Wi-Fi profile and DHCP are enabled at startup. Measurement and video tasks start off.

## Using the dashboard

* **Start sensors & open** starts one shared reader for the four INA260s and opens the original dashboard at `/dashboard`. This starts software acquisition. The sensor boards remain electrically powered. The dashboard uses `daq_data/settings.json` with a saved 50 Hz scan rate. CSV recording is manual. Keep the inputs on the bench pending the protection and grounding work in the handoff.
* **Start video** connects to the rear ESP32-CAM at `http://192.168.50.101:81/stream`. On each start or reconnect, PiData reads the camera settings, applies 1280 × 720 (framesize 13) and JPEG quality 15 when needed, and verifies them before opening the stream. No firmware change or flash write is needed. The viewer at `/video` can run independently. If the camera has not joined at .101 the receiver retries and displays no live video. It does not record or power on the camera. Start video before opening the dashboard to see both together. Reopen the dashboard after changing video state.
* **PiData home** takes you back without stopping either module. Closing a tab leaves active modules running. Use **Stop** to end a module for all connected devices. Stop recording and cancel any armed trigger or finish the capture before stopping sensors.
* Avoid running another reader such as `test_sensors.py`, `jeep_dashboard.py` or `pidata.py --hardware` while using this service. The original tools remain available for separate bench tests. The LED preview and CAN interface are outside this release.

## Services and recovery

NetworkManager profile `PiData-LAN` prefers wlan0 at priority 100. It uses channel 1, 20 MHz, WPA2-PSK and a static address. The existing home profile and Ethernet were preserved. The permanent keyfile is root-only in `/etc/NetworkManager/system-connections/`. Keep secrets out of project files. On PiData, use `sudo nmcli --show-secrets -g 802-11-wireless-security.psk connection show PiData-LAN` privately if needed.

`pidata-dhcp.service` serves local leases. `pidata-home.service` runs `portal.py` as david on the Jeep address. Ethernet and internet are optional. After boot, check the profile, services and modules with the commands below.

```sh
nmcli device status
systemctl status pidata-dhcp pidata-home --no-pager
curl -fsS http://192.168.50.1:8080/api/modules
```

To update the web app after a code change, stop any active recording and modules first, then run `sudo systemctl restart pidata-home`. Reload the phone page. HTML for the home page is read on each request. Do not restart NetworkManager. The older `jeep_lan.py start` foreground trial and `systemd/stage_hotspot.py` one-time migration are unnecessary on this installation.

To return to home Wi-Fi for maintenance, use **a verified Ethernet SSH login or a local keyboard and display**. Confirm no sessions depend on wlan0 and stop recordings first. Switching will disconnect Jeep Wi-Fi clients.

```sh
sudo systemctl stop pidata-home pidata-dhcp
sudo nmcli connection up uuid 4f1b5382-0a4f-3c3d-b321-eb6ded03f4f5 ifname wlan0
```

To resume the Jeep LAN, again use the wired connection or local console.

```sh
sudo nmcli connection up PiData-LAN ifname wlan0
sudo systemctl start pidata-dhcp pidata-home
```

## Local address plan

| Device | Address |
|---|---|
| PiData on wlan0 | 192.168.50.1/24 |
| DHCP clients | 192.168.50.20 through .99 |
| Rear / front / left / right | .101 / .102 / .103 / .104 |
| ESP32 LED controller | .201 |

The fixed device addresses are **excluded from DHCP**. They have not been assigned to the hardware yet. Use static settings on each node or add MAC reservations after identifying the boards. dnsmasq serves DHCP only on wlan0 with no default router or DNS option. No forwarding, bridging, NAT or internet connection sharing is configured. Ethernet can still serve the Pi when available. Only trusted clients should join. The DAQ HTTP API is unauthenticated and other Pi services listening on all addresses may be reachable.

## Reproduce the offline checks

```sh
cd ~/jeep-daq
/usr/bin/python3 -I jeep_lan.py plan
.jeepvenv/bin/python -m unittest discover -s tests -v
```

The LAN tests use real offline profile parsing and dnsmasq syntax validation. They simulate SSH and profile changes. Dashboard tests use in-memory HTTP requests, a JPEG fixture and temporary demo recordings. No live hardware or socket is required.

The two Markdown handoffs remain at the project root. The original ZIP's scripts, logs and nine photos are under `handoff/`. The hardware CSV had 2,872 complete scans over 57.476 seconds (49.95 Hz) with consecutive sequence numbers. Maximum interval was 60.15 ms. QVGA logged 2,184 frames over 103.847 seconds (21.03 FPS), zero reconnects and 484.9 ms maximum sampled frame age. The separate ping log recorded 117 replies out of 117 with no timestamps. These are historical bench results.
