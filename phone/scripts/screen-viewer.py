#!/usr/bin/env python3
"""Minimal live screen viewer for the Emuly clone phone (port 8901).

Polls the runner's /screenshot endpoint for the live screen and proxies
taps, swipes, typed text and Back/Home to the runner API on
127.0.0.1:8790, same-origin (the runner sends no CORS headers).

Run:
    nohup python3 phone/scripts/screen-viewer.py > /tmp/screen-viewer.log 2>&1 &
Open:
    https://effective-sniffle-774p7pvx6xppf94v-8901.app.github.dev/
"""

import json
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RUNNER = "http://127.0.0.1:8790"
PORT = 8901

HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Clone Phone - Live Screen</title>
<style>
  body { margin: 0; background: #111; color: #eee; font-family: system-ui, sans-serif; text-align: center; }
  h1 { font-size: 16px; margin: 10px 0 4px; }
  #status { font-size: 13px; color: #9d9; margin: 2px 0 8px; min-height: 18px; }
  #phone { height: 78vh; max-width: 96vw; border: 2px solid #444; border-radius: 18px; background: #000; touch-action: none; cursor: pointer; }
  .row { margin: 8px 0; }
  button { font-size: 15px; padding: 8px 16px; margin: 0 4px; border-radius: 8px; border: 1px solid #555; background: #222; color: #eee; cursor: pointer; }
  button:active { background: #444; }
  input[type=text] { font-size: 15px; padding: 8px; width: 280px; border-radius: 8px; border: 1px solid #555; background: #222; color: #eee; }
</style>
</head>
<body>
<h1>Clone Phone - Live Screen</h1>
<div id="status">Connecting...</div>
<img id="phone" alt="Phone screen" draggable="false">
<div class="row">
  <button id="back">Back</button>
  <button id="home">Home</button>
  <button id="refresh">Refresh</button>
</div>
<div class="row">
  <input id="text" type="text" placeholder="Type text to send to the phone..." autocomplete="off">
  <button id="send">Send text</button>
</div>
<script>
const img = document.getElementById('phone');
const statusEl = document.getElementById('status');
let shotScale = 0.5; // device px per screenshot px (runner sends x-screenshot-scale)
async function shot() {
  try {
    const r = await fetch('/api/shot?t=' + Date.now());
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const sc = parseFloat(r.headers.get('x-screenshot-scale') || '0.5');
    if (sc > 0) shotScale = sc;
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    img.onload = () => { URL.revokeObjectURL(url); };
    img.src = url;
    statusEl.textContent = 'Live - updated ' + new Date().toLocaleTimeString();
    statusEl.style.color = '#9d9';
  } catch (e) {
    statusEl.textContent = 'Screen update failed (' + e.message + ') - retrying...';
    statusEl.style.color = '#f99';
  }
}
setInterval(shot, 1000);
shot();
async function post(path, body) {
  const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok || j.ok === false) throw new Error((j && j.error) || ('HTTP ' + r.status));
  return j;
}
function phoneXY(e) {
  const r = img.getBoundingClientRect();
  const x = Math.round((e.clientX - r.left) / r.width * img.naturalWidth / shotScale);
  const y = Math.round((e.clientY - r.top) / r.height * img.naturalHeight / shotScale);
  return { x, y };
}
let down = null;
img.addEventListener('pointerdown', e => { down = phoneXY(e); img.setPointerCapture(e.pointerId); });
img.addEventListener('pointerup', async e => {
  if (!down) return;
  const up = phoneXY(e);
  const dx = up.x - down.x, dy = up.y - down.y;
  const dist = Math.hypot(dx, dy);
  const was = down; down = null;
  try {
    if (dist < 12) { await post('/api/tap', { x: up.x, y: up.y }); statusEl.textContent = 'Tap (' + up.x + ', ' + up.y + ')'; }
    else { await post('/api/swipe', { x1: was.x, y1: was.y, x2: up.x, y2: up.y, ms: 300 }); statusEl.textContent = 'Swipe (' + was.x + ', ' + was.y + ') -> (' + up.x + ', ' + up.y + ')'; }
    setTimeout(shot, 350);
  } catch (err) { statusEl.textContent = 'Input failed: ' + err.message; statusEl.style.color = '#f99'; }
});
document.getElementById('back').onclick = async () => { try { await post('/api/key', { key: 'back' }); setTimeout(shot, 350); } catch (e) { statusEl.textContent = 'Back failed: ' + e.message; } };
document.getElementById('home').onclick = async () => { try { await post('/api/key', { key: 'home' }); setTimeout(shot, 350); } catch (e) { statusEl.textContent = 'Home failed: ' + e.message; } };
document.getElementById('refresh').onclick = shot;
async function sendText() {
  const box = document.getElementById('text');
  const text = box.value;
  if (!text) return;
  try { await post('/api/text', { text }); box.value = ''; statusEl.textContent = 'Text sent'; setTimeout(shot, 350); }
  catch (e) { statusEl.textContent = 'Text failed: ' + e.message; }
}
document.getElementById('send').onclick = sendText;
document.getElementById('text').addEventListener('keydown', e => { if (e.key === 'Enter') sendText(); });
</script>
</body>
</html>
"""

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, HTML, "text/html; charset=utf-8")
        elif path == "/api/shot":
            try:
                with urllib.request.urlopen(RUNNER + "/screenshot?scale=0.5", timeout=20) as r:
                    self._send(200, r.read(), "image/png",
                             {"x-screenshot-scale": r.headers.get("x-screenshot-scale") or "0.5"})
            except Exception as e:
                self._send(502, json.dumps({"ok": False, "error": str(e)}))
        elif path == "/health":
            self._send(200, json.dumps({"ok": True, "viewer": True}))
        else:
            self._send(404, json.dumps({"ok": False, "error": "not found"}))

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        routes = {"/api/tap": "/tap", "/api/swipe": "/swipe", "/api/text": "/text", "/api/key": "/key"}
        if path not in routes:
            self._send(404, json.dumps({"ok": False, "error": "not found"}))
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b"{}"
        try:
            req = urllib.request.Request(RUNNER + routes[path], data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                self._send(r.status, r.read(), r.headers.get_content_type())
        except urllib.error.HTTPError as e:
            self._send(e.code, e.read())
        except Exception as e:
            self._send(502, json.dumps({"ok": False, "error": str(e)}))

if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"screen viewer listening on 0.0.0.0:{PORT}, proxying runner {RUNNER}", flush=True)
    server.serve_forever()
