#!/usr/bin/env python3
"""
iotcam.py - Linux client for A9 / X5 mini Wi-Fi cameras (TXW817 chipset).

Supports multiple vendor/provider profiles that share the same protocol:
  - blc  -> BLC-IOT app / ipc.blc-iot.com
  - ziot -> Z-IoT Cam app / ipc.gps555.net

Protocol obtained from reverse engineering BLC-IOT and Z-IoT Cam APKs and PCAP captures:
  1. HTTP API with Bearer token (guest account)
  2. Custom STUN (port 13478) to discover our public IP:port
  3. /v1/ipc/send-stun-addr registers our address and returns the camera address
  4. UDP P2P handshake: "App send hello" / "App send heart for stun"
  5. /v1/ipc/notify-live-event?eventType=1 tells the camera to push RTP to us
  6. RTP/JPEG (PT=26, RFC 2435-like with DRI) -> reconstructed JPEG;
     RTP PCMU (PT=0, 8 kHz mu-law) -> optional audio playback
"""
import argparse
import base64
import http.server
import ipaddress
import json
import os
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CONFIG = os.path.expanduser("~/.config/iotcam/session.json")
OLD_CONFIG = os.path.expanduser("~/.config/a9cam/session.json")

PROVIDERS = {
    "blc": {
        "name": "BLC-IOT",
        "api_base": "http://ipc.blc-iot.com/api",
        "stun_host": "stunaddr.blc-iot.com",
        "stun_port": 13478,
        "ws_control": "ws://ws.blc-iot.com:7080/ws",
        "ws_voice": "ws://ws.blc-iot.com:7090/ws",
        "sig_server": "sigus.blc-iot.com:8882",
        "headers": {
            "appid": "blc",
            "language": "en",
            "user-agent": "Dart/3.10 (dart:io)",
            "content-type": "application/json",
        },
    },
    "ziot": {
        "name": "Z-IoT Cam",
        "api_base": "http://ipc.gps555.net/api",
        "stun_host": "stunaddr.gps555.net",
        "stun_port": 13478,
        "ws_control": "ws://ws.gps555.net:7080/ws",
        "ws_voice": "ws://ws.gps555.net:7090/ws",
        "sig_server": "sig.gps555.net:8882",
        "headers": {
            "language": "en",
            "user-agent": "Dart/3.10 (dart:io)",
            "content-type": "application/json",
        },
    },
}

# ---------------------------------------------------------------------------
# Standard JPEG Huffman tables (RFC 2435 / ITU T.81) used to rebuild JPEG
# frames from RTP/JPEG payloads. These tables are required by the camera's
# RTP/JPEG stream because it only transmits quantization tables + scan data.
# ---------------------------------------------------------------------------
DC_LUM_BITS = bytes([0, 0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0])
DC_VALS = bytes([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])
DC_CHR_BITS = bytes([0, 0, 3, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0])
AC_LUM_BITS = bytes([0, 0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 0x7D])
AC_LUM_VALS = bytes([
    0x01, 0x02, 0x03, 0x00, 0x04, 0x11, 0x05, 0x12, 0x21, 0x31, 0x41, 0x06,
    0x13, 0x51, 0x61, 0x07, 0x22, 0x71, 0x14, 0x32, 0x81, 0x91, 0xA1, 0x08,
    0x23, 0x42, 0xB1, 0xC1, 0x15, 0x52, 0xD1, 0xF0, 0x24, 0x33, 0x62, 0x72,
    0x82, 0x09, 0x0A, 0x16, 0x17, 0x18, 0x19, 0x1A, 0x25, 0x26, 0x27, 0x28,
    0x29, 0x2A, 0x34, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3A, 0x43, 0x44, 0x45,
    0x46, 0x47, 0x48, 0x49, 0x4A, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59,
    0x5A, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69, 0x6A, 0x73, 0x74, 0x75,
    0x76, 0x77, 0x78, 0x79, 0x7A, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89,
    0x8A, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9A, 0xA2, 0xA3,
    0xA4, 0xA5, 0xA6, 0xA7, 0xA8, 0xA9, 0xAA, 0xB2, 0xB3, 0xB4, 0xB5, 0xB6,
    0xB7, 0xB8, 0xB9, 0xBA, 0xC2, 0xC3, 0xC4, 0xC5, 0xC6, 0xC7, 0xC8, 0xC9,
    0xCA, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9, 0xDA, 0xE1, 0xE2,
    0xE3, 0xE4, 0xE5, 0xE6, 0xE7, 0xE8, 0xE9, 0xEA, 0xF1, 0xF2, 0xF3, 0xF4,
    0xF5, 0xF6, 0xF7, 0xF8, 0xF9, 0xFA,
])
AC_CHR_BITS = bytes([0, 0, 2, 1, 2, 4, 4, 3, 4, 7, 5, 4, 4, 0, 1, 2, 0x77])
AC_CHR_VALS = bytes([
    0x00, 0x01, 0x02, 0x03, 0x11, 0x04, 0x05, 0x21, 0x31, 0x06, 0x12, 0x41,
    0x51, 0x07, 0x61, 0x71, 0x13, 0x22, 0x32, 0x81, 0x08, 0x14, 0x42, 0x91,
    0xA1, 0xB1, 0xC1, 0x09, 0x23, 0x33, 0x52, 0xF0, 0x15, 0x62, 0x72, 0xD1,
    0x0A, 0x16, 0x24, 0x34, 0xE1, 0x25, 0xF1, 0x17, 0x18, 0x19, 0x1A, 0x26,
    0x27, 0x28, 0x29, 0x2A, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3A, 0x43, 0x44,
    0x45, 0x46, 0x47, 0x48, 0x49, 0x4A, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58,
    0x59, 0x5A, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69, 0x6A, 0x73, 0x74,
    0x75, 0x76, 0x77, 0x78, 0x79, 0x7A, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87,
    0x88, 0x89, 0x8A, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9A,
    0xA2, 0xA3, 0xA4, 0xA5, 0xA6, 0xA7, 0xA8, 0xA9, 0xAA, 0xB2, 0xB3, 0xB4,
    0xB5, 0xB6, 0xB7, 0xB8, 0xB9, 0xBA, 0xC2, 0xC3, 0xC4, 0xC5, 0xC6, 0xC7,
    0xC8, 0xC9, 0xCA, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9, 0xDA,
    0xE2, 0xE3, 0xE4, 0xE5, 0xE6, 0xE7, 0xE8, 0xE9, 0xEA, 0xF2, 0xF3, 0xF4,
    0xF5, 0xF6, 0xF7, 0xF8, 0xF9, 0xFA,
])
DEFAULT_QUANTIZERS = bytes([
    16, 11, 12, 14, 12, 10, 16, 14, 13, 14, 18, 17, 16, 19, 24, 40,
    26, 24, 22, 22, 24, 49, 35, 37, 29, 40, 58, 51, 61, 60, 57, 51,
    56, 55, 64, 72, 92, 78, 64, 68, 87, 69, 55, 56, 80, 109, 81, 87,
    95, 98, 103, 104, 103, 62, 77, 113, 121, 112, 100, 120, 92, 101, 103, 99,
    17, 18, 18, 24, 21, 24, 47, 26, 26, 47, 99, 66, 56, 66, 99, 99,
    99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99,
    99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99,
    99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99, 99,
])


def _build_ulaw_table():
    """G.711 mu-law (PCMU) -> linear PCM16 lookup table."""
    table = []
    for i in range(256):
        u = ~i & 0xFF
        sign = u & 0x80
        exp = (u >> 4) & 0x07
        mant = u & 0x0F
        sample = ((mant << 3) + 0x84) << exp
        sample -= 0x84
        table.append(-sample if sign else sample)
    return table


ULAW_TABLE = _build_ulaw_table()


def make_huffman(cls, tid, bits, vals):
    bits = bits[1:17]
    return bytes([(cls << 4) | tid]) + bits + vals[: sum(bits)]


def make_default_qtables(q):
    """Build the two default quantization tables for q in 1..99."""
    factor = max(1, min(q, 99))
    scale = 5000 // factor if q < 50 else 200 - factor * 2
    out = bytearray(128)
    for i, v in enumerate(DEFAULT_QUANTIZERS):
        val = (v * scale + 50) // 100
        out[i] = max(1, min(val, 255))
    return bytes(out)


def build_jpeg_header(jtype, width, height, qtables, nq, dri=0):
    """Rebuild a baseline JPEG header around the RTP/JPEG scan data."""
    w = width * 8
    h = height * 8
    out = bytearray(b"\xff\xd8")
    out += b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + struct.pack(">H", 0x0102)
    out += b"\x00" + struct.pack(">HH", 1, 1) + b"\x00\x00"
    if dri:
        out += b"\xff\xdd" + struct.pack(">H", 4) + struct.pack(">H", dri)
    out += b"\xff\xdb" + struct.pack(">H", 2 + nq * 65)
    for i in range(nq):
        out += bytes([i]) + qtables[64 * i : 64 * i + 64]
    dht = (
        make_huffman(0, 0, DC_LUM_BITS, DC_VALS)
        + make_huffman(0, 1, DC_CHR_BITS, DC_VALS)
        + make_huffman(1, 0, AC_LUM_BITS, AC_LUM_VALS)
        + make_huffman(1, 1, AC_CHR_BITS, AC_CHR_VALS)
    )
    out += b"\xff\xc4" + struct.pack(">H", 2 + len(dht)) + dht
    out += b"\xff\xc0" + struct.pack(">H", 17) + bytes([8]) + struct.pack(">HH", h, w) + bytes([3])
    out += bytes([1, (2 << 4) | (2 if jtype else 1), 0])
    out += bytes([2, (1 << 4) | 1, 1 if nq == 2 else 0])
    out += bytes([3, (1 << 4) | 1, 1 if nq == 2 else 0])
    out += b"\xff\xda" + struct.pack(">H", 12) + bytes([3, 1, 0, 2, 0x11, 3, 0x11, 0, 63, 0])
    return bytes(out)


class RTPJPEGDecoder:
    """Reassemble JPEG frames from the camera's RTP/JPEG (PT=26) packets."""

    def __init__(self, verbose=False):
        self.verbose = verbose
        self.qtables_cache = {}
        self.frame_ts = None
        self.header = None
        self.scan = None
        self.width = 0
        self.height = 0
        self.frames = 0

    def feed(self, payload, timestamp, marker, ts_pkt):
        if len(payload) < 8:
            return None
        # The camera puts a byte offset here (not 8-byte blocks as in RFC 2435).
        frag_off = int.from_bytes(payload[1:4], "big")
        jtype = payload[4]
        q = payload[5]
        width = payload[6]
        height = payload[7]
        idx = 8
        dri = 0
        if jtype & 0x40:
            if len(payload) < 12:
                return None
            dri = int.from_bytes(payload[8:10], "big")
            idx += 4
            jtype &= ~0x40
        if jtype > 1:
            return None

        if frag_off == 0:
            qtables = None
            nq = 0
            if q > 127:
                if idx + 4 > len(payload):
                    return None
                qlen = int.from_bytes(payload[idx + 2 : idx + 4], "big")
                idx += 4
                if qlen > 0:
                    if idx + qlen > len(payload):
                        return None
                    qtables = payload[idx : idx + qlen]
                    idx += qlen
                    nq = qlen // 64
                    if q != 255:
                        self.qtables_cache[q] = qtables
                else:
                    if q == 255:
                        return None
                    qtables = self.qtables_cache.get(q)
                    if not qtables:
                        return None
                    nq = len(qtables) // 64
            else:
                if q == 0 or q > 99:
                    return None
                qtables = make_default_qtables(q)
                nq = 2
            if qtables is None or nq == 0:
                return None
            self.frame_ts = timestamp
            self.header = build_jpeg_header(jtype, width, height, qtables, nq, dri)
            self.scan = bytearray()
            self.width = width * 8
            self.height = height * 8
            if idx < len(payload):
                self.scan += payload[idx:]
        else:
            if self.scan is None or timestamp != self.frame_ts:
                return None
            if frag_off != len(self.scan):
                if self.verbose:
                    print(
                        f"[video] unexpected fragment offset {frag_off} != {len(self.scan)}; dropping frame",
                        file=sys.stderr,
                    )
                self.scan = None
                self.header = None
                return None
            if idx < len(payload):
                self.scan += payload[idx:]

        if marker and self.scan is not None:
            jpg = self.header + bytes(self.scan) + b"\xff\xd9"
            self.scan = None
            self.header = None
            self.frames += 1
            return jpg
        return None


class FrameBroadcaster:
    def __init__(self):
        self.cond = threading.Condition()
        self.frame = None
        self.seq = 0
        self.fps_times = []

    def publish(self, jpg):
        with self.cond:
            self.frame = jpg
            self.seq += 1
            now = time.monotonic()
            self.fps_times.append(now)
            cutoff = now - 2.0
            while self.fps_times and self.fps_times[0] < cutoff:
                self.fps_times.pop(0)
            self.cond.notify_all()

    def wait_frame(self, last_seq, timeout=5.0):
        with self.cond:
            if self.seq == last_seq:
                self.cond.wait(timeout)
            if self.seq == last_seq:
                return None, last_seq
            return self.frame, self.seq

    def fps(self):
        with self.cond:
            return len(self.fps_times) / 2.0


def make_http_handler(broadcaster, uid, info):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path in ("/", "/index.html"):
                html = f"""<!doctype html><html><head><meta charset="utf-8"><title>A9 CAM {uid}</title>
<style>body{{background:#111;color:#ddd;font-family:sans-serif;text-align:center;margin:0}}
img{{max-width:100%;height:auto}} a{{color:#6cf}}</style></head>
<body><h3>A9 CAM {uid}</h3>
<p>MJPEG: <a href="/video.mjpg">/video.mjpg</a> | Snapshot: <a href="/frame.jpg">/frame.jpg</a></p>
<img src="/video.mjpg" alt="stream">
<p style="font-size:12px;color:#888">{info}</p></body></html>"""
                data = html.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/frame.jpg":
                frame, _ = broadcaster.wait_frame(0, timeout=2.0) if broadcaster.frame is None else (broadcaster.frame, 1)
                if frame is None:
                    self.send_error(503, "no frame received yet")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(frame)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(frame)
                return
            if path in ("/video.mjpg", "/stream"):
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Connection", "close")
                self.end_headers()
                last_seq = 0
                try:
                    while True:
                        frame, seq = broadcaster.wait_frame(last_seq, timeout=5.0)
                        if frame is None:
                            continue
                        last_seq = seq
                        hdr = (
                            b"--frame\r\nContent-Type: image/jpeg\r\n"
                            + f"Content-Length: {len(frame)}\r\n\r\n".encode()
                        )
                        self.wfile.write(hdr + frame + b"\r\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return
            self.send_error(404)

    return Handler


class Client:
    def __init__(self, args):
        self.args = args
        self.session = self._load_session()
        self.provider = getattr(args, "provider", None) or self.session.get("provider") or "blc"
        if self.provider not in PROVIDERS:
            raise RuntimeError(f"unknown provider {self.provider!r}; choose one of: {', '.join(sorted(PROVIDERS))}")
        self.prof = PROVIDERS[self.provider]
        self.prov = self.session.setdefault("providers", {}).setdefault(self.provider, {})
        self.token = None
        self.uid = args.uid or self.prov.get("uid")
        self.sock = None
        self.camera = None
        self.event_appid = secrets.token_hex(10)
        self.stop_event = threading.Event()
        self.live_started = False
        self.audio_proc = None
        self.httpd = None
        self.ffplay = None
        self.broadcaster = FrameBroadcaster()
        self.frames_received = 0
        self.last_log = 0.0
        self.cam_addr = None
        self.cam_port = None
        self.keepalive_thread = None
        self.video_decoder = None
        self.stream_url = None

    # ---------------- session / API ----------------
    def _migrate_session(self, data):
        if "providers" not in data:
            # Migrate the old flat a9cam session (implicitly BLC-IOT) to the
            # multi-provider format.
            legacy = {k: data[k] for k in ("account", "token", "exp", "uid") if k in data}
            data = {"provider": "blc", "providers": {"blc": legacy}}
        data.setdefault("provider", "blc")
        data.setdefault("providers", {})
        return data

    def _load_session(self):
        if self.args.config:
            candidates = [self.args.config]
        else:
            candidates = [DEFAULT_CONFIG, OLD_CONFIG]
        for path in candidates:
            try:
                with open(path, "r") as f:
                    return self._migrate_session(json.load(f))
            except FileNotFoundError:
                continue
            except Exception:
                continue
        return self._migrate_session({})

    def _save_session(self, data=None):
        data = self.session if data is None else data
        data["provider"] = self.provider
        data.setdefault("providers", {})[self.provider] = self.prov
        path = self.args.config or DEFAULT_CONFIG
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump(data, f, indent=2)
            os.chmod(path, 0o600)
        except Exception as e:
            self.log(f"warning: could not save session to {path}: {e}")

    def log(self, msg):
        print(msg, file=sys.stderr, flush=True)

    def _jwt_payload(self, token):
        try:
            part = token.split(".")[1]
            part += "=" * (-len(part) % 4)
            return json.loads(base64.urlsafe_b64decode(part))
        except Exception:
            return {}

    def _http_json(self, method, path, params=None, body=None, token=None, timeout=10, auth=True):
        url = self.prof["api_base"] + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = dict(self.prof["headers"])
        if auth and token:
            headers["authorization"] = "Bearer " + token
        data = None
        if body is not None:
            data = json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"HTTP {e.code} on {path}: {e.read()[:300]!r}")
        try:
            return json.loads(raw)
        except Exception:
            raise RuntimeError(f"non-JSON response on {path}: {raw[:300]!r}")

    def api(self, method, path, params=None, body=None):
        r = self._http_json(method, path, params=params, body=body, token=self.token)
        if isinstance(r, dict) and "code" in r and r.get("code") not in (200, 0):
            raise RuntimeError(f"API {path} failed: {r}")
        return r

    def login_with_account(self, account):
        r = self._http_json(
            "POST",
            "/v1/login",
            body={
                "username": account,
                "password": "",
                "loginType": "2",
                "pushFunc": "",
                "lang": "en",
            },
            auth=False,
        )
        tok = r.get("token")
        if not tok:
            raise RuntimeError(f"guest login failed: {r}")
        self.token = tok
        self.prov.update(
            {
                "account": account,
                "token": tok,
                "exp": self._jwt_payload(tok).get("exp"),
            }
        )
        self._save_session(self.session)

    def register_guest(self):
        r = self._http_json("POST", "/v1/sys-user/register-guest", body={}, auth=False)
        if r.get("code") != 200 or not r.get("data"):
            raise RuntimeError(f"register-guest failed: {r}")
        account = r["data"]
        self.login_with_account(account)
        return account

    def ensure_auth(self):
        prov = self.prov
        session_account = prov.get("account")
        token = self.args.token
        if not token and self.args.token_file:
            with open(self.args.token_file) as f:
                token = f.read().strip()

        if token:
            self.token = token
        elif self.args.account:
            self.login_with_account(self.args.account)
        elif prov.get("token"):
            exp = prov.get("exp") or self._jwt_payload(prov["token"]).get("exp", 0)
            if exp and exp > time.time() + 60:
                self.token = prov["token"]
            elif session_account:
                self.login_with_account(session_account)
            else:
                self.token = prov["token"]
        elif session_account:
            self.login_with_account(session_account)
        elif self.args.register_guest:
            self.register_guest()
        else:
            self.log(
                f"No saved session for provider {self.provider!r}: creating a new guest account "
                "(no cameras bound to it yet)."
            )
            self.register_guest()

        if self.args.account and prov.get("account") != self.args.account:
            prov.update(
                {
                    "account": self.args.account,
                    "token": self.token,
                    "exp": self._jwt_payload(self.token).get("exp"),
                }
            )
            self._save_session(self.session)

        payload = self._jwt_payload(self.token)
        fam = payload.get("user_id")

        if self.args.list_devices:
            r = self.api("GET", "/v1/ipc", params={"terminalFamilyId": str(fam)})
            devices = (r.get("data") or {}).get("list") or []
            for d in devices:
                print(
                    f"{d.get('uid')}\t{d.get('deviceType')}\tonline={d.get('onlineState')}"
                    f"\t{d.get('wifiSsid')}\t{d.get('name')}"
                )
            raise SystemExit(0)

        if not self.uid:
            r = self.api("GET", "/v1/ipc", params={"terminalFamilyId": str(fam)})
            devices = (r.get("data") or {}).get("list") or []
            if len(devices) == 1:
                self.uid = devices[0]["uid"]
            elif devices:
                self.log("Devices in this account:")
                for d in devices:
                    self.log(
                        f"  {d.get('uid')}  {d.get('deviceType')}  "
                        f"onlineState={d.get('onlineState')}  {d.get('name')}"
                    )
                raise RuntimeError("choose one with --uid")
            else:
                raise RuntimeError("no devices in this account; pass --uid or add the camera in the app")
        self.prov["uid"] = self.uid
        self._save_session(self.session)

    # ---------------- networking ----------------
    def local_ip_for(self, dest_ip):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((dest_ip, 9))
            return s.getsockname()[0]
        except OSError:
            s2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s2.connect(("8.8.8.8", 80))
                return s2.getsockname()[0]
            except OSError:
                return "127.0.0.1"
            finally:
                s2.close()
        finally:
            s.close()

    @staticmethod
    def same_lan(a, b):
        try:
            return ipaddress.ip_address(a) in ipaddress.ip_network(b + "/24", strict=False)
        except ValueError:
            return False

    def stun_public(self, sock):
        last_err = None
        for _ in range(3):
            tx = secrets.token_bytes(16)
            pkt = b"\x00\x01\x00\x00" + tx
            try:
                sock.settimeout(2.0)
                sock.sendto(pkt, (self.prof["stun_host"], self.prof["stun_port"]))
                end = time.time() + 2.5
                while time.time() < end:
                    data, _addr = sock.recvfrom(2048)
                    if len(data) >= 20 and data[0:2] == b"\x01\x01" and data[4:20] == tx:
                        off = 20
                        while off + 4 <= len(data):
                            atype = int.from_bytes(data[off : off + 2], "big")
                            alen = int.from_bytes(data[off + 2 : off + 4], "big")
                            val = data[off + 4 : off + 4 + alen]
                            if atype == 1 and alen == 8:
                                ip = socket.inet_ntoa(val[4:8])
                                port = int.from_bytes(val[2:4], "big")
                                return ip, port
                            off += 4 + alen
            except socket.timeout:
                last_err = "timeout"
            except OSError as e:
                last_err = str(e)
        raise RuntimeError(f"STUN failed: {last_err}")

    def drain_socket(self, timeout=0.05):
        try:
            self.sock.settimeout(timeout)
            while True:
                self.sock.recvfrom(65535)
        except (socket.timeout, BlockingIOError):
            pass

    def connect_camera(self):
        self.ensure_auth()
        info = self.api("GET", f"/v1/ipc/{self.uid}").get("data") or {}
        self.log(
            f"[{self.prof['name']}] camera {self.uid}: model={info.get('deviceType')} "
            f"fw={info.get('version')} online={info.get('onlineState')} "
            f"wifi={info.get('wifiSsid')} relay={info.get('relay_ip')}"
        )
        # Initial camera address, used only to choose our local source IP.
        st = self.api("GET", f"/v1/ipc/stun-addr/{self.uid}").get("data") or {}
        cam_private = st.get("IpcPrivateIP") or "8.8.8.8"
        local_ip = self.local_ip_for(cam_private)

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        except OSError:
            pass
        self.sock.bind(("0.0.0.0", self.args.port))
        local_port = self.sock.getsockname()[1]
        self.log(f"local UDP {local_ip}:{local_port} -> STUN...")
        pub_ip, pub_port = self.stun_public(self.sock)
        self.log(f"public address {pub_ip}:{pub_port}")

        appid = secrets.token_hex(20)
        r = self.api(
            "GET",
            "/v1/ipc/send-stun-addr",
            params={
                "appId": appid,
                "publicIp": pub_ip,
                "publicPort": pub_port,
                "privateIp": local_ip,
                "privatePort": local_port,
                "uid": self.uid,
            },
        )
        dev = r.get("data") or {}
        cam_ip = dev.get("IpcPrivateIP")
        cam_port = int(dev.get("IpcPrivatePort"))
        cam_pub_ip = dev.get("IpcPublicIP")
        cam_pub_port = int(dev.get("IpcPublicPort"))
        if not cam_ip or not cam_port:
            raise RuntimeError(f"send-stun-addr returned no camera address: {r}")
        if self.same_lan(local_ip, cam_ip):
            self.cam_addr, self.cam_port = cam_ip, cam_port
        else:
            self.cam_addr, self.cam_port = cam_pub_ip, cam_pub_port
        self.log(f"camera at {self.cam_addr}:{self.cam_port} (private {cam_ip}:{cam_port})")

        # P2P handshake
        self.sock.settimeout(0.25)
        got_hello = False
        for _ in range(12):
            self.sock.sendto(b"App send hello", (self.cam_addr, self.cam_port))
            end = time.time() + 0.45
            while time.time() < end:
                try:
                    data, addr = self.sock.recvfrom(4096)
                except socket.timeout:
                    continue
                if b"msg from firmware" in data or addr[0] == self.cam_addr:
                    got_hello = True
                    if self.args.verbose:
                        self.log(f"handshake reply: {data!r} from {addr}")
                    break
            if got_hello:
                break
        if not got_hello:
            raise RuntimeError(
                "camera did not answer the UDP hello (check it is online and no phone is connected to it)"
            )
        self.sock.sendto(b"App send heart for stun", (self.cam_addr, self.cam_port))
        end = time.time() + 0.5
        while time.time() < end:
            try:
                data, addr = self.sock.recvfrom(4096)
                if self.args.verbose:
                    self.log(f"heart reply: {data!r} from {addr}")
                break
            except socket.timeout:
                pass
        self.drain_socket(0.05)

    def notify_live(self, event_type):
        try:
            return self.api(
                "GET",
                "/v1/ipc/notify-live-event",
                params={"appId": self.event_appid, "eventType": event_type, "uid": self.uid},
            )
        except Exception as e:
            if self.args.verbose:
                self.log(f"warning: notify-live-event({event_type}) failed: {e}")
            return None

    def start_keepalive(self):
        def loop():
            while not self.stop_event.wait(10.0):
                self.notify_live(0)
                try:
                    self.sock.sendto(b"App send heart for stun", (self.cam_addr, self.cam_port))
                except OSError:
                    pass

        self.keepalive_thread = threading.Thread(target=loop, daemon=True)
        self.keepalive_thread.start()

    def start_live(self):
        self.log("starting live stream...")
        self.notify_live(1)
        self.live_started = True
        self.start_keepalive()
        self.sock.settimeout(0.2)

    def stop_live(self):
        if self.live_started:
            self.live_started = False
            self.notify_live(3)

    def start_audio(self):
        exe = shutil.which("ffplay") or shutil.which("aplay")
        if not exe:
            self.log("warning: --audio requested but ffplay/aplay not found; audio disabled")
            return
        if os.path.basename(exe) == "ffplay":
            cmd = [exe, "-nodisp", "-loglevel", "quiet", "-f", "mulaw", "-ar", "8000", "-ac", "1", "-i", "-"]
        else:
            cmd = [exe, "-q", "-f", "S16_LE", "-r", "8000", "-c", "1"]
        try:
            self.audio_proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
            self.log(f"audio: playing through {os.path.basename(exe)}")
        except Exception as e:
            self.log(f"warning: could not start audio: {e}")
            self.audio_proc = None

    def feed_audio(self, payload):
        if not self.audio_proc or not self.audio_proc.stdin:
            return
        try:
            if os.path.basename(self.audio_proc.args[0]) == "ffplay":
                self.audio_proc.stdin.write(payload)
            else:
                out = bytearray(len(payload) * 2)
                j = 0
                for b in payload:
                    v = ULAW_TABLE[b]
                    out[j] = v & 0xFF
                    out[j + 1] = (v >> 8) & 0xFF
                    j += 2
                self.audio_proc.stdin.write(out)
            self.audio_proc.stdin.flush()
        except (BrokenPipeError, OSError):
            self.audio_proc = None

    # ---------------- HTTP MJPEG ----------------
    def start_http(self):
        if self.args.no_http or self.args.snapshot:
            return
        port = self.args.http_port
        host = self.args.http_host
        handler = make_http_handler(
            self.broadcaster, self.uid, f"{self.prof['name']} / TXW817 - {self.cam_addr}:{self.cam_port}"
        )
        try:
            self.httpd = http.server.ThreadingHTTPServer((host, port), handler)
        except OSError as e:
            raise RuntimeError(f"could not open HTTP server on {host}:{port}: {e}")
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        disp_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
        self.stream_url = f"http://{disp_host}:{port}/video.mjpg"
        self.log(f"MJPEG stream: {self.stream_url}")
        if self.args.ffplay:
            exe = shutil.which("ffplay")
            if not exe:
                self.log("warning: --ffplay requested but ffplay not found")
            else:
                self.ffplay = subprocess.Popen(
                    [
                        exe,
                        "-loglevel",
                        "error",
                        "-fflags",
                        "nobuffer",
                        "-flags",
                        "low_delay",
                        "-probesize",
                        "32",
                        "-analyzeduration",
                        "0",
                        self.stream_url,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

    # ---------------- main loop ----------------
    def on_frame(self, jpg):
        self.frames_received += 1
        self.broadcaster.publish(jpg)
        if self.args.save_dir:
            os.makedirs(self.args.save_dir, exist_ok=True)
            if self.args.save_max == 0 or self.frames_received <= self.args.save_max:
                fn = os.path.join(self.args.save_dir, f"frame_{self.frames_received:06d}.jpg")
                with open(fn, "wb") as f:
                    f.write(jpg)
        if self.frames_received == 1:
            self.log(
                f"first JPEG frame received ({len(jpg)} bytes, "
                f"{self.video_decoder.width}x{self.video_decoder.height})"
            )
        if self.args.snapshot and self.frames_received >= 1:
            parent = os.path.dirname(os.path.abspath(self.args.snapshot))
            os.makedirs(parent or ".", exist_ok=True)
            with open(self.args.snapshot, "wb") as f:
                f.write(jpg)
            self.log(f"snapshot saved to {self.args.snapshot}")
            self.stop_event.set()

    def run(self):
        self.connect_camera()
        self.video_decoder = RTPJPEGDecoder(verbose=self.args.verbose)
        if self.args.audio:
            self.start_audio()
        self.start_http()
        self.start_live()

        start = time.time()
        end_time = start + self.args.duration if self.args.duration else None
        deadline_first = start + self.args.timeout

        def sig_handler(signum, frame):
            self.stop_event.set()

        old_int = signal.signal(signal.SIGINT, sig_handler)
        old_term = signal.signal(signal.SIGTERM, sig_handler)
        try:
            while not self.stop_event.is_set():
                if end_time and time.time() >= end_time:
                    break
                if self.frames_received == 0 and time.time() > deadline_first:
                    raise RuntimeError("timed out waiting for the first video frame from the camera")
                try:
                    data, addr = self.sock.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError:
                    if self.stop_event.is_set():
                        break
                    continue
                if len(data) < 12:
                    continue
                b0 = data[0]
                if (b0 >> 6) != 2:
                    continue  # text reply such as "msg from firmware"
                cc = b0 & 0x0F
                hdr_len = 12 + cc * 4
                if b0 & 0x10:  # RTP extension
                    if len(data) < hdr_len + 4:
                        continue
                    ext_words = int.from_bytes(data[hdr_len + 2 : hdr_len + 4], "big")
                    hdr_len += 4 + ext_words * 4
                if hdr_len > len(data):
                    continue
                payload = data[hdr_len:]
                if b0 & 0x20:  # RTP padding
                    if not payload:
                        continue
                    pad = payload[-1]
                    payload = payload[: len(payload) - pad]
                b1 = data[1]
                marker = bool(b1 & 0x80)
                pt = b1 & 0x7F
                ts = int.from_bytes(data[4:8], "big")
                if pt == 26:
                    jpg = self.video_decoder.feed(payload, ts, marker, time.time())
                    if jpg:
                        self.on_frame(jpg)
                elif pt == 0:
                    self.feed_audio(payload)
                elif self.args.verbose:
                    self.log(f"unexpected RTP PT {pt} len={len(data)}")
                if self.args.verbose and time.time() - self.last_log > 1.0:
                    self.last_log = time.time()
                    self.log(f"frames={self.frames_received} fps={self.broadcaster.fps():.1f}")
        finally:
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
            self.cleanup()

    def cleanup(self):
        try:
            self.stop_live()
        except Exception:
            pass
        self.stop_event.set()
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass
        if self.httpd:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass
        if self.ffplay:
            try:
                self.ffplay.terminate()
            except Exception:
                pass
        if self.audio_proc:
            try:
                self.audio_proc.terminate()
            except Exception:
                pass


def main():
    ap = argparse.ArgumentParser(
        description="Linux client for A9 / X5 mini Wi-Fi cameras (TXW817 chipset; BLC-IOT / Z-IoT Cam)"
    )
    ap.add_argument(
        "--provider",
        choices=sorted(PROVIDERS),
        help="vendor/provider profile: blc (BLC-IOT) or ziot (Z-IoT Cam); default: saved provider or blc",
    )
    ap.add_argument("--uid", help="camera UID (e.g. 123456789012); defaults to the saved session")
    ap.add_argument("--account", help="guest account username (e.g. guest_...), logs in with empty password")
    ap.add_argument("--token", help="Bearer JWT token (alternative to --account)")
    ap.add_argument("--token-file", help="file containing the Bearer token")
    ap.add_argument("--register-guest", action="store_true", help="create a new guest account if no session exists")
    ap.add_argument("--config", help=f"session file path (default: {DEFAULT_CONFIG})")
    ap.add_argument("--list-devices", action="store_true", help="list devices bound to the account and exit")
    ap.add_argument("--port", type=int, default=0, help="local UDP port (default: ephemeral)")
    ap.add_argument("--http-host", default="127.0.0.1", help="MJPEG HTTP bind address (default: 127.0.0.1)")
    ap.add_argument("--http-port", type=int, default=8080, help="MJPEG HTTP port (default: 8080)")
    ap.add_argument("--no-http", action="store_true", help="do not start the MJPEG HTTP server")
    ap.add_argument("--ffplay", action="store_true", help="open ffplay automatically on the local stream")
    ap.add_argument("--snapshot", metavar="FILE.jpg", help="save the first JPEG frame and exit")
    ap.add_argument("--save-dir", metavar="DIR", help="save received JPEG frames into this directory")
    ap.add_argument("--save-max", type=int, default=0, help="maximum number of saved frames (0 = unlimited)")
    ap.add_argument("--audio", action="store_true", help="play PCMU audio (mu-law 8 kHz) via ffplay/aplay")
    ap.add_argument("--duration", type=float, default=0, help="stop after N seconds")
    ap.add_argument("--timeout", type=float, default=20.0, help="timeout waiting for the first frame (default: 20s)")
    ap.add_argument("--verbose", action="store_true", help="verbose logs")
    args = ap.parse_args()

    client = Client(args)
    try:
        client.run()
        return 0
    except KeyboardInterrupt:
        client.cleanup()
        return 0
    except SystemExit:
        raise
    except Exception as e:
        client.cleanup()
        print(f"error: {e}", file=sys.stderr)
        if args.verbose:
            import traceback

            traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
