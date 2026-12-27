"""PiData ESP32-CAM bench viewer: Python 3.9+, opencv-python, numpy.

Usage: python pidata_camera_bench.py [--ip 192.168.0.64] [--port 81]
Press F to toggle fullscreen; Q or Escape to quit.
Only open the MJPEG stream in one viewer at a time for the baseline.
"""
import argparse
import csv
import datetime as dt
import threading
import time
from collections import deque
from pathlib import Path
from urllib.request import Request, urlopen

MAX_JPEG = 4 * 1024 * 1024
MAX_LINE = 8192
WINDOW = 2.0
STALE = 1.0


def read_line(response):
    line = response.readline(MAX_LINE + 1)
    if not line:
        raise EOFError("Camera closed the stream")
    if len(line) > MAX_LINE:
        raise ValueError("Oversized multipart header")
    return line


def iter_jpegs(response):
    """Parse the ESP32 CameraWebServer's multipart JPEG stream by length."""
    boundary = response.headers.get_param("boundary")
    if not boundary:
        raise ValueError("MJPEG multipart boundary missing")
    boundary = b"--" + boundary.encode("ascii")
    while True:
        line = read_line(response).strip()
        if line == boundary + b"--":
            return
        if line != boundary:
            continue
        headers = {}
        for _ in range(32):
            line = read_line(response)
            if not line.strip():
                break
            name, sep, value = line.partition(b":")
            if not sep:
                raise ValueError("Invalid multipart header")
            headers[name.strip().lower()] = value.strip()
        else:
            raise ValueError("Too many multipart headers")
        length = int(headers.get(b"content-length", b"0"))
        if not 0 < length <= MAX_JPEG:
            raise ValueError("Missing or invalid JPEG Content-Length")
        data = response.read(length)
        if len(data) != length:
            raise EOFError("Truncated JPEG frame")
        if not (data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")):
            continue
        yield data


class Camera:
    """One network reader; a single latest-frame slot, no display backlog."""
    def __init__(self, url):
        self.url = url
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.status = "CONNECTING"
        self.latest = None
        self.samples = deque()
        self.started = None
        self.total = 0
        self.reconnects = 0
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        while not self.stop.is_set():
            with self.lock:
                self.status = "CONNECTING"
                self.latest = None
                self.samples.clear()
                self.started = None
            try:
                req = Request(self.url, headers={"Connection": "close"})
                with urlopen(req, timeout=3) as response:
                    for jpeg in iter_jpegs(response):
                        if self.stop.is_set():
                            break
                        now = time.monotonic()
                        with self.lock:
                            if self.started is None:
                                self.started = now
                            self.total += 1
                            self.status = "LIVE"
                            self.latest = (self.total, jpeg, now)
                            self.samples.append((now, len(jpeg)))
                            self.trim(now)
                    if not self.stop.is_set():
                        raise EOFError("Stream ended")
            except (OSError, ValueError, EOFError) as error:
                if not self.stop.is_set():
                    print(f"Camera disconnected: {error}; retrying in 1 s", flush=True)
            except Exception as error:
                if not self.stop.is_set():
                    print(f"Stream error: {error}; retrying in 1 s", flush=True)
            if not self.stop.is_set():
                with self.lock:
                    self.status = "RECONNECTING"
                    self.latest = None
                    self.samples.clear()
                    self.started = None
                    self.reconnects += 1
                self.stop.wait(1)

    def trim(self, now):
        while self.samples and now - self.samples[0][0] > WINDOW:
            self.samples.popleft()

    def snapshot(self):
        now = time.monotonic()
        with self.lock:
            self.trim(now)
            samples = list(self.samples)
            seconds = min(WINDOW, max(0.0, now - self.started)) if self.started is not None else 0.0
            if seconds < 0.5:
                fps = mbps = 0.0
            else:
                fps = len(samples) / seconds
                mbps = sum(size for _, size in samples) * 8 / seconds / 1e6
            kb = sum(size for _, size in samples) / len(samples) / 1000 if samples else 0.0
            age = now - self.latest[2] if self.latest else None
            status = "STALE" if self.status == "LIVE" and (age is None or age > STALE) else self.status
            return dict(latest=self.latest, status=status, fps=fps, mbps=mbps,
                        kb=kb, age=age, reconnects=self.reconnects, total=self.total)


def annotate(cv2, frame, stats, resolution, render_fps):
    image = frame.copy()
    h, w = image.shape[:2]
    if w < 640:
        image = cv2.resize(image, (640, round(h * 640 / w)))
    lines = [
        f"PiData | {stats['status']} | {resolution}",
        f"RX {stats['fps']:.1f} FPS | Display {render_fps:.1f} FPS",
        f"JPEG {stats['mbps']:.2f} Mbps | {stats['kb']:.1f} kB/frame",
        f"Last RX: {stats['age']*1000:.0f} ms ago" if stats['age'] is not None else "No current frame",
        "F: fullscreen | Q / Esc: quit",
    ]
    for i, line in enumerate(lines):
        y = 24 + i * 23
        cv2.putText(image, line, (9, y), cv2.FONT_HERSHEY_SIMPLEX, .55, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(image, line, (9, y), cv2.FONT_HERSHEY_SIMPLEX, .55, (255, 255, 255), 1, cv2.LINE_AA)
    return image


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ip", default="192.168.0.64", help="Camera IP address")
    parser.add_argument("--port", default=81, type=int)
    parser.add_argument("--log", type=Path, default=None, help="CSV output path")
    args = parser.parse_args()
    try:
        import cv2
        import numpy as np
    except ImportError:
        parser.exit(1, "Install dependencies: python -m pip install opencv-python numpy\n")

    url = f"http://{args.ip}:{args.port}/stream"
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    log = args.log or Path(f"pidata_camera_{stamp}.csv")
    name = "PiData Camera Bench"
    camera = Camera(url)
    full = False
    decoded_id = None
    decoded = None
    resolution = "-"
    renders = deque()
    next_log = time.monotonic()
    print(f"Stream: {url}\nCSV: {log.resolve()}\nF = fullscreen, Q or Esc = quit", flush=True)
    with log.open("x", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["timestamp_local", "status", "resolution", "received_fps_2s",
                         "displayed_fps_2s", "jpeg_payload_mbps_2s", "mean_jpeg_kb_2s",
                         "last_received_frame_age_ms", "total_received_frames", "reconnect_attempts"])
        cv2.namedWindow(name, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(name, 800, 600)
        camera.thread.start()
        try:
            while True:
                s = camera.snapshot()
                slot = s["latest"]
                now = time.monotonic()
                if s["status"] == "LIVE" and slot is not None:
                    frame_id, jpeg, _ = slot
                    if frame_id != decoded_id:
                        decoded_id = frame_id
                        decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
                        if decoded is not None:
                            h, w = decoded.shape[:2]
                            resolution = f"{w}x{h}"
                            renders.append(now)
                    if decoded is None:
                        s["status"] = "DECODE ERROR"
                else:
                    decoded = None
                    decoded_id = None
                while renders and now-renders[0] > WINDOW:
                    renders.popleft()
                render_fps = len(renders) / WINDOW
                if s["status"] == "LIVE" and decoded is not None:
                    canvas = decoded
                else:
                    # Never leave a stale image on screen when a stream is lost.
                    canvas = np.zeros((480, 640, 3), dtype=np.uint8)
                    cv2.putText(canvas, "NO LIVE VIDEO", (100, 270), cv2.FONT_HERSHEY_SIMPLEX,
                                1.2, (60, 80, 255), 2, cv2.LINE_AA)
                cv2.imshow(name, annotate(cv2, canvas, s, resolution, render_fps))
                if now >= next_log:
                    row = [dt.datetime.now().astimezone().isoformat(timespec="milliseconds"),
                           s["status"], resolution, f"{s['fps']:.2f}", f"{render_fps:.2f}",
                           f"{s['mbps']:.3f}", f"{s['kb']:.2f}",
                           "" if s["age"] is None else f"{s['age']*1000:.1f}",
                           s["total"], s["reconnects"]]
                    writer.writerow(row)
                    file.flush()
                    print(" | ".join(map(str, row[:7])), flush=True)
                    next_log = now + 1
                key = cv2.waitKey(10) & 0xff
                if key in (ord("q"), ord("Q"), 27):
                    break
                if key in (ord("f"), ord("F")):
                    full = not full
                    cv2.setWindowProperty(name, cv2.WND_PROP_FULLSCREEN,
                                          cv2.WINDOW_FULLSCREEN if full else cv2.WINDOW_NORMAL)
                if cv2.getWindowProperty(name, cv2.WND_PROP_VISIBLE) < 1:
                    break
        except KeyboardInterrupt:
            pass
        finally:
            camera.stop.set()
            camera.thread.join(timeout=3.5)
            cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
