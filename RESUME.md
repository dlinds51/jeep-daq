# PiData handoff · December 26, 2026

David paused after planning the rear camera enclosure and temporary power. No new hardware or software changes are pending approval. Current Codex thread can be reopened from the Pi terminal with:

```sh
codex resume 01a2b4be-b489-7012-97f8-9161b10c159b
```

If unavailable, start a new chat in ~/jeep-daq and ask it to read RESUME.md and README.md. Original context is in PiData_Chat_Transcript.md and PiData_Jeep_Project_Chat_Handoff.md. Those earlier LAN and camera plans have since been implemented.

## What works

* Raspberry Pi 4B (PiData, Debian 13), 2018 Wrangler JK four-door hardtop. From the phone join PiData and visit http://192.168.50.1:8080/. Local only by choice. Ethernet SSH was at 192.168.0.67 via DHCP. Preserve SSH, never switch interfaces blindly.
* PiData-LAN NetworkManager AP profile, pidata-dhcp and pidata-home enabled at boot. Cold boot verification still pending. No need to redo the foreground trial. Do not expose credentials or commit password files.
* portal.py provides independent sensor and camera controls. Both start off after a service restart. Current runtime state can change. Check /api/modules before changes. Leave live telemetry, triggers and recordings untouched. One reader at a time.
* Four INA260s at 0x40, 0x41, 0x44, 0x45 verified near 50 Hz. Original jeep_dashboard.py, test_sensors.py, plot_daq.py and daq_data retained. Bench only until vehicle clamp repair, protection and ground paths are verified. CAN is future work.
* Rear ESP32-CAM at 192.168.50.101. Start video verifies HD 1280 × 720 and JPEG quality 15 on start/reconnect via rear_camera.py. Tested with actual reset settings. Camera measurements in camera_tests/. No video recording yet. LED panel remains preview only. Last offline test run passed 19 tests with .jeepvenv/bin/python -m unittest discover -s tests -q.

## Pick up here

1. Design an adjustable interior rear camera pod and replaceable mount for a Bambu Lab P1S. David has calipers and assorted fasteners. Need front and side camera photos, photo looking toward rear glass/roll bars, and mm dimensions for PCB length, width, thickness, assembly depth, lens diameter, lens center offsets from two named edges, header protrusion. Check spare tire visibility, reflections and flip-up glass clearance before choosing a mount. No CAD files created yet.
2. Temporary EcoFlow DELTA 3 Classic EF-DL3-C power via separate suitable 5 V USB outputs. Check cable drop, timeout, temperature and Pi undervoltage on bench. Defer custom ignition-aware power manager.
3. If measurements are not ready, discuss a System Management page for temperature, uptime, CPU, RAM, storage, undervoltage and clients. Plan authenticated shutdown/reboot with recording protection. No power controls implemented yet.
