"""Log 60 seconds of receiver statistics from an already running PiData camera."""
import csv
import datetime
import http.client
import io
import json
import pathlib
import statistics
import time
from PIL import Image


def sample():
    c = http.client.HTTPConnection("192.168.50.1", 8080, timeout=3)
    try:
        c.request("GET", "/api/rear.jpg")
        r = c.getresponse()
        body = r.read()
        if r.status != 200:
            return [json.loads(body).get("status", str(r.status)), "", "", "", "", "", ""]
        with Image.open(io.BytesIO(body)) as image:
            image.load()
            resolution = f"{image.width}x{image.height}"
        return ["LIVE", resolution, float(r.headers["X-Receive-FPS"]), int(r.headers["X-Age-Ms"]),
                int(r.headers["X-Reconnects"]), len(body), r.headers["X-Receive-UTC"]]
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return [type(exc).__name__, "", "", "", "", "", ""]
    finally:
        c.close()


def main():
    folder = pathlib.Path(__file__).resolve().parent / "camera_tests"
    folder.mkdir(exist_ok=True)
    path = folder / datetime.datetime.now(datetime.timezone.utc).strftime("rear_%Y%m%d_%H%M%SZ.csv")
    print(path, flush=True)
    rows = []
    start = time.monotonic()
    with path.open("x", newline="") as out:
        w = csv.writer(out)
        w.writerow(["elapsed_s", "status", "resolution", "receive_fps_2s", "age_ms", "reconnects",
                    "sample_jpeg_bytes", "received_utc"])
        for i in range(61):
            time.sleep(max(0, start + i - time.monotonic()))
            frame = sample()
            row = [round(time.monotonic() - start, 3)] + frame
            w.writerow(row)
            out.flush()
            rows.append(row)
            if i % 10 == 0 or row[1] != "LIVE":
                print(row, flush=True)
            if row[1] == "Video off":
                break
    live = [r for r in rows if r[1] == "LIVE"]
    print(len(live), "live of", len(rows), "samples.", len({r[7] for r in live}), "distinct timestamps")
    for res in sorted({r[2] for r in live}):
        print(res)
        for col, label in [(3, "FPS"), (4, "Age (ms)"), (5, "Reconnects"), (6, "Bytes")]:
            vals = [r[col] for r in live if r[2] == res]
            print(label, "min/mean/max", min(vals), round(statistics.mean(vals), 2), max(vals))


if __name__ == "__main__":
    main()
