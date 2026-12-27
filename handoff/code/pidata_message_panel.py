#!/usr/bin/env python3
"""PiData 32x16 HUB75 message panel. Preview-only by default.

Install Pillow in the Python environment. For --hardware, first install and
test hzeller/rpi-rgb-led-matrix Python bindings for your Pi/adapter.

Examples:
  python3 pidata_message_panel.py
  python3 pidata_message_panel.py --bind 192.168.50.1
  sudo python3 pidata_message_panel.py --hardware --bind 192.168.50.1

Local trusted LAN only; HTTP Basic authentication is not encryption.
"""
import argparse
import base64
import hmac
import io
import json
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 32, 16
PORT = 8088
MIN_SPEED, MAX_SPEED = 8, 50
MAX_TEXT = 120

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>PiData | Message Panel</title><style>
:root{color-scheme:dark;font-family:system-ui, sans-serif;background:#101419;color:#edf1f4}
*{box-sizing:border-box}body{margin:0}main{max-width:670px;margin:0 auto;padding:32px 18px 56px}
header{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:24px}
h1{font-size:29px;margin:0;letter-spacing:-1px}header p{font-size:13px;color:#a8b5bd;margin:5px 0 0}
#mode{font-size:12px;border:1px solid #50636b;color:#b5d6d2;border-radius:6px;padding:6px 9px;white-space:nowrap}
.panel{background:#191f25;border:1px solid #303940;border-radius:14px;overflow:hidden;margin-bottom:18px}
.preview{background:#080a0c;border:1px solid #303531;margin:14px;border-radius:7px;padding:10px;position:relative}
.preview img{width:100%;aspect-ratio:2/1;display:block;image-rendering:pixelated;object-fit:contain}
.controls{padding:19px}label{display:block;font-weight:600;font-size:14px;margin-bottom:8px}
textarea{display:block;width:100%;background:#10151a;color:#edf1f4;border:1px solid #48565d;border-radius:8px;padding:12px;font:inherit;resize:vertical;min-height:85px}
.count{color:#98a9b3;font-size:12px;text-align:right;margin:5px 0 20px}
.settings{display:grid;grid-template-columns:1fr 1fr;gap:20px;margin-bottom:22px}
input[type=range]{width:100%;accent-color:#63d8b3;display:block}input[type=color]{width:100%;height:37px;border:1px solid #48565d;border-radius:6px;background:#10151a}
output{font-size:12px;color:#aebdc4;display:block;margin-top:4px}
.actions{display:flex;gap:10px}button{font:inherit;font-weight:650;min-height:45px;padding:10px 16px;border-radius:8px;border:1px solid #45545b;cursor:pointer;background:#242e35;color:#edf1f4}
button.primary{flex:1;background:#6ad9b4;color:#10221d;border-color:#6ad9b4}
button:disabled{opacity:.5;cursor:wait}button:focus-visible,input:focus-visible,textarea:focus-visible{outline:2px solid #6ad9b4;outline-offset:2px}
#status{font-size:13px;color:#aebdc4;min-height:20px;margin:12px 0 0;overflow-wrap:anywhere}
@media(max-width:400px){main{padding:23px 12px}.settings{gap:14px}h1{font-size:24px}}
</style></head><body><main>
<header><div><h1>PiData Message Panel</h1><p>32 × 16 RGB matrix</p></div><span id="mode">Connecting</span></header>
<section class="panel" aria-label="Live panel preview"><div class="preview"><img id="preview" alt="Live LED matrix preview" src="/preview.png"></div></section>
<section class="panel"><form class="controls" id="form">
<label for="message">Message</label><textarea id="message" maxlength="120" placeholder="Type a message to scroll..." rows="3" required></textarea>
<div class="count"><span id="count">0</span>/120</div>
<div class="settings">
<div><label for="color">Text color</label><input type="color" id="color" value="#ffab40"></div>
<div><label for="speed">Scroll speed</label><input type="range" id="speed" min="8" max="50" value="18"><output id="speedval">18 px/s</output></div>
<div><label for="brightness">Brightness</label><input type="range" id="brightness" min="5" max="50" value="25"><output id="brightval">25%</output></div>
<div></div>
</div>
<div class="actions"><button class="primary" id="send" type="submit">Display message</button><button id="clear" type="button">Clear panel</button></div>
<p id="status" role="status" aria-live="polite"></p></form></section>
</main><script>
const $=id=>document.getElementById(id);
const msg=$('message'), speed=$('speed'), bright=$('brightness'), color=$('color'), status=$('status');
function labels(){ $('count').textContent=msg.value.length; $('speedval').textContent=speed.value+' px/s'; $('brightval').textContent=bright.value+'%';}
for (const el of [msg,speed,bright]) el.addEventListener('input',labels);
async function state(){const r=await fetch('/api/state',{cache:'no-store'}); if(!r.ok)throw Error('Could not get panel state');return r.json();}
async function init(){try{const s=await state();msg.value=s.message;speed.value=s.speed;bright.value=s.brightness;color.value=s.color;$('mode').textContent=s.hardware?'Hardware':'Preview only';labels();status.textContent=s.message?'Currently scrolling a message.':'Panel is blank.';}catch(e){status.textContent=e.message;}}
async function send(clear){$('send').disabled=$('clear').disabled=true;try{
 const payload={message:clear?'':msg.value.trim(),color:color.value,speed:Number(speed.value),brightness:Number(bright.value)};
 const r=await fetch('/api/message',{method:'POST',headers:{'Content-Type':'application/json','X-PiData-Request':'1'},body:JSON.stringify(payload)});
 const s=await r.json();if(!r.ok)throw Error(s.error||'Unable to update panel');
 if(clear)msg.value='';labels();status.textContent=clear?'Panel cleared.':'Message sent to '+(s.hardware?'panel.':'preview.');
 }catch(e){status.textContent=e.message;}finally{$('send').disabled=$('clear').disabled=false;}}
$('form').addEventListener('submit',e=>{e.preventDefault();send(false)});
$('clear').addEventListener('click',()=>send(true));
const image=$('preview');function refresh(){setTimeout(()=>{image.src='/preview.png?t='+Date.now()},120)}
image.onload=refresh;image.onerror=refresh;if(image.complete)refresh();init();
</script></body></html>"""


def validate(data):
    """Reject invalid control values; do not render raw HTML or commands."""
    if not isinstance(data, dict):
        raise ValueError("Expected an object.")
    message = data.get("message", "")
    if not isinstance(message, str):
        raise ValueError("Message must be text.")
    message = " ".join(message.strip().split())
    if len(message) > MAX_TEXT or not all(32 <= ord(c) <= 126 for c in message):
        raise ValueError("Use up to 120 printable ASCII characters.")
    color = data.get("color", "#ffab40")
    if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError("Select a valid RGB color.")
    speed = data.get("speed", 18)
    brightness = data.get("brightness", 25)
    if type(speed) is not int or not MIN_SPEED <= speed <= MAX_SPEED:
        raise ValueError("Speed must be 8–50 pixels per second.")
    if type(brightness) is not int or not 5 <= brightness <= 50:
        raise ValueError("Brightness must be 5–50%.")
    return dict(message=message, color=color.lower(), speed=speed, brightness=brightness)


def make_font():
    # Use Pillow's bundled font so no external font file is necessary.
    try:
        return ImageFont.load_default(size=13)
    except TypeError:  # Older Pillow on Raspberry Pi OS
        return ImageFont.load_default()


def text_strip(message, color, font):
    if not message:
        return Image.new("RGB", (1, HEIGHT))
    left, top, right, bottom = font.getbbox(message)
    strip = Image.new("RGB", (max(1, right-left), HEIGHT))
    draw = ImageDraw.Draw(strip)
    y = (HEIGHT - (bottom-top)) // 2 - top
    draw.text((-left, y), message, font=font, fill=color)
    # Guarantee the full text is visible vertically on very old font builds.
    return strip


def encode_preview(frame, brightness):
    # Actual brightness is hardware PWM; scale preview pixels as an approximation.
    frame = frame.point(lambda p: round(p * brightness / 100))
    out = io.BytesIO()
    frame.save(out, format="PNG")
    return out.getvalue()


class Controller:
    def __init__(self, matrix=None):
        self.matrix = matrix
        self.canvas = matrix.CreateFrameCanvas() if matrix else None
        self.font = make_font()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.state = validate({})
        self.revision = 0
        self.preview = encode_preview(Image.new("RGB", (WIDTH, HEIGHT)), 25)
        self.thread = threading.Thread(target=self.run, name="matrix-renderer", daemon=True)
        self.error = None

    def set_message(self, settings):
        with self.lock:
            self.state = settings.copy()
            self.revision += 1

    def get_state(self):
        with self.lock:
            return dict(self.state, hardware=self.matrix is not None, renderer_error=self.error)

    def run(self):
        revision = -1
        origin = time.monotonic()
        last_preview = 0
        last_x = None
        try:
            while not self.stop.is_set():
                now = time.monotonic()
                with self.lock:
                    current = self.state.copy()
                    changed = self.revision != revision
                    revision = self.revision
                if changed:
                    origin = now
                    strip = text_strip(current["message"], current["color"], self.font)
                    last_x = None
                    if self.matrix:
                        self.matrix.brightness = current["brightness"]
                x = WIDTH - int((now-origin) * current["speed"]) % (WIDTH + strip.width + 8)
                if not current["message"]:
                    x = WIDTH
                if x != last_x:
                    frame = Image.new("RGB", (WIDTH, HEIGHT))
                    if current["message"]:
                        frame.paste(strip, (x, 0))  # PIL clips the strip at panel edges.
                    if self.matrix:
                        self.canvas.SetImage(frame)
                        self.canvas = self.matrix.SwapOnVSync(self.canvas)
                    last_x = x
                if changed or now - last_preview >= 0.10:
                    png = encode_preview(frame, current["brightness"])
                    with self.lock:
                        self.preview = png
                    last_preview = now
                self.stop.wait(1/30)
        except Exception as error:
            with self.lock:
                self.error = str(error)
                self.preview = encode_preview(Image.new("RGB", (WIDTH, HEIGHT)), 25)
            print("Renderer error:", error, flush=True)
            self.stop.set()
        finally:
            if self.matrix:
                self.matrix.Clear()


def make_handler(controller, password=None):
    expected = None if password is None else "Basic " + base64.b64encode(
        ("pidata:" + password).encode("utf-8")).decode("ascii")

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def authenticated(self):
            if expected is None or hmac.compare_digest(
                    self.headers.get("Authorization", "").encode(), expected.encode()):
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="PiData Panel"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def reply(self, code, content_type, body):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def respond_json(self, code, obj):
            self.reply(code, "application/json; charset=utf-8", json.dumps(obj).encode())

        def do_GET(self):
            if not self.authenticated():
                return
            path = urlsplit(self.path).path
            if path == "/":
                self.reply(200, "text/html; charset=utf-8", PAGE.encode())
            elif path == "/api/state":
                self.respond_json(200, controller.get_state())
            elif path == "/preview.png":
                with controller.lock:
                    frame = controller.preview
                self.reply(200, "image/png", frame)
            else:
                self.respond_json(404, {"error": "Not found"})

        def do_POST(self):
            if not self.authenticated():
                return
            if urlsplit(self.path).path != "/api/message":
                self.respond_json(404, {"error": "Not found"})
                return
            # Require JSON and a custom same-origin browser request header.
            if (self.headers.get("X-PiData-Request") != "1" or
                    self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json"):
                self.respond_json(415, {"error": "Expected a PiData JSON request"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096:
                    raise ValueError("Invalid request length.")
                settings = validate(json.loads(self.rfile.read(length)))
            except (ValueError, TypeError, UnicodeError) as error:
                self.respond_json(400, {"error": str(error)})
                return
            if controller.get_state()["renderer_error"]:
                self.respond_json(503, {"error": "Panel renderer stopped; check terminal."})
                return
            controller.set_message(settings)
            self.respond_json(200, controller.get_state())

        def log_message(self, format, *args):
            # Keep the terminal quiet while the web page polls the preview.
            pass

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1", help="PiData LAN address (default: loopback)")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--hardware", action="store_true", help="Drive a connected HUB75 panel")
    parser.add_argument("--mapping", default="adafruit-hat",
                        help="rgbmatrix hardware mapping for your actual adapter")
    parser.add_argument("--gpio-slowdown", type=int, default=4)
    args = parser.parse_args()

    password = os.environ.get("PIDATA_PANEL_PASSWORD")
    if args.bind not in ("127.0.0.1", "localhost", "::1") and not password:
        password = secrets.token_urlsafe(12)

    matrix = None
    if args.hardware:
        try:
            from rgbmatrix import RGBMatrix, RGBMatrixOptions
        except ImportError:
            parser.exit(1, "Install and verify the rgbmatrix Python bindings first.\n")
        options = RGBMatrixOptions()
        options.rows, options.cols = HEIGHT, WIDTH
        options.chain_length = options.parallel = 1
        options.hardware_mapping = args.mapping
        options.gpio_slowdown = args.gpio_slowdown
        options.brightness = 25
        # Retain the library's default privilege-dropping behavior.
        matrix = RGBMatrix(options=options)

    controller = Controller(matrix)
    try:
        server = ThreadingHTTPServer((args.bind, args.port), make_handler(controller, password))
    except Exception:
        if matrix:
            matrix.Clear()
        raise
    controller.thread.start()
    print(f"PiData message panel: http://{args.bind}:{args.port}", flush=True)
    print("Mode:", "HUB75 hardware" if matrix else "browser preview only", flush=True)
    if password:
        print(f"Browser username: pidata\nBrowser password: {password}", flush=True)
    print("Press Ctrl+C to stop. Keep this HTTP service on a trusted local network.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        controller.stop.set()
        controller.thread.join(timeout=3)
        if matrix:
            matrix.Clear()


if __name__ == "__main__":
    main()
