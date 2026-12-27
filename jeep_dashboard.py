#!/usr/bin/env python3
"""PiData four-channel INA260 voltage DAQ. Linux/Raspberry Pi; Python 3.9+.

Run: python jeep_dashboard.py [--demo] [--port 8080] [--bind 0.0.0.0]
The existing Adafruit Blinka/INA260 packages are required only in hardware mode.
No Flask, JavaScript packages, or internet connection are required.
"""
import argparse
import csv
import json
import math
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ADDRESSES = (0x40, 0x41, 0x44, 0x45)
HISTORY_SECONDS = 125
MAX_HZ = 100
DEFAULT_CONFIG = {"rate": 25, "channels": [
    {"name": f"CH{i+1}", "gain": 1.0, "offset": 0.0} for i in range(4)
]}


def utc_text(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds")


def new_filename(prefix):
    return prefix + "_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%fZ") + ".csv"


def checked_config(data):
    rate = float(data.get("rate", 25))
    if not math.isfinite(rate) or not 1 <= rate <= MAX_HZ:
        raise ValueError("Sampling rate must be between 1 and 100 Hz.")
    channels = data.get("channels", [])
    if not isinstance(channels, list) or len(channels) != 4:
        raise ValueError("Four channel settings are required.")
    parsed = []
    for i, ch in enumerate(channels):
        name = str(ch.get("name", "")).strip()[:32] or f"CH{i+1}"
        gain, offset = float(ch.get("gain", 1)), float(ch.get("offset", 0))
        if not math.isfinite(gain) or not 0 < gain <= 1000:
            raise ValueError(f"CH{i+1}: gain must be positive and at most 1000.")
        if not math.isfinite(offset) or abs(offset) > 1000:
            raise ValueError(f"CH{i+1}: offset out of range.")
        parsed.append({"name": name, "gain": gain, "offset": offset})
    return {"rate": rate, "channels": parsed}


class InputSource:
    def __init__(self, demo):
        self.demo = demo
        self.sensors = [None] * 4
        self.retry = [0.0] * 4
        if not demo:
            try:
                import board
                from adafruit_ina260 import INA260
                self.i2c = board.I2C()
                self.driver = INA260
            except Exception as exc:
                raise RuntimeError("Could not initialize I2C. Activate the Pi virtual environment, "
                                   "enable I2C, and check the Adafruit packages. " + str(exc)) from exc

    def read(self, elapsed):
        start = time.monotonic()
        readings, offsets, errors = [], [], []
        for i, address in enumerate(ADDRESSES):
            try:
                if self.demo:
                    # Periodic simulated crank dips; no physical input is read.
                    phase = elapsed % 18
                    dip = 3.2 * math.exp(-((phase - 8.0) / 0.55) ** 2)
                    baseline = [12.65, 12.58, 12.4, 0.018][i]
                    if i == 3:
                        value = baseline + 0.10 * dip + 0.004 * math.sin(elapsed * 3)
                    else:
                        value = baseline - dip * [1, 1.015, 1.09][i] + 0.02 * math.sin(elapsed * 2 + i)
                else:
                    if self.sensors[i] is None:
                        now = time.monotonic()
                        if now < self.retry[i]:
                            readings.append(None)
                            errors.append("Waiting to reconnect")
                            offsets.append(round((time.monotonic() - start) * 1000, 3))
                            continue
                        self.retry[i] = now + 2
                        self.sensors[i] = self.driver(self.i2c, address=address)
                    value = float(self.sensors[i].voltage)
                if not math.isfinite(value):
                    raise ValueError("Non-finite reading")
                readings.append(round(value, 6))
                errors.append(None)
            except Exception as exc:
                if not self.demo:
                    self.sensors[i] = None
                    self.retry[i] = max(self.retry[i], time.monotonic() + 2)
                readings.append(None)
                errors.append(str(exc)[:160])
            offsets.append(round((time.monotonic() - start) * 1000, 3))
        return readings, offsets, errors


class DAQ:
    def __init__(self, demo, directory):
        self.demo = demo
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.config_path = self.directory / "settings.json"
        self.config = checked_config(DEFAULT_CONFIG)
        if self.config_path.exists():
            try:
                self.config = checked_config(json.loads(self.config_path.read_text()))
            except (ValueError, OSError, TypeError, AttributeError):
                print("Invalid settings file; using default calibration.")
        self.source = InputSource(demo)
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.start = time.monotonic()
        self.session_id = str(time.time_ns())
        self.history = deque(maxlen=HISTORY_SECONDS * MAX_HZ + 100)
        self.sequence = 0
        self.generation = 0
        self.stats = self.empty_stats()
        self.errors = [None] * 4
        self.latest = None
        self.record = None
        self.record_last = None
        self.trigger = {"status": "idle", "file": None}
        self.capture = None
        self.notice = ""
        self.thread = threading.Thread(target=self.run, name="INA260-acquisition", daemon=True)
        self.thread.start()

    @staticmethod
    def empty_stats():
        return [{"min": None, "max": None, "sum": 0.0, "n": 0} for _ in range(4)]

    def header(self):
        # Keep stable CH identifiers and include configured names in the calibrated columns.
        row = ["timestamp_utc", "elapsed_s", "sequence", "trigger"]
        for i, ch in enumerate(self.config["channels"]):
            clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", ch["name"]).strip("_") or f"CH{i+1}"
            row += [f"ch{i+1}_raw_v", f"ch{i+1}_{clean}_v", f"ch{i+1}_read_offset_ms"]
        return row

    @staticmethod
    def csv_row(sample, trigger=False):
        seq, wall, elapsed, raw, volts, offsets = sample
        row = [utc_text(wall), f"{elapsed:.6f}", seq, int(trigger)]
        for a, v, o in zip(raw, volts, offsets):
            row += ["" if a is None else f"{a:.6f}", "" if v is None else f"{v:.6f}", f"{o:.3f}"]
        return row

    def write_meta(self, filename, extra):
        # Sidecar provides exact names, gain and offset used by the acquisition.
        self.directory.joinpath(filename + ".json").write_text(json.dumps({
            "demo": self.demo, "configuration": self.config, **extra
        }, indent=2), encoding="utf-8")

    def run(self):
        deadline = time.monotonic()
        while not self.stop_event.is_set():
            with self.lock:
                config = self.config
                generation = self.generation
            mono, wall = time.monotonic(), time.time()
            elapsed = mono - self.start
            raw, offsets, errors = self.source.read(elapsed)
            volts = [None if v is None else round(v * ch["gain"] + ch["offset"], 6)
                     for v, ch in zip(raw, config["channels"])]
            with self.lock:
                # A settings update starts a new acquisition generation.
                if generation == self.generation:
                    self.sequence += 1
                    sample = [self.sequence, wall, elapsed, raw, volts, offsets]
                    self.latest, self.errors = sample, errors
                    self.history.append(sample)
                    while self.history and elapsed - self.history[0][2] > HISTORY_SECONDS:
                        self.history.popleft()
                    for i, v in enumerate(volts):
                        if v is None:
                            continue
                        s = self.stats[i]
                        s["min"] = v if s["min"] is None else min(s["min"], v)
                        s["max"] = v if s["max"] is None else max(s["max"], v)
                        s["sum"] += v
                        s["n"] += 1
                    event = self.check_trigger_locked(sample)
                    if self.record:
                        try:
                            self.record["writer"].writerow(self.csv_row(sample, event))
                            self.record["count"] += 1
                            if mono - self.record["last_flush"] > 1:
                                self.record["handle"].flush()
                                self.record["last_flush"] = mono
                        except OSError as exc:
                            self.notice = "Recording stopped: " + str(exc)
                            self.finish_record_locked()
                hz = self.config["rate"]
            # Do not queue missed samples after a slow I2C read.
            deadline += 1.0 / hz
            now = time.monotonic()
            if deadline < now:
                deadline = now
            self.stop_event.wait(max(0, deadline - now))

    def check_trigger_locked(self, sample):
        event = False
        t = self.trigger
        if t["status"] == "armed":
            v = sample[4][t["channel"]]
            hit = v is not None and (v <= t["threshold"] if t["edge"] == "below" else v >= t["threshold"])
            if hit:
                event = True
                t.update(status="capturing", event_seq=sample[0], event_time=sample[2],
                         event_voltage=v, file=None)
                self.capture = [s for s in self.history if sample[2] - s[2] <= t["pre"]]
        elif t["status"] == "capturing":
            self.capture.append(sample)
        if t["status"] == "capturing" and sample[2] - t["event_time"] >= t["post"]:
            self.save_capture_locked()
        return event

    def save_capture_locked(self, partial=False):
        if not self.capture:
            return
        name = new_filename("trigger_partial" if partial else "trigger")
        try:
            with (self.directory / name).open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(self.header())
                for s in self.capture:
                    writer.writerow(self.csv_row(s, s[0] == self.trigger["event_seq"]))
            self.write_meta(name, {"trigger": self.trigger, "partial": partial})
            self.trigger.update(status="partial" if partial else "complete", file=name)
        except OSError as exc:
            self.trigger.update(status="error", error=str(exc))
            self.notice = "Capture could not be saved."
        finally:
            self.capture = None

    def arm(self, data):
        ch, threshold = int(data["channel"]), float(data["threshold"])
        pre, post = float(data["pre"]), float(data["post"])
        edge = data["edge"]
        if ch not in range(4) or edge not in ("above", "below"):
            raise ValueError("Select a valid trigger channel and condition.")
        if not all(map(math.isfinite, (threshold, pre, post))) or abs(threshold) > 100000:
            raise ValueError("Invalid trigger values.")
        if not 0 <= pre <= 60 or not 0.1 <= post <= 60:
            raise ValueError("Pre-trigger must be 0–60 s; post-trigger 0.1–60 s.")
        with self.lock:
            if self.trigger["status"] == "capturing":
                raise ValueError("Capture in progress. Cancel or wait for it to finish.")
            self.trigger = {"status": "armed", "channel": ch, "threshold": threshold,
                            "edge": edge, "pre": pre, "post": post, "file": None}
            self.capture = None

    def cancel_trigger(self):
        with self.lock:
            if self.trigger["status"] == "capturing":
                self.save_capture_locked(partial=True)
            elif self.trigger["status"] == "armed":
                self.trigger["status"] = "idle"

    def start_record(self):
        with self.lock:
            if self.record:
                raise ValueError("A recording is already active.")
            name = new_filename("record")
            path = self.directory / name
            f = path.open("w", newline="", encoding="utf-8")
            try:
                w = csv.writer(f)
                w.writerow(self.header())
                f.flush()
                self.write_meta(name, {"started_utc": utc_text(time.time())})
            except Exception:
                f.close()
                path.unlink(missing_ok=True)
                raise
            self.record = {"name": name, "handle": f, "writer": w, "count": 0,
                           "start": time.monotonic(), "last_flush": time.monotonic()}

    def finish_record_locked(self):
        if self.record:
            r = self.record
            self.record = None
            try:
                r["handle"].flush()
                r["handle"].close()
            except OSError as exc:
                self.notice = "Recording close error: " + str(exc)
            self.record_last = r["name"]

    def stop_record(self):
        with self.lock:
            self.finish_record_locked()

    def configure(self, data):
        config = checked_config(data)
        with self.lock:
            if self.record or self.trigger["status"] in ("armed", "capturing"):
                raise ValueError("Stop recording or disarm the trigger before changing settings.")
            path = self.config_path.with_suffix(".tmp")
            path.write_text(json.dumps(config, indent=2), encoding="utf-8")
            os.replace(path, self.config_path)
            self.config = config
            self.generation += 1
            self.history.clear()
            self.latest = None
            self.stats = self.empty_stats()

    def reset_stats(self):
        with self.lock:
            self.stats = self.empty_stats()

    def state(self, since, generation, session=None):
        with self.lock:
            samples = [s for s in self.history if session != self.session_id or generation != self.generation or s[0] > since]
            recent = []
            if self.latest:
                cutoff = self.latest[2] - 2
                for s in reversed(self.history):
                    if s[2] < cutoff:
                        break
                    recent.append(s)
            actual_hz = (len(recent)-1)/(recent[0][2]-recent[-1][2]) if len(recent) > 1 and recent[0][2] > recent[-1][2] else 0
            stats = [{"min": s["min"], "max": s["max"], "avg": s["sum"]/s["n"] if s["n"] else None} for s in self.stats]
            active = self.record
            return {"session": self.session_id, "generation": self.generation, "sequence": self.sequence, "samples": samples,
                    "latest": self.latest, "config": self.config, "actual_hz": round(actual_hz, 1),
                    "stats": stats, "errors": self.errors, "demo": self.demo,
                    "recording": {"active": bool(active), "file": active["name"] if active else self.record_last,
                                  "count": active["count"] if active else 0,
                                  "seconds": round(time.monotonic()-active["start"], 1) if active else 0},
                    "trigger": dict(self.trigger), "notice": self.notice}

    def files(self):
        with self.lock:
            active = self.record["name"] if self.record else None
            paths = sorted(self.directory.glob("*.csv"), reverse=True, key=lambda p: p.stat().st_mtime)
            return [{"name": p.name, "size": p.stat().st_size, "active": p.name == active,
                     "meta": self.directory.joinpath(p.name + ".json").exists()} for p in paths[:200]]

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=5)
        with self.lock:
            self.finish_record_locked()
            if self.trigger["status"] == "capturing":
                self.save_capture_locked(partial=True)


HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover"><title>PiData · Voltage DAQ</title>
<style>
:root{color-scheme:dark;--bg:#101317;--panel:#181d24;--panel2:#20262f;--border:#303944;--text:#eaf0f5;--muted:#98a7b7;--blue:#5ba6ff;--green:#5bdfa8;--red:#f77f88;--yellow:#ffd16c;--purple:#b9a3ff}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,Segoe UI,sans-serif;font-size:14px}button,input,select{font:inherit}button,select,input{border:1px solid var(--border);border-radius:8px;background:#222a34;color:var(--text);padding:10px;min-height:40px}button{cursor:pointer;font-weight:600}button:hover{background:#2c3846}button:disabled{opacity:.45;cursor:not-allowed}button.primary{background:#176aab;border-color:#277fbd}button.primary:hover{background:#217fca}button.danger{background:#662b32;border-color:#a24b54}input{width:100%;min-width:0}input[type=checkbox]{min-height:0;width:auto;accent-color:var(--blue)}a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}h1,h2,h3,p{margin:0}h1{font-size:22px;letter-spacing:-.4px}h2{font-size:16px}h3{font-size:13px;color:var(--muted);font-weight:600;text-transform:uppercase;letter-spacing:.06em}small,.muted{color:var(--muted)}.mono,.value,.metric-value{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-variant-numeric:tabular-nums}.shell{max-width:1440px;margin:auto;padding:18px}.top{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:20px;flex-wrap:wrap}.brand{display:flex;align-items:center;gap:12px}.mark{height:36px;width:36px;border:1px solid #527b9c;background:#162c40;border-radius:10px;display:grid;place-items:center;color:#91ccff;font-weight:800}.sub{color:var(--muted);font-size:12px;margin-top:2px}.badges{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.badge{padding:6px 10px;border-radius:20px;border:1px solid var(--border);color:var(--muted);white-space:nowrap;font-size:12px}.badge.good{color:var(--green);background:#17392d;border-color:#296049}.badge.warn{color:var(--yellow);background:#423518;border-color:#775e27}.badge.bad{color:var(--red);background:#47282d;border-color:#77404a}.channels{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-bottom:14px}.channel{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:14px;min-width:0;position:relative;overflow:hidden}.channel::before{content:'';position:absolute;top:0;left:0;right:0;height:3px;background:var(--ch)}.channel-title{display:flex;justify-content:space-between;gap:5px;align-items:center;color:var(--ch);font-weight:650}.channel-title span:first-child{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.channel-title small{font-size:11px;white-space:nowrap}.value{font-size:clamp(23px,3.1vw,38px);font-weight:600;line-height:1.2;margin:10px 0 12px;color:var(--text);letter-spacing:-1.2px}.value span{font-size:14px;color:var(--muted);letter-spacing:0}.metrics{display:grid;grid-template-columns:repeat(3,1fr);gap:5px;font-size:11px}.metrics b{font-size:12px;font-weight:600;display:block;margin-top:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.channel-error{font-size:11px;color:var(--red);margin-top:8px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.layout{display:grid;grid-template-columns:minmax(0,2fr) minmax(280px,1fr);gap:14px;align-items:start}.panel{border:1px solid var(--border);border-radius:12px;background:var(--panel);padding:15px;min-width:0}.panel-head{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:12px}.controls{display:flex;gap:7px;align-items:center;flex-wrap:wrap}.controls button,.controls select{min-height:34px;padding:7px 9px;font-size:12px}.legend{display:flex;gap:12px;flex-wrap:wrap;margin:0 0 8px;color:var(--muted);font-size:12px}.legend label{display:flex;align-items:center;gap:5px;cursor:pointer}.plot-wrap{position:relative;border-radius:9px;background:#10151b;border:1px solid #29313b;height:380px;overflow:hidden}.plot-wrap canvas{display:block;width:100%;height:100%}.plot-status{display:flex;justify-content:space-between;gap:8px;font-size:11px;color:var(--muted);margin-top:8px;flex-wrap:wrap}.side{display:grid;gap:12px}.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.row>*{min-width:0}.row .grow{flex:1}.grid2{display:grid;grid-template-columns:1fr 1fr;gap:10px}.field{display:grid;gap:5px;min-width:0;font-size:12px;color:var(--muted)}.field select{width:100%}.action{display:flex;gap:7px;margin-top:12px;flex-wrap:wrap}.action button{flex:1}.capture-info{font-size:12px;color:var(--muted);margin-top:10px;line-height:1.5;overflow-wrap:anywhere}.rec-value{font-size:14px;color:var(--muted);margin:8px 0}.section{margin-top:14px}.diff-value{font-size:28px;font-weight:650;color:var(--text);margin-top:7px}.settings{margin-top:14px}.settings summary{list-style:none;cursor:pointer;font-weight:650;font-size:16px;display:flex;justify-content:space-between;align-items:center}.settings summary::after{content:'+';font-size:22px;color:var(--muted)}.settings[open] summary::after{content:'−'}.settings summary::-webkit-details-marker{display:none}.settings-body{padding-top:14px}.settings-table{display:grid;grid-template-columns:65px minmax(0,1.6fr) minmax(0,1fr) minmax(0,1fr);gap:7px;align-items:center;margin-top:12px}.settings-table span{font-size:12px;color:var(--muted)}.settings-table input{padding:7px;font-size:13px;min-height:36px}.hint{color:var(--muted);font-size:12px;line-height:1.5;margin-top:9px}.file-list{display:grid;gap:0}.file-row{display:flex;align-items:center;justify-content:space-between;gap:9px;padding:11px 0;border-top:1px solid var(--border)}.file-name{min-width:0;flex:1;font-size:12px;overflow-wrap:anywhere}.file-row small{display:block;margin-top:3px}.file-actions{display:flex;gap:9px;align-items:center;font-size:12px;white-space:nowrap}.notice{position:fixed;bottom:16px;left:50%;transform:translateX(-50%);z-index:50;background:#253747;border:1px solid #4a718e;padding:12px 16px;border-radius:9px;box-shadow:0 4px 30px #0008;max-width:calc(100vw - 24px);width:max-content;display:none}.notice.show{display:block}.notice.error{background:#49292e;border-color:#a25660}.footer{color:var(--muted);font-size:11px;margin:14px 0 4px;line-height:1.5}.spacer{flex:1}.pill{font-size:11px;border:1px solid var(--border);border-radius:6px;padding:4px 7px;white-space:nowrap}.accent{color:var(--blue)}.rec-dot{display:inline-block;height:9px;width:9px;border-radius:50%;background:var(--red);margin-right:5px}.safety{border-left:3px solid #ba8c3e;background:#251f16;color:#e0c28a;padding:9px 12px;border-radius:5px;margin-bottom:14px;font-size:12px;line-height:1.4}.hidden{display:none!important}
@media(max-width:880px){.layout{grid-template-columns:1fr}.side{grid-template-columns:repeat(2,minmax(0,1fr))}.side .difference{grid-column:1/-1}.plot-wrap{height:330px}.channels{grid-template-columns:repeat(2,minmax(0,1fr))}.value{font-size:32px}}
@media(max-width:520px){.shell{padding:11px}.channel{padding:11px}.channels{gap:7px}.top{margin-bottom:12px}.value{font-size:26px;margin:8px 0}.metrics b{font-size:11px}.panel{padding:12px}.side{grid-template-columns:1fr}.plot-wrap{height:290px}.panel-head{gap:7px}.controls{gap:5px}.settings-table{grid-template-columns:44px minmax(0,1.4fr) minmax(0,.8fr) minmax(0,.8fr);gap:5px}.settings-table input{font-size:12px;padding:5px}.badges{gap:5px}}
</style></head><body><main class="shell">
<header class="top"><div class="brand"><div class="mark" aria-hidden="true">∿</div><div><h1>PiData · Voltage DAQ</h1><div class="sub">4-channel INA260 acquisition</div></div></div><div class="badges"><span id="mode" class="badge">Connecting</span><span id="health" class="badge">—</span><span id="rate" class="badge mono">— Hz</span></div></header>
<div class="safety" id="bench">Bench mode: raw VBUS readings by default. Do not connect to vehicle wiring until the protected inputs are built, tested and calibrated.</div>
<section class="channels" id="channels"></section>
<div class="layout"><div>
<section class="panel"><div class="panel-head"><h2>Live voltage</h2><div class="controls"><select id="timeWindow" aria-label="Time window"><option value="5">5 s</option><option value="10">10 s</option><option value="30" selected>30 s</option><option value="60">60 s</option></select><select id="yRange" aria-label="Voltage range"><option value="auto">Auto V</option><option value="5">0–5 V</option><option value="16">0–16 V</option><option value="36">0–36 V</option><option value="ground">±0.5 V</option></select><button id="pause" aria-pressed="false">Pause plot</button></div></div><div class="legend" id="legend"></div><div class="plot-wrap"><canvas id="chart" aria-label="Four-channel voltage versus time plot"></canvas></div><div class="plot-status"><span id="plotInfo">Waiting for samples</span><span id="plotState">Live display</span><button id="resetStats" style="padding:3px 8px;min-height:26px;font-size:11px">Reset statistics</button></div></section>
<section class="panel section"><div class="panel-head"><h2>Saved recordings</h2><button id="refreshFiles" style="min-height:32px;font-size:12px;padding:6px 10px">Refresh</button></div><div id="files" class="file-list"><p class="muted">Loading…</p></div></section>
</div><aside class="side">
<section class="panel"><div class="panel-head"><h2>CSV recording</h2><span id="recordBadge" class="badge">Idle</span></div><div class="rec-value mono" id="recordInfo">Ready to record</div><div class="action"><button class="primary" id="recordStart">Start recording</button><button class="danger" id="recordStop" disabled>Stop</button></div><p class="hint">Saved on the Pi, even if this browser disconnects.</p></section>
<section class="panel"><div class="panel-head"><h2>Voltage trigger</h2><span id="triggerBadge" class="badge">Disarmed</span></div><div class="grid2"><label class="field">Channel<select id="triggerCh"></select></label><label class="field">Condition<select id="edge"><option value="below">At or below</option><option value="above">At or above</option></select></label><label class="field">Threshold (V)<input id="threshold" type="number" step="any" value="2.5"></label><label class="field">Pre-trigger (s)<input id="pre" type="number" min="0" max="60" step="0.1" value="5"></label><label class="field">Post-trigger (s)<input id="post" type="number" min="0.1" max="60" step="0.1" value="5"></label></div><div class="action"><button id="arm" class="primary">Arm trigger</button><button id="disarm">Disarm / stop</button></div><div class="capture-info" id="triggerInfo">Single capture with pre- and post-trigger samples.</div></section>
<section class="panel difference"><div class="panel-head"><h2>Channel difference</h2><span class="pill">A − B</span></div><div class="grid2"><label class="field">A<select id="diffA"></select></label><label class="field">B<select id="diffB"></select></label></div><div class="diff-value mono" id="difference">— V</div><p class="hint">Sequential I²C samples, not simultaneous ADC conversions.</p></section>
</aside></div>
<details class="panel settings" id="settings"><summary>Acquisition &amp; calibration</summary><div class="settings-body"><label class="field" style="max-width:210px">Requested sample rate (Hz)<input id="sampleRate" type="number" min="1" max="100" step="1" value="25"></label><p class="hint">Calibrated voltage = raw VBUS × gain + offset. Keep gain 1 and offset 0 for direct bench tests. Actual scan rate depends on I²C and conversion timing.</p><div class="settings-table" id="channelSettings"></div><div class="action"><button id="saveSettings" class="primary" style="flex:none">Apply and reset live history</button></div><p class="hint">Statistics are since the last reset. Settings cannot change during a recording or armed capture.</p></div></details>
<div class="footer">Local LAN instrument · CSV includes UTC timestamps, raw and calibrated voltages, per-channel read time offsets, and a trigger marker. No internet service required.</div>
</main><div class="notice" id="notice" role="status"></div>
<script>
'use strict';
const $ = id => document.getElementById(id);
const colors=['#54adff','#67dfa4','#f5c760','#ba9bff'];
const addresses=['0x40','0x41','0x44','0x45'];
let config={rate:25,channels:addresses.map((_,i)=>({name:'CH'+(i+1),gain:1,offset:0}))};
let lastSeq=0, generation=-1, session='', history=[], latest=null, state=null, paused=false, snapshot=[], selected=[true,true,true,true], polling=false, fileKey='', noticeTimer;
const fmt=v=>v===null||v===undefined?'—':Number(v).toFixed(3);
const unit=v=>v===null||v===undefined?'—':Number(v).toFixed(4);
const escape=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function setBadge(id,text,type=''){const el=$(id);el.textContent=text;el.className='badge'+(type?' '+type:'');}
function notify(msg,error=false){const e=$('notice');e.textContent=msg;e.className='notice show'+(error?' error':'');clearTimeout(noticeTimer);noticeTimer=setTimeout(()=>e.className='notice',4500);}
function renderStatic(){
 $('channels').innerHTML=config.channels.map((c,i)=>`<article class="channel" style="--ch:${colors[i]}"><div class="channel-title"><span>${escape(c.name)}</span><small>${addresses[i]}</small></div><div class="value" id="v${i}">— <span>V</span></div><div class="metrics"><div class="muted">MIN<b class="mono" id="min${i}">—</b></div><div class="muted">MAX<b class="mono" id="max${i}">—</b></div><div class="muted">AVG<b class="mono" id="avg${i}">—</b></div></div><div class="channel-error hidden" id="err${i}"></div></article>`).join('');
 $('legend').innerHTML=config.channels.map((c,i)=>`<label style="color:${colors[i]}"><input type="checkbox" data-ch="${i}" ${selected[i]?'checked':''}>${escape(c.name)}</label>`).join('');
 $('legend').querySelectorAll('input').forEach(e=>e.onchange=()=>{selected[+e.dataset.ch]=e.checked;draw();});
 for(const [id,d] of [['triggerCh',0],['diffA',0],['diffB',1]]){const el=$(id),old=el.value===''?String(d):el.value;el.innerHTML=config.channels.map((c,i)=>`<option value="${i}">${escape(c.name)}</option>`).join('');el.value=old;}
 $('sampleRate').value=config.rate;
 $('channelSettings').innerHTML='<span>Channel</span><span>Name</span><span>Gain</span><span>Offset (V)</span>'+config.channels.map((c,i)=>`<span style="color:${colors[i]}">CH${i+1}</span><input id="name${i}" maxlength="32" aria-label="Channel ${i+1} name" value="${escape(c.name)}"><input id="gain${i}" type="number" step="any" aria-label="Channel ${i+1} gain" value="${c.gain}"><input id="offset${i}" type="number" step="any" aria-label="Channel ${i+1} offset" value="${c.offset}">`).join('');
}
function renderState(s){
 setBadge('mode',s.demo?'SIMULATION':'LIVE',s.demo?'warn':'good');$('bench').classList.toggle('hidden',s.demo);
 const valid=s.latest?s.latest[4].filter(v=>v!==null).length:0;
 setBadge('health',valid+'/4 channels',valid===4?'good':valid?'warn':'bad');setBadge('rate',s.actual_hz.toFixed(1)+' / '+s.config.rate+' Hz');
 for(let i=0;i<4;i++){const err=$('err'+i);$('v'+i).innerHTML=unit(s.latest?s.latest[4][i]:null)+' <span>V</span>';$('min'+i).textContent=fmt(s.stats[i].min);$('max'+i).textContent=fmt(s.stats[i].max);$('avg'+i).textContent=fmt(s.stats[i].avg);err.textContent=s.errors[i]||'';err.classList.toggle('hidden',!s.errors[i]);}
 const r=s.recording;setBadge('recordBadge',r.active?'Recording':'Idle',r.active?'bad':'');$('recordStart').disabled=r.active;$('recordStop').disabled=!r.active;$('recordInfo').textContent=r.active?`${r.seconds.toFixed(1)} s · ${r.count} scans`:r.file?'Last file saved':'Ready to record';
 const t=s.trigger;setBadge('triggerBadge',({idle:'Disarmed',armed:'Armed',capturing:'Capturing',complete:'Saved',partial:'Partial saved',error:'Error'})[t.status]||t.status,({armed:'warn',capturing:'bad',complete:'good',partial:'warn',error:'bad'})[t.status]||'');
 $('arm').disabled=t.status==='armed'||t.status==='capturing';$('disarm').disabled=!['armed','capturing'].includes(t.status);
 if(t.status==='capturing')$('triggerInfo').textContent=`Triggered at ${fmt(t.event_voltage)} V · acquiring post-trigger samples`;
 else if(t.status==='armed')$('triggerInfo').textContent=`Waiting: ${config.channels[t.channel].name} ${t.edge==='below'?'≤':'≥'} ${t.threshold} V`;
 else if(t.file)$('triggerInfo').innerHTML=`<a href="/files/${encodeURIComponent(t.file)}">Download capture CSV</a>`;
 else $('triggerInfo').textContent=t.error||'Single capture with pre- and post-trigger samples.';
 $('saveSettings').disabled=r.active||['armed','capturing'].includes(t.status);
 const key=[r.active,r.file,t.status,t.file].join('/');if(key!==fileKey){fileKey=key;loadFiles();}
 if(s.notice && s.notice!==renderState.lastNotice){renderState.lastNotice=s.notice;notify(s.notice,true);}
 updateDifference();
}
function updateDifference(){const a=latest?.[4][+$('diffA').value],b=latest?.[4][+$('diffB').value];$('difference').textContent=a==null||b==null?'— V':(a-b).toFixed(4)+' V';}
async function api(path,body){const opts=body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)};const res=await fetch(path,opts);const json=await res.json();if(!res.ok)throw Error(json.error||'Request failed');return json;}
async function act(path,body,msg){try{await api(path,body);if(msg)notify(msg);await poll();}catch(e){notify(e.message,true);}}
async function poll(){if(polling)return;polling=true;try{let s=await api(`/api/state?since=${lastSeq}&generation=${generation}&session=${encodeURIComponent(session)}`);if(s.session!==session||s.generation!==generation){history=[];snapshot=[];session=s.session;generation=s.generation;config=s.config;renderStatic();}else config=s.config;history.push(...s.samples);latest=s.latest;lastSeq=s.sequence;state=s;if(latest){const cutoff=latest[2]-125;while(history.length&&history[0][2]<cutoff)history.shift();}renderState(s);draw();}catch(e){setBadge('mode','DISCONNECTED','bad');setBadge('health','Connection lost','bad');$('plotState').textContent='Waiting for Pi…';}finally{polling=false;}}
async function loadFiles(){try{const list=await api('/api/files');$('files').innerHTML=list.length?list.map(f=>`<div class="file-row"><div class="file-name">${escape(f.name)}<small>${f.active?'Recording · ':''}${(f.size/1024).toFixed(1)} KB</small></div><div class="file-actions">${f.active?'<span class="muted">In progress</span>':`<a href="/files/${encodeURIComponent(f.name)}">CSV</a>${f.meta?`<a href="/files/${encodeURIComponent(f.name+'.json')}">Settings</a>`:''}`}</div></div>`).join(''):'<p class="muted">No recordings yet.</p>';}catch(e){$('files').textContent='Unable to load recordings.';}}
const canvas=$('chart'),ctx=canvas.getContext('2d');
function draw(){const r=canvas.getBoundingClientRect(),w=r.width,h=r.height;if(!w||!h)return;const dpr=Math.min(window.devicePixelRatio||1,2);if(canvas.width!==Math.round(w*dpr)||canvas.height!==Math.round(h*dpr)){canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);}ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,w,h);
 const data=paused?snapshot:history,win=+$('timeWindow').value;const end=data.length?data[data.length-1][2]:win,begin=end-win;const list=data.filter(s=>s[2]>=begin);const pad={l:47,r:15,t:16,b:30},pw=w-pad.l-pad.r,ph=h-pad.t-pad.b;if(pw<20||ph<20)return;
 let ymin=0,ymax=5;const range=$('yRange').value;if(range==='ground'){ymin=-.5;ymax=.5;}else if(range!=='auto'){ymax=+range;}else{let lo=Infinity,hi=-Infinity;for(const s of list)for(let i=0;i<4;i++){const v=s[4][i];if(selected[i]&&v!==null){lo=Math.min(lo,v);hi=Math.max(hi,v);}}if(isFinite(lo)){const span=Math.max(hi-lo,.05);if(lo>=0&&hi>0.2&&lo>hi*.4){ymin=Math.max(0,lo-span*.15);ymax=hi+span*.15;}else{ymin=Math.min(0,lo-span*.06);ymax=Math.max(.1,hi+span*.1);}if(ymax-ymin<.04)ymax=ymin+.04;}}
 const X=t=>pad.l+(t-begin)/win*pw,Y=v=>pad.t+(ymax-v)/(ymax-ymin)*ph;ctx.lineWidth=1;ctx.font='11px ui-monospace, monospace';ctx.fillStyle='#9aa9b9';ctx.strokeStyle='#283440';ctx.textAlign='right';ctx.textBaseline='middle';
 const decimals=(ymax-ymin)<.3?3:(ymax-ymin)<3?2:1;for(let j=0;j<=5;j++){const y=pad.t+ph*j/5,v=ymax-(ymax-ymin)*j/5;ctx.beginPath();ctx.moveTo(pad.l,y);ctx.lineTo(w-pad.r,y);ctx.stroke();ctx.fillText(v.toFixed(decimals),pad.l-6,y);}ctx.textAlign='center';ctx.textBaseline='top';for(let j=0;j<=5;j++){const x=pad.l+pw*j/5;ctx.beginPath();ctx.moveTo(x,pad.t);ctx.lineTo(x,pad.t+ph);ctx.stroke();const seconds=-win+win*j/5;ctx.fillText((seconds===0?'0':seconds.toFixed(win===5?0:0))+'s',x,pad.t+ph+9);}ctx.fillStyle='#9aa9b9';ctx.textAlign='left';ctx.textBaseline='top';ctx.fillText('V',6,3);
 ctx.save();ctx.beginPath();ctx.rect(pad.l,pad.t,pw,ph);ctx.clip();const t=state?.trigger;if(t&&['armed','capturing','complete','partial'].includes(t.status)&&Number.isFinite(t.threshold)&&selected[t.channel]&&t.threshold>=ymin&&t.threshold<=ymax){ctx.strokeStyle='#ed945c';ctx.setLineDash([5,5]);ctx.beginPath();ctx.moveTo(pad.l,Y(t.threshold));ctx.lineTo(w-pad.r,Y(t.threshold));ctx.stroke();ctx.setLineDash([]);}
 for(let i=0;i<4;i++){if(!selected[i])continue;ctx.strokeStyle=colors[i];ctx.lineWidth=1.6;ctx.beginPath();let started=false,prior=null;for(const s of list){const v=s[4][i];if(v===null){started=false;prior=null;continue;}const x=X(s[2]),y=Y(v);if(!started||(prior!==null&&s[2]-prior>Math.max(.3,3/(config.rate||25)))){ctx.moveTo(x,y);started=true;}else ctx.lineTo(x,y);prior=s[2];}ctx.stroke();const l=list[list.length-1];if(l&&l[4][i]!==null){ctx.fillStyle=colors[i];ctx.beginPath();ctx.arc(X(l[2]),Y(l[4][i]),2.7,0,Math.PI*2);ctx.fill();}}
 if(t&&Number.isFinite(t.event_time)&&t.event_time>=begin&&t.event_time<=end){ctx.strokeStyle='#f77f88';ctx.setLineDash([3,3]);ctx.beginPath();ctx.moveTo(X(t.event_time),pad.t);ctx.lineTo(X(t.event_time),pad.t+ph);ctx.stroke();ctx.setLineDash([]);}ctx.restore();
 if(!list.length){ctx.fillStyle='#8797a8';ctx.textAlign='center';ctx.textBaseline='middle';ctx.fillText('Waiting for samples…',pad.l+pw/2,pad.t+ph/2);}
 $('plotInfo').textContent=`${list.length} scans · ${win}s window`;$('plotState').textContent=paused?'Plot paused · acquisition continues':'Live display';}
$('pause').onclick=()=>{paused=!paused;if(paused)snapshot=history.slice();else snapshot=[];$('pause').textContent=paused?'Resume plot':'Pause plot';$('pause').setAttribute('aria-pressed',String(paused));draw();};$('timeWindow').onchange=draw;$('yRange').onchange=draw;$('diffA').onchange=updateDifference;$('diffB').onchange=updateDifference;
$('recordStart').onclick=()=>act('/api/record/start',{},'Recording started');$('recordStop').onclick=()=>act('/api/record/stop',{},'Recording saved');$('resetStats').onclick=()=>act('/api/stats/reset',{},'Statistics reset');$('refreshFiles').onclick=loadFiles;
$('arm').onclick=()=>{const threshold=$('threshold').value,pre=$('pre').value,post=$('post').value;if([threshold,pre,post].some(v=>v.trim()===''))return notify('Enter all trigger values',true);act('/api/trigger/arm',{channel:+$('triggerCh').value,threshold:+threshold,edge:$('edge').value,pre:+pre,post:+post},'Trigger armed');};$('disarm').onclick=()=>act('/api/trigger/cancel',{},'Trigger stopped');
$('saveSettings').onclick=()=>{const channels=config.channels.map((_,i)=>({name:$('name'+i).value,gain:Number($('gain'+i).value),offset:Number($('offset'+i).value)}));act('/api/config',{rate:Number($('sampleRate').value),channels},'Settings applied');};
renderStatic();new ResizeObserver(draw).observe(canvas);poll();setInterval(poll,200);loadFiles();
</script></body></html>'''


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # The dashboard polls frequently; avoid filling the terminal/SD card.
        if not (self.path.startswith("/api/state") or self.path == "/api/files"):
            super().log_message(fmt, *args)

    def respond(self, payload, code=200, content_type="application/json; charset=utf-8", headers=None):
        if content_type.startswith("application/json"):
            payload = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode()
        elif isinstance(payload, str):
            payload = payload.encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if headers:
            for name, value in headers.items():
                self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        url = urlsplit(self.path)
        daq = self.server.daq
        try:
            if url.path == "/":
                return self.respond(HTML, content_type="text/html; charset=utf-8")
            if url.path == "/api/state":
                q = parse_qs(url.query)
                return self.respond(daq.state(int(q.get("since", [0])[0]), int(q.get("generation", [-1])[0]), q.get("session", [None])[0]))
            if url.path == "/api/files":
                return self.respond(daq.files())
            if url.path.startswith("/files/"):
                name = url.path[len("/files/"):]
                if not re.fullmatch(r"(?:record|trigger|trigger_partial)_\d{8}_\d{6}_\d{6}Z\.csv(?:\.json)?", name):
                    return self.respond({"error": "File not found"}, 404)
                with daq.lock:
                    if daq.record and name == daq.record["name"]:
                        return self.respond({"error": "Stop the recording before downloading it."}, 409)
                path = daq.directory / name
                if not path.is_file():
                    return self.respond({"error": "File not found"}, 404)
                # Stream recordings rather than loading a potentially large CSV into RAM.
                with path.open("rb") as f:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json" if name.endswith(".json") else "text/csv")
                    self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                    self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    try:
                        while True:
                            chunk = f.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                return
            return self.respond({"error": "Not found"}, 404)
        except (OSError, ValueError, TypeError) as exc:
            return self.respond({"error": str(exc)}, 400)

    def do_POST(self):
        daq = self.server.daq
        try:
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self.respond({"error": "Expected JSON"}, 415)
            n = int(self.headers.get("Content-Length", 0))
            if not 0 < n <= 65536:
                return self.respond({"error": "Invalid request length"}, 400)
            data = json.loads(self.rfile.read(n))
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            routes = {"/api/config": lambda: daq.configure(data),
                      "/api/record/start": daq.start_record,
                      "/api/record/stop": daq.stop_record,
                      "/api/trigger/arm": lambda: daq.arm(data),
                      "/api/trigger/cancel": daq.cancel_trigger,
                      "/api/stats/reset": daq.reset_stats}
            f = routes.get(urlsplit(self.path).path)
            if not f:
                return self.respond({"error": "Not found"}, 404)
            f()
            return self.respond({"ok": True})
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            return self.respond({"error": str(exc)}, 400)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--demo", action="store_true", help="Simulate signals; do not access I2C")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--bind", default="0.0.0.0", help="Use 127.0.0.1 for local-only access")
    p.add_argument("--data-dir", default=None, help="Recording and settings directory")
    args = p.parse_args()
    directory = args.data_dir or Path(__file__).resolve().parent / ("daq_demo_data" if args.demo else "daq_data")
    try:
        daq = DAQ(args.demo, directory)
    except RuntimeError as exc:
        p.exit(1, f"{exc}\n")
    try:
        server = ThreadingHTTPServer((args.bind, args.port), Handler)
    except OSError:
        daq.close()
        raise
    server.daq = daq
    print(f"PiData {'SIMULATION' if args.demo else 'hardware'} dashboard running on port {args.port}.")
    print(f"Open http://127.0.0.1:{args.port} on the Pi or http://PiData.local:{args.port} on your LAN.")
    print(f"Data: {daq.directory}\nPress Ctrl+C to stop. Do not expose this unauthenticated server to the internet.", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\nStopping acquisition…")
    finally:
        server.server_close()
        daq.close()


if __name__ == "__main__":
    main()
