#!/usr/bin/env python3
"""Live screen viewer for the Emuly clone phone (port 8901).

The viewer serves the phone screen as smooth video: it relays the runner's
direct H.264 stream (the /stream WebSocket on 127.0.0.1:8791) to browsers
over a same-origin WebSocket (/live), and the browser decodes it with
WebCodecs (VideoDecoder) onto a canvas. Taps, swipes, typed text and
Back/Home keep working through the existing /api/* proxies, and /api/shot
keeps serving PNG screenshots: it is the fallback when the video stream is
unavailable, and the endpoint the Noman Phone space checks to decide
whether the phone is up.

The direct stream needs a signed ticket. The viewer mints one from the
phone key in phone/.direct-key (read at runtime, never sent to the browser,
never committed) and holds a single shared upstream connection, so the
runner's viewer and upgrade limits are never hit. Upstream control
messages (ack / ping / keyframe) must be compact JSON with no
spaces: the runner matches them with a plain string prefix.

Run:
    nohup python3 phone/scripts/screen-viewer.py > /tmp/screen-viewer.log 2>&1 &
Open:
    https://effective-sniffle-774p7pvx6xppf94v-8901.app.github.dev/
"""

import base64
import hashlib
import hmac as hmac_mod
import io
import json
import os
import secrets
import socket
import struct
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_shot_cache = {"t": 0.0, "data": b"", "scale": "0.5"}
_shot_lock = threading.Lock()
RUNNER = "http://127.0.0.1:8790"
DIRECT_HOST = "127.0.0.1"
DIRECT_PORT = 8791
PORT = 8901
KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".direct-key")
KEY_LABEL = b"emuly-direct-ticket-v1"
ORIGIN = "http://localhost"
TICKET_TTL_MS = 30_000
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class WSConn:
    """A minimal WebSocket connection over a raw socket (stdlib only).

    mask_out=True for a client (frames to the server must be masked),
    False for a server (frames to the browser are unmasked). Incoming
    ping frames are answered with pong automatically; fragmented messages
    are reassembled. Partial reads survive socket timeouts: bytes already
    received stay buffered, so a later read continues the same message.
    """

    def __init__(self, sock, *, mask_out):
        self.sock = sock
        self.mask_out = mask_out
        self.buf = bytearray()
        self.open = True

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("socket closed")
            self.buf.extend(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def read_message(self):
        """Return (opcode, payload) for one complete message."""
        msg_op = None
        msg = bytearray()
        while True:
            b0, b1 = self._read(2)
            fin = b0 & 0x80
            op = b0 & 0x0F
            masked = b1 & 0x80
            ln = b1 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if masked else None
            payload = self._read(ln) if ln else b""
            if mask:
                payload = bytes(c ^ mask[i & 3] for i, c in enumerate(payload))
            if op == 9:  # ping -> pong
                self.send_message(10, payload)
                continue
            if op == 8:  # close
                self.open = False
                raise ConnectionError("websocket closed by peer")
            if op == 0:  # continuation
                msg.extend(payload)
                if fin:
                    return msg_op, bytes(msg)
                continue
            if fin:
                return op, payload
            msg_op = op
            msg.extend(payload)

    def send_message(self, opcode, payload):
        ln = len(payload)
        head = bytearray([0x80 | opcode])
        flag = 0x80 if self.mask_out else 0
        if ln < 126:
            head.append(flag | ln)
        elif ln < 65536:
            head.append(flag | 126)
            head += struct.pack(">H", ln)
        else:
            head.append(flag | 127)
            head += struct.pack(">Q", ln)
        if self.mask_out:
            mask = os.urandom(4)
            head += mask
            payload = bytes(c ^ mask[i & 3] for i, c in enumerate(payload))
        self.sock.sendall(bytes(head) + payload)

    def close(self):
        self.open = False
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class _ClientSlot:
    """One browser watching /live. Holds only the newest packet, so a slow
    browser never makes the relay (or other browsers) lag: stale frames
    are dropped instead of queued."""

    def __init__(self):
        self.lock = threading.Lock()
        self.event = threading.Event()
        self.latest = None
        self.alive = True

    def push(self, opcode, payload):
        with self.lock:
            self.latest = (opcode, payload)
        self.event.set()

    def take(self):
        with self.lock:
            item = self.latest
            self.latest = None
        self.event.clear()
        return item


class StreamRelay:
    """One shared upstream connection to the runner's /stream, fanned out
    to every browser on /live. Reconnects with a fresh ticket on any
    failure, with backoff."""

    def __init__(self):
        self.quality = os.environ.get("STREAM_QUALITY", "auto")
        self.clients = set()
        self.clients_lock = threading.Lock()
        self.up_lock = threading.Lock()
        self.up = None
        self.stop = False
        self.key = None
        self.codespace = None
        self.latest_config = None   # last H.264 config (SPS/PPS), for browsers joining /live late
        self.latest_keyframe = None  # last keyframe, so a new browser paints at once
        self._load_key()

    def _load_key(self):
        try:
            parts = open(KEY_FILE).read().split()
            if len(parts) >= 2 and len(parts[0]) == 64:
                self.key, self.codespace = parts[0], parts[1]
            else:
                print("relay: phone key file has an unexpected format", flush=True)
        except OSError as e:
            print("relay: cannot read phone key file: %s" % e, flush=True)

    def mint_ticket(self, quality):
        exp = int(time.time() * 1000) + TICKET_TTL_MS
        payload = {
            "codespace": self.codespace,
            "origin": ORIGIN,
            "nonce": secrets.token_urlsafe(24),
            "exp": exp,
            "quality": quality,
        }
        part = _b64url(json.dumps(payload, separators=(",", ":")).encode())
        tkey = hmac_mod.new(bytes.fromhex(self.key), KEY_LABEL, hashlib.sha256).digest()
        sig = _b64url(hmac_mod.new(tkey, part.encode(), hashlib.sha256).digest())
        return part + "." + sig

    def _read_http_headers(self, conn):
        while True:
            idx = conn.buf.find(b"\r\n\r\n")
            if idx != -1:
                head = bytes(conn.buf[:idx])
                del conn.buf[:idx + 4]
                return head
            chunk = conn.sock.recv(4096)
            if not chunk:
                raise ConnectionError("EOF during handshake")
            conn.buf.extend(chunk)

    def connect_upstream(self):
        ticket = self.mint_ticket(self.quality)
        sock = socket.create_connection((DIRECT_HOST, DIRECT_PORT), timeout=10)
        conn = WSConn(sock, mask_out=True)
        ws_key = base64.b64encode(os.urandom(16)).decode()
        req = "\r\n".join([
            "GET /stream?audio=1&ticket=%s&quality=%s HTTP/1.1" % (ticket, self.quality),
            "Host: %s:%d" % (DIRECT_HOST, DIRECT_PORT),
            "Upgrade: websocket",
            "Connection: Upgrade",
            "Sec-WebSocket-Key: " + ws_key,
            "Sec-WebSocket-Version: 13",
            "Origin: " + ORIGIN,
            "", "",
        ])
        sock.sendall(req.encode())
        sock.settimeout(10)
        head = self._read_http_headers(conn)
        status = head.decode("utf-8", "replace").splitlines()[0] if head else ""
        if " 101 " not in status:
            raise ConnectionError("stream handshake failed: " + status)
        # NOTE: never send {"type": "presence"} upstream: the runner hub passes every non-ping
        # message to controlMessage(), which throws for "presence" and the hub closes this viewer.
        self._up_send_json(conn, {"type": "ping", "time": int(time.time() * 1000)})
        return conn

    def _up_send_json(self, conn, obj):
        data = json.dumps(obj, separators=(",", ":")).encode()
        with self.up_lock:
            conn.send_message(1, data)

    def forward_upstream(self, obj):
        """Send a browser control message (ping / keyframe) up."""
        with self.up_lock:
            conn = self.up
        if conn is None:
            return
        try:
            self._up_send_json(conn, obj)
        except Exception:
            pass

    def set_quality(self, quality):
        if quality not in ("auto", "sharp", "saver", "native"):
            return
        if quality == self.quality:
            return
        self.quality = quality
        print("relay: quality -> %s (reconnecting upstream)" % quality, flush=True)
        with self.up_lock:
            conn = self.up
        if conn is not None:
            conn.close()

    def add_client(self, slot):
        with self.clients_lock:
            self.clients.add(slot)

    def remove_client(self, slot):
        with self.clients_lock:
            self.clients.discard(slot)

    def broadcast(self, opcode, payload):
        with self.clients_lock:
            clients = list(self.clients)
        for slot in clients:
            if slot.alive:
                slot.push(opcode, payload)

    def upstream_ok(self):
        with self.up_lock:
            return self.up is not None and self.up.open

    def run(self):
        backoff = 1.0
        while not self.stop:
            if not self.key:
                time.sleep(5)
                continue
            try:
                conn = self.connect_upstream()
            except Exception as e:
                print("relay: %s connect failed: %s" % (time.strftime("%H:%M:%S"), e), flush=True)
                if "429" in str(e):
                    time.sleep(30)
                    backoff = 5.0
                else:
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 5.0)
                continue
            backoff = 1.0
            with self.up_lock:
                self.up = conn
            print("relay: %s upstream connected quality=%s" % (time.strftime("%H:%M:%S"), self.quality), flush=True)
            last_ping = time.time()
            last_pkt = time.time()
            last_keyreq = 0
            try:
                conn.sock.settimeout(1.0)
                while not self.stop:
                    try:
                        opcode, payload = conn.read_message()
                    except socket.timeout:
                        now = time.time()
                        if now - last_ping >= 5:
                            last_ping = now
                            try:
                                self._up_send_json(conn, {"type": "ping", "time": int(now * 1000)})
                            except Exception:
                                break
                        if now - last_pkt >= 3 and now - last_keyreq >= 3:
                            last_keyreq = now
                            try:
                                self._up_send_json(conn, {"type": "keyframe"})
                            except Exception:
                                break
                        continue
                    if opcode == 1:  # text: pong / replay / clipboard
                        self.broadcast(1, payload)
                    elif opcode == 2:  # binary video packet
                        last_pkt = time.time()
                        # Remember the config + latest keyframe: a browser joining /live
                        # later missed the config the hub sent at connect, and without it
                        # it can never configure its decoder.
                        if payload:
                            if payload[0] & 2:
                                self.latest_config = payload
                            elif payload[0] & 1:
                                self.latest_keyframe = payload
                        if len(payload) >= 17 and not (payload[0] & 2):
                            # Ack every frame at once: the runner holds
                            # back frames until it sees the ack.
                            pts = struct.unpack(">Q", payload[1:9])[0]
                            try:
                                self._up_send_json(conn, {"type": "ack", "pts": pts})
                            except Exception:
                                break
                        self.broadcast(2, payload)
            except Exception as e:
                print("relay: %s upstream error: %s" % (time.strftime("%H:%M:%S"), e), flush=True)
            finally:
                with self.up_lock:
                    if self.up is conn:
                        self.up = None
                conn.close()
            time.sleep(1.0)


RELAY = StreamRelay()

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
<canvas id="phone" width="360" height="720" role="img" aria-label="Phone screen"></canvas>
<div class="row">
  <button id="back">Back</button>
  <button id="home">Home</button>
  <button id="refresh">Refresh</button>
  <button id="sound">Sound: Off</button>
</div>
<div class="row">
  <input id="text" type="text" placeholder="Type text to send to the phone..." autocomplete="off">
  <button id="send">Send text</button>
</div>
<script>
"use strict";
const canvas = document.getElementById('phone');
const ctx = canvas.getContext('2d');
const statusEl = document.getElementById('status');
const STALE_FRAME_MS = 1000;
const DECODE_LIMIT = 2;
const FIRST_FRAME_WAIT_MS = 8000;

let shotScale = 0.5; // device px per screenshot px (runner x-screenshot-scale header)
let deviceW = 720, deviceH = 1440; // full device pixels, from /api/shot
let frameW = 360, frameH = 720; // current displayed frame, px
let frameScale = 0.5; // device px per displayed-frame px
let videoMode = false;
let quality = new URLSearchParams(location.search).get('quality') || 'auto';
let saverSent = false;

let ws = null, wsWatchdog = null, wsRetryTimer = null, wsRetryDelay = 1000;
let decoder = null, decoderCodec = null;
let needKey = false, keyAskedAt = 0, acceptFramesAfter = 0;
let offset = 0, calibrated = false;
let sent = new Map(); // pts -> { sent, receivedAt, replay }
let replayLeft = 0, replayPaint = 0;
let painted = false, firstFrameAt = 0, lastMsgAt = 0;
let frames = 0, tick = performance.now(), fps = 0, delayMs = 0;
let held = null, socketPainted = false;
let pollTimer = null;

function liveText() {
  const t = new Date().toLocaleTimeString();
  statusEl.textContent = (videoMode && fps > 0)
    ? 'Live - updated ' + t + ' \u00b7 ' + fps + ' fps'
    : 'Live - updated ' + t;
}
function paintBitmap(bmp, w, h, scale) {
  if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
  ctx.drawImage(bmp, 0, 0);
  if (bmp.close) bmp.close();
  frameW = w; frameH = h; frameScale = scale;
  liveText();
}
let shotBusy = false;
async function shot() {
  if (shotBusy) return; shotBusy = true;
  try { return await shotOnce(); } finally { shotBusy = false; }
}
async function shotOnce() {
  try {
    const r = await fetch('/api/shot?t=' + Date.now());
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const sc = parseFloat(r.headers.get('x-screenshot-scale') || '0.5');
    if (!(sc > 0) || !isFinite(sc)) return;
    const bmp = await createImageBitmap(await r.blob());
    if (videoMode) { if (bmp.close) bmp.close(); return; }
    shotScale = sc;
    deviceW = Math.round(bmp.width / sc);
    deviceH = Math.round(bmp.height / sc);
    paintBitmap(bmp, bmp.width, bmp.height, sc);
  } catch (e) { /* keep the last frame; the next poll retries */ }
}

// Phone audio: scrcpy Opus packets arrive on the same /live socket
// (flags bit 4). They used to be dropped, so the viewer was silent.
// Decoded with WebCodecs AudioDecoder and played via WebAudio.
// Autoplay rules require a user tap, hence the Sound button.
let audioCtx = null, audioDec = null, audioOn = false, audioNext = 0;
let audioPackets = 0, audioBytes = 0, audioLevel = 0;
window.__audioStats = () => ({on: audioOn, packets: audioPackets,
  bytes: audioBytes, level: audioLevel,
  ctx: audioCtx ? audioCtx.state : 'none'});
function setSoundLabel() {
  document.getElementById('sound').textContent =
    'Sound: ' + (audioOn ? 'On' : 'Off');
}
function ensureAudio() {
  if (audioCtx) return true;
  try {
    audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (typeof AudioDecoder === 'undefined') return false;
    audioDec = new AudioDecoder({
      output: (frame) => {
        try {
          const ch = frame.numberOfChannels, n = frame.numberOfFrames;
          const buf = audioCtx.createBuffer(ch, n, frame.sampleRate);
          let peak = 0;
          for (let c = 0; c < ch; c++) {
            const d = buf.getChannelData(c);
            frame.copyTo(d, {planeIndex: c});
            for (let i = 0; i < n; i += 16)
              peak = Math.max(peak, Math.abs(d[i]));
          }
          audioLevel = peak;
          const src = audioCtx.createBufferSource();
          src.buffer = buf; src.connect(audioCtx.destination);
          const t = Math.max(audioCtx.currentTime + 0.03, audioNext);
          src.start(t); audioNext = t + buf.duration;
        } catch (e) { /* keep video/touch alive */ }
        frame.close();
      },
      error: () => { audioDec = null; }
    });
    audioDec.configure({codec: 'opus', sampleRate: 48000,
                        numberOfChannels: 2});
    return true;
  } catch (e) { return false; }
}
function decodeAudio(packet) {
  audioPackets++; audioBytes += packet.data.length;
  if (audioOn && audioPackets % 50 === 0) document.getElementById('sound').textContent = 'Sound: On (' + audioPackets + ' pkts)';
  if (!audioOn || !audioDec || packet.config) return;
  try {
    audioDec.decode(new EncodedAudioChunk({
      type: 'key', timestamp: packet.pts, data: packet.data}));
  } catch (e) { /* drop packet, never break video */ }
}
document.getElementById('sound').addEventListener('click', async () => {
  if (!audioOn) {
    if (!ensureAudio()) {
      document.getElementById('sound').textContent = 'Sound: N/A';
      return;
    }
    await audioCtx.resume();
    // Screenshot-polling clients (no WebCodecs video) have no /live
    // socket, so no audio would ever arrive. Open one just for audio;
    // video packets on it are ignored. Only if main socket is silent.
    setTimeout(() => {
      if (audioOn && audioPackets === 0 && !window.__audioWs) {
        const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
        const ws = new WebSocket(proto + '//' + location.host + '/live');
        ws.binaryType = 'arraybuffer'; window.__audioWs = ws;
        ws.onmessage = (ev) => {
          const pkt = videoPacket(ev.data);
          if (pkt && pkt.audio) decodeAudio(pkt);
        };
        ws.onclose = () => { window.__audioWs = null; };
      }
    }, 1500);
    audioNext = 0; audioOn = true;
  } else {
    audioOn = false;
    if (audioCtx) await audioCtx.suspend();
  }
  setSoundLabel();
});
function videoPacket(buf) {
  if (buf.byteLength <= 17 || buf.byteLength > 8 * 1024 * 1024 + 17) throw new Error('Invalid video packet');
  const view = new DataView(buf);
  if (view.getUint8(0) > 7) throw new Error('Invalid flags');
  const pts = Number(view.getBigUint64(1));
  const sentAt = view.getFloat64(9);
  if (!isFinite(sentAt) || !Number.isSafeInteger(pts)) throw new Error('Invalid timestamp');
  return { key: !!(view.getUint8(0) & 1), config: !!(view.getUint8(0) & 2), audio: !!(view.getUint8(0) & 4),
    pts, sent: sentAt, data: new Uint8Array(buf, 17) };
}
function avcCodec(data) {
  for (let i = 0; i + 7 < data.length; i++) {
    let start = -1;
    if (data[i] === 0 && data[i + 1] === 0 && data[i + 2] === 1) start = i + 3;
    else if (data[i] === 0 && data[i + 1] === 0 && data[i + 2] === 0 && data[i + 3] === 1) start = i + 4;
    if (start !== -1 && (data[start] & 31) === 7) {
      return 'avc1.' + Array.from(data.subarray(start + 1, start + 4), n => n.toString(16).padStart(2, '0')).join('');
    }
  }
  throw new Error('Missing H.264 configuration');
}
function avcDescription(data) {
  const nalus = [];
  let start = -1;
  for (let i = 0; i + 3 < data.length; i++) {
    let sc = -1;
    if (data[i] === 0 && data[i + 1] === 0 && data[i + 2] === 1) sc = 3;
    else if (data[i] === 0 && data[i + 1] === 0 && data[i + 2] === 0 && data[i + 3] === 1) sc = 4;
    if (sc !== -1) { if (start !== -1) nalus.push(data.subarray(start, i)); start = i + sc; }
  }
  if (start !== -1) nalus.push(data.subarray(start));
  const sps = nalus.find(n => (n[0] & 31) === 7);
  const pps = nalus.find(n => (n[0] & 31) === 8);
  if (!sps || !pps) return null;
  const out = [1, sps[1], sps[2], sps[3], 0xff, 0xe1,
    (sps.length >> 8) & 255, sps.length & 255, ...sps, 1,
    (pps.length >> 8) & 255, pps.length & 255, ...pps];
  return new Uint8Array(out);
}
async function configureDecoder(configData) {
  let codec;
  try { codec = avcCodec(configData); } catch (e) { return false; }
  if (decoder && decoderCodec === codec) { needKey = true; return true; }
  const cfg = { codec, optimizeForLatency: true };
  const description = avcDescription(configData);
  if (description) cfg.description = description;
  try {
    const support = await VideoDecoder.isConfigSupported(cfg);
    if (!support.supported) return false;
  } catch (e) { return false; }
  if (decoder) { try { decoder.close(); } catch (e) {} }
  decoder = new VideoDecoder({ output: onDecodedFrame, error: onDecoderError });
  decoderCodec = codec;
  decoder.configure(cfg);
  acceptFramesAfter = performance.now();
  needKey = true;
  return true;
}
function paintFrame(frame) {
  if (frame.displayWidth !== canvas.width || frame.displayHeight !== canvas.height) {
    canvas.width = frame.displayWidth; canvas.height = frame.displayHeight;
  }
  ctx.drawImage(frame, 0, 0);
  frameW = frame.displayWidth; frameH = frame.displayHeight;
  frameScale = deviceW > 0 ? frameW / deviceW : shotScale;
  frames++;
  const now = performance.now();
  if (now - tick >= 1000) {
    fps = Math.round(frames * 1000 / (now - tick));
    frames = 0; tick = now;
  }
  liveText();
}
function onDecodedFrame(frame) {
  try {
    const timing = sent.get(frame.timestamp);
    if (!timing) return;
    sent.delete(frame.timestamp);
    if (document.hidden) {
      if (socketPainted) {
        if (held) held.close();
        held = frame.clone();
      }
      return;
    }
    if (timing.receivedAt < acceptFramesAfter) return;
    if (timing.replay && replayPaint > 0) { replayPaint--; return; }
    if (!painted) {
      painted = true; socketPainted = true;
      wsRetryDelay = 1000;
      if (wsRetryTimer) { clearTimeout(wsRetryTimer); wsRetryTimer = null; }
    }
    if (!timing.replay) delayMs = calibrated ? Math.max(0, Date.now() + offset - timing.sent) : 0;
    paintFrame(frame);
    if (quality === 'auto' && delayMs > 350 && !saverSent) {
      saverSent = true; quality = 'saver';
      sendWs({ type: 'saver' });
    }
  } finally {
    frame.close();
  }
}
function onDecoderError(e) {
  try { if (decoder) decoder.close(); } catch (err) {}
  decoder = null; decoderCodec = null;
  usePoll();
  scheduleVideoRetry();
}
function sendWs(obj) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    try { ws.send(JSON.stringify(obj)); } catch (e) {}
  }
}
function onVideoMessage(event) {
  lastMsgAt = Date.now();
  if (typeof event.data === 'string') {
    let msg;
    try { msg = JSON.parse(event.data); } catch (e) { return; }
    if (msg.type === 'pong' && typeof msg.server === 'number' && typeof msg.time === 'number') {
      offset = msg.server - (Date.now() + msg.time) / 2;
      calibrated = true;
    } else if (msg.type === 'replay' && typeof msg.frames === 'number') {
      replayLeft = msg.frames;
      replayPaint = Math.min(120, msg.frames);
    }
    return;
  }
  let packet;
  try { packet = videoPacket(event.data); } catch (e) { return; }
  if (packet.audio) { decodeAudio(packet); return; }
  if (packet.config) {
    configureDecoder(packet.data).then(ok => { if (!ok) { usePoll(); scheduleVideoRetry(); } });
    return;
  }
  if (!decoder) return;
  const isReplay = replayLeft > 0;
  if (isReplay) replayLeft--;
  const age = calibrated ? Date.now() + offset - packet.sent : 0;
  if (isReplay && age > STALE_FRAME_MS) {
    if (Date.now() - keyAskedAt > 1000) { keyAskedAt = Date.now(); sendWs({ type: 'keyframe' }); }
    return;
  }
  if (!isReplay && decoder.decodeQueueSize > 5) {
    sendWs({ type: 'keyframe' }); needKey = true; return;
  }
  if (needKey && !packet.key) return;
  if (needKey && packet.key) needKey = false;
  if (decoder.decodeQueueSize > DECODE_LIMIT && !packet.key) return;
  sent.set(packet.pts, { sent: packet.sent, receivedAt: performance.now(), replay: isReplay });
  if (sent.size > 240) sent.delete(sent.keys().next().value);
  try {
    decoder.decode(new EncodedVideoChunk({ type: packet.key ? 'key' : 'delta', timestamp: packet.pts, data: packet.data }));
  } catch (e) { /* the decoder reports failures via its error callback */ }
}
function startVideo() {
  if (!('VideoDecoder' in window)) return false;
  if (ws) return true;
  ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/live');
  ws.binaryType = 'arraybuffer';
  videoMode = true; painted = false; fps = 0;
  firstFrameAt = Date.now(); lastMsgAt = Date.now();
  sent.clear(); replayLeft = 0; replayPaint = 0; calibrated = false; offset = 0;
  ws.onopen = () => {
    sendWs({ type: 'ping', time: Date.now() });
    sendWs({ type: 'keyframe' });
    if (quality !== 'auto') sendWs({ type: 'quality', quality });
  };
  ws.onmessage = onVideoMessage;
  ws.onerror = () => {};
  ws.onclose = () => {
    ws = null; videoMode = false;
    if (decoder) { try { decoder.close(); } catch (e) {} decoder = null; decoderCodec = null; }
    usePoll();
    scheduleVideoRetry();
  };
  if (wsWatchdog) clearInterval(wsWatchdog);
  wsWatchdog = setInterval(() => {
    if (!ws) return;
    if (ws.readyState === WebSocket.OPEN) sendWs({ type: 'ping', time: Date.now() });
    if (Date.now() - lastMsgAt > 15000) { try { ws.close(); } catch (e) {} return; }
    if (!painted && Date.now() - firstFrameAt > FIRST_FRAME_WAIT_MS) {
      try { ws.close(); } catch (e) {}
    }
  }, 5000);
  return true;
}
function stopVideo() {
  if (wsWatchdog) { clearInterval(wsWatchdog); wsWatchdog = null; }
  if (ws) { const s = ws; ws = null; s.onclose = null; s.onerror = null; try { s.close(); } catch (e) {} }
  if (decoder) { try { decoder.close(); } catch (e) {} decoder = null; decoderCodec = null; }
  videoMode = false; fps = 0;
}
function scheduleVideoRetry() {
  if (wsRetryTimer) return;
  const d = wsRetryDelay; wsRetryDelay = Math.min(wsRetryDelay * 2, 5000);
  wsRetryTimer = setTimeout(() => {
    wsRetryTimer = null;
    if (!videoMode) { stopPoll(); if (!startVideo()) startPoll(); }
  }, d);
}
let polling = false;
async function pollLoop() {
  while (polling) {
    const t0 = performance.now();
    await shot();
    // Next frame as soon as the last one lands (was fixed 1s interval,
    // which capped fallback at ~0.5-1 fps and could overlap requests).
    // Small floor so a fast local shot does not spin the CPU.
    const wait = Math.max(30, 120 - (performance.now() - t0));
    await new Promise(r => setTimeout(r, wait));
  }
}
function startPoll() {
  if (polling) return;
  polling = true; pollTimer = 1; pollLoop();
}
function stopPoll() { polling = false; pollTimer = null; }
function usePoll() { stopVideo(); startPoll(); }
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && held) { paintFrame(held); held.close(); held = null; }
});
async function post(path, body) {
  try {
    const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    return await r.json().catch(() => null);
  } catch (e) { return null; }
}
function phoneXY(clientX, clientY) {
  const r = canvas.getBoundingClientRect();
  const x = Math.round((clientX - r.left) / r.width * frameW / frameScale);
  const y = Math.round((clientY - r.top) / r.height * frameH / frameScale);
  return { x, y };
}
let downPos = null;
canvas.addEventListener('pointerdown', e => {
  e.preventDefault();
  try { canvas.setPointerCapture(e.pointerId); } catch (err) {}
  downPos = { x: e.clientX, y: e.clientY, t: performance.now() };
});
canvas.addEventListener('pointercancel', () => { downPos = null; });
canvas.addEventListener('contextmenu', e => e.preventDefault());
canvas.addEventListener('pointerup', e => {
  if (!downPos) return;
  const dist = Math.hypot(e.clientX - downPos.x, e.clientY - downPos.y);
  const p1 = phoneXY(downPos.x, downPos.y);
  if (dist < 24) post('/api/tap', p1);
  else { const p2 = phoneXY(e.clientX, e.clientY); post('/api/swipe', { x1: p1.x, y1: p1.y, x2: p2.x, y2: p2.y, ms: Math.min(600, Math.max(120, Math.round(performance.now() - (downPos.t || performance.now())))) }); }
  downPos = null;
  if (!videoMode) { setTimeout(shot, 60); setTimeout(shot, 350); }
});
document.getElementById('back').onclick = () => post('/api/key', { key: 'back' });
document.getElementById('home').onclick = () => post('/api/key', { key: 'home' });
document.getElementById('refresh').onclick = () => { if (videoMode) sendWs({ type: 'keyframe' }); else shot(); };
document.getElementById('send').onclick = async () => {
  const input = document.getElementById('text');
  if (!input.value) return;
  await post('/api/text', { text: input.value });
  input.value = '';
};
shot().then(() => { if (!startVideo()) startPoll(); });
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
        elif path == "/live":
            self._handle_live()
        elif path == "/api/shot":
            # Fast small JPEG for screenshot-polling clients: a 344 KB PNG
            # was ~0.5 fps over the tunnel; JPEG q65 same size is ~10x less.
            now = time.time()
            with _shot_lock:
                cached = _shot_cache["data"] if now - _shot_cache["t"] < 0.25 else b""
                scale = _shot_cache["scale"]
            if cached:
                self._send(200, cached, "image/jpeg",
                           {"x-screenshot-scale": scale,
                            "cache-control": "no-store"})
            else:
                try:
                    with urllib.request.urlopen(
                            RUNNER + "/screenshot?scale=0.5", timeout=20) as r:
                        data = r.read()
                        scale = r.headers.get("x-screenshot-scale") or "0.5"
                    ctype = "image/png"
                    try:
                        from PIL import Image
                        img = Image.open(io.BytesIO(data)).convert("RGB")
                        buf = io.BytesIO()
                        img.save(buf, "JPEG", quality=65, optimize=True)
                        data = buf.getvalue(); ctype = "image/jpeg"
                    except Exception:
                        pass
                    with _shot_lock:
                        _shot_cache.update(t=time.time(), data=data, scale=scale)
                    self._send(200, data, ctype,
                               {"x-screenshot-scale": scale,
                                "cache-control": "no-store"})
                except Exception as e:
                    self._send(502, json.dumps(
                        {"ok": False, "error": str(e)}))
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

    def _handle_live(self):
        key = self.headers.get("Sec-WebSocket-Key")
        if not key or self.headers.get("Upgrade", "").lower() != "websocket":
            self._send(400, json.dumps({"ok": False, "error": "websocket upgrade required"}))
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        conn = WSConn(self.connection, mask_out=False)
        conn.sock.settimeout(5.0)
        slot = _ClientSlot()
        RELAY.add_client(slot)
        # Catch a late-joining browser up: it missed the config packet
        # the hub sent when this relay connected upstream. Hand it the
        # stored config + a keyframe now, before the live sender starts.
        for _pkt in (RELAY.latest_config, RELAY.latest_keyframe):
            if _pkt is not None:
                try:
                    conn.send_message(2, _pkt)
                except Exception:
                    pass
        sender = threading.Thread(target=self._live_sender, args=(conn, slot), daemon=True)
        sender.start()
        try:
            while slot.alive:
                try:
                    opcode, payload = conn.read_message()
                except socket.timeout:
                    continue
                except Exception:
                    break
                if opcode == 1:
                    try:
                        msg = json.loads(payload.decode("utf-8", "replace"))
                    except Exception:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    t = msg.get("type")
                    if t == "saver":
                        RELAY.set_quality("saver")
                    elif t == "quality" and isinstance(msg.get("quality"), str):
                        RELAY.set_quality(msg["quality"])
                    elif t in ("ping", "keyframe"):  # "presence" is dropped: the hub closes the viewer on it
                        RELAY.forward_upstream(msg)
                elif opcode == 8:
                    break
        finally:
            slot.alive = False
            slot.event.set()
            RELAY.remove_client(slot)
            conn.close()

    def _live_sender(self, conn, slot):
        try:
            while slot.alive:
                if not slot.event.wait(5.0):
                    continue
                item = slot.take()
                if not item:
                    continue
                opcode, payload = item
                conn.send_message(opcode, payload)
        except Exception:
            pass
        finally:
            slot.alive = False
            try:
                conn.close()
            except Exception:
                pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    relay_thread = threading.Thread(target=RELAY.run, daemon=True)
    relay_thread.start()
    server = Server(("0.0.0.0", PORT), Handler)
    print(f"screen viewer listening on 0.0.0.0:{PORT}, proxying runner {RUNNER} (video via /live)", flush=True)
    server.serve_forever()
