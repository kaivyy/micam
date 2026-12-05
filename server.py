#!/usr/bin/env python3
import atexit
import http.server
from http import cookies
import hmac
import socketserver
import json
import socket
import hashlib
import secrets
import signal
import time
import os
import re
import sys
import shutil
import threading
import subprocess
import urllib.parse
import urllib.request
from urllib.parse import urlparse, parse_qs
from Crypto.Cipher import AES

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

def load_env(env_path):
    if not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip("'\"")
            if key not in os.environ:
                os.environ[key] = val

load_env(os.path.join(BASE_DIR, ".env"))

from recorder import recorder
from xiaomi_wizard import wizard_session, sanitize_camera_data, ensure_hardened_go2rtc_yaml
from youtube_streamer import youtube_streamer, normalize_layout_options, validate_stream_key, QUALITY_CHOICES

_RE_TELEGRAM_TOKEN = re.compile(r"^[0-9]{5,16}:[A-Za-z0-9_-]{20,64}$")
_RE_TELEGRAM_CHAT_ID = re.compile(r"^(-?[0-9]{1,24}|@[A-Za-z0-9_]{5,64})$")
_RE_MP4_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.mp4$")

try:
    ensure_hardened_go2rtc_yaml(BASE_DIR)
except Exception as _eh_err:
    print(f"[Security] Warning hardening go2rtc.yaml: {_eh_err}", file=sys.stderr)

CAMERA_IP = os.environ.get("CCTV_CAMERA_IP", "192.168.1.100")
CAMERA_PORT = int(os.environ.get("CCTV_CAMERA_PORT", 54321))
TOKEN_HEX = os.environ.get("CCTV_TOKEN_HEX", "0" * 32)
TOKEN = bytes.fromhex(TOKEN_HEX)
DID = os.environ.get("CCTV_DID", "0")
PORT = int(os.environ.get("CCTV_PORT", 8088))
GO2RTC_API = os.environ.get("GO2RTC_API", "http://127.0.0.1:1984")
CCTV_NAME = os.environ.get("CCTV_NAME", "Xiaomi CCTV")
CCTV_MODEL = os.environ.get("CCTV_MODEL", "chuangmi.camera.075ae1")
CCTV_LENS_MODE = os.environ.get("CCTV_LENS_MODE", "dual")
XIAOMI_USER_ID = os.environ.get("XIAOMI_USER_ID", "-")
XIAOMI_USER_EMAIL = os.environ.get("XIAOMI_USER_EMAIL", "Connected Account")
STREAM_LEFT = os.environ.get("CCTV_STREAM_LEFT", "cctv_lensa_kiri")
STREAM_RIGHT = os.environ.get("CCTV_STREAM_RIGHT", "cctv_lensa_kanan")
CCTV_PIN = os.environ.get("CCTV_PIN", "").strip()

_PIN_HMAC_SECRET = secrets.token_bytes(32)
_PIN_COOKIE_NAME = "cctv_pin_session"
_PIN_SESSION_TTL = 12 * 3600
_PIN_MAX_FAILS = 5
_PIN_LOCKOUT_SECONDS = 60
_PIN_ATTEMPTS = {}
_PIN_ATTEMPTS_LOCK = threading.Lock()


def _is_pin_enabled() -> bool:
    return bool(CCTV_PIN and CCTV_PIN.strip())


def _sign_pin_token(issued_ts: int) -> str:
    msg = f"{issued_ts}:{CCTV_PIN.strip()}".encode("utf-8")
    sig = hmac.new(_PIN_HMAC_SECRET, msg, hashlib.sha256).hexdigest()
    return f"{issued_ts}.{sig}"


def _verify_pin_cookie(cookie_header: str) -> bool:
    if not _is_pin_enabled():
        return True
    if not cookie_header:
        return False
    jar = cookies.SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:
        return False
    morsel = jar.get(_PIN_COOKIE_NAME)
    if not morsel or not morsel.value or "." not in morsel.value:
        return False
    ts_str, sig = morsel.value.split(".", 1)
    try:
        issued_ts = int(ts_str)
    except ValueError:
        return False
    now = int(time.time())
    if issued_ts > now + 60 or (now - issued_ts) > _PIN_SESSION_TTL:
        return False
    expected = _sign_pin_token(issued_ts).split(".", 1)[1]
    return hmac.compare_digest(sig, expected)


def _check_pin_rate_limit(client_ip: str) -> int:
    now = time.time()
    with _PIN_ATTEMPTS_LOCK:
        entry = _PIN_ATTEMPTS.get(client_ip)
        if not entry:
            return 0
        _, lock_until = entry
        if lock_until > now:
            return max(1, int(lock_until - now) + 1)
        return 0


def _record_pin_result(client_ip: str, matched: bool) -> int:
    now = time.time()
    with _PIN_ATTEMPTS_LOCK:
        if matched:
            _PIN_ATTEMPTS.pop(client_ip, None)
            return 0
        if len(_PIN_ATTEMPTS) >= 1024:
            expired = [ip for ip, (_, lu) in _PIN_ATTEMPTS.items() if lu and lu <= now]
            for ip in expired:
                _PIN_ATTEMPTS.pop(ip, None)
            while len(_PIN_ATTEMPTS) >= 512:
                _PIN_ATTEMPTS.pop(next(iter(_PIN_ATTEMPTS)), None)
        fails, lock_until = _PIN_ATTEMPTS.get(client_ip, (0, 0.0))
        if lock_until and lock_until <= now:
            fails = 0
            lock_until = 0.0
        fails += 1
        if fails >= _PIN_MAX_FAILS:
            lock_until = now + _PIN_LOCKOUT_SECONDS
            _PIN_ATTEMPTS[client_ip] = (fails, lock_until)
            return _PIN_LOCKOUT_SECONDS
        _PIN_ATTEMPTS[client_ip] = (fails, 0.0)
        return 0


_status_cache = {"data": None, "timestamp": 0}
_status_lock = threading.Lock()

_advanced_cache = {"data": None, "timestamp": 0}
_advanced_lock = threading.Lock()

def invalidate_status_cache():
    with _status_lock:
        _status_cache["timestamp"] = 0

def invalidate_advanced_cache():
    with _advanced_lock:
        _advanced_cache["timestamp"] = 0

_global_standby = False
_global_standby_lock = threading.Lock()

def refresh_runtime_config():
    global CAMERA_IP, CAMERA_PORT, TOKEN_HEX, TOKEN, DID, CCTV_NAME, CCTV_MODEL, CCTV_LENS_MODE, XIAOMI_USER_ID, XIAOMI_USER_EMAIL, CCTV_PIN
    load_env(os.path.join(BASE_DIR, ".env"))
    CAMERA_IP = os.environ.get("CCTV_CAMERA_IP", "192.168.1.100")
    CAMERA_PORT = int(os.environ.get("CCTV_CAMERA_PORT", 54321))
    TOKEN_HEX = os.environ.get("CCTV_TOKEN_HEX", "0" * 32)
    TOKEN = bytes.fromhex(TOKEN_HEX)
    DID = os.environ.get("CCTV_DID", "0")
    CCTV_NAME = os.environ.get("CCTV_NAME", "Xiaomi CCTV")
    CCTV_MODEL = os.environ.get("CCTV_MODEL", "chuangmi.camera.075ae1")
    CCTV_LENS_MODE = os.environ.get("CCTV_LENS_MODE", "dual")
    XIAOMI_USER_ID = os.environ.get("XIAOMI_USER_ID", "-")
    XIAOMI_USER_EMAIL = os.environ.get("XIAOMI_USER_EMAIL", "Connected Account")
    CCTV_PIN = os.environ.get("CCTV_PIN", "").strip()

def get_wizard_configuration_status():
    cam_ip = os.environ.get("CCTV_CAMERA_IP", "").strip()
    token = os.environ.get("CCTV_TOKEN_HEX", "").strip()
    did = os.environ.get("CCTV_DID", "").strip()
    is_valid = bool(cam_ip and cam_ip != "192.168.1.100" and token and token != "0"*32 and did)
    return {
        "configured": is_valid,
        "camera": {
            "ip": cam_ip,
            "did": did,
            "name": os.environ.get("CCTV_NAME", "Xiaomi CCTV"),
            "model": os.environ.get("CCTV_MODEL", "chuangmi.camera.075ae1"),
            "lens_type": os.environ.get("CCTV_LENS_MODE", "dual"),
            "region": os.environ.get("XIAOMI_REGION", "sg")
        }
    }

ADVANCED_PROP_MAP = {
    # Tampilan & Optik Kamera
    "image_flip": {"siid": 2, "piid": 4, "type": int},
    "time_watermark": {"siid": 2, "piid": 5, "type": bool},
    "wdr_mode": {"siid": 2, "piid": 6, "type": bool},
    "glimmer_color": {"siid": 2, "piid": 7, "type": bool},

    # Perangkat Fisik Kamera
    "status_led": {"siid": 4, "piid": 1, "type": bool},
    "speaker_volume": {"siid": 6, "piid": 1, "type": int},
}

def is_device_authenticated():
    status = get_wizard_configuration_status()
    return bool(status.get("configured", False) and TOKEN_HEX and TOKEN_HEX != "0" * 32)

def get_advanced_camera_status():
    now = time.time()
    with _advanced_lock:
        if _advanced_cache["data"] is not None and (now - _advanced_cache["timestamp"]) < 4.0:
            return _advanced_cache["data"]

    prop_queries = [
        {"key": "image_flip", "siid": 2, "piid": 4},
        {"key": "time_watermark", "siid": 2, "piid": 5},
        {"key": "wdr_mode", "siid": 2, "piid": 6},
        {"key": "glimmer_color", "siid": 2, "piid": 7},
        {"key": "status_led", "siid": 4, "piid": 1},
        {"key": "speaker_volume", "siid": 6, "piid": 1},
        {"key": "sd_status", "siid": 3, "piid": 1},
        {"key": "sd_total", "siid": 3, "piid": 2},
        {"key": "sd_free", "siid": 3, "piid": 3},
        {"key": "sd_used", "siid": 3, "piid": 4},
    ]

    out = {}
    chunk_size = 5
    for i in range(0, len(prop_queries), chunk_size):
        chunk = prop_queries[i:i+chunk_size]
        req = [{"did": DID, "siid": p["siid"], "piid": p["piid"]} for p in chunk]
        try:
            res = send_miio_rpc("get_properties", req, timeout=2.0)
            for p, item in zip(chunk, res.get("result", [])):
                if item.get("code") == 0:
                    out[p["key"]] = item.get("value")
        except Exception:
            pass
        time.sleep(0.03)

    sd_status = out.get("sd_status")
    sd_status_map = {
        0: "Normal",
        1: "Tidak Terdeteksi",
        2: "Penyimpanan Penuh",
        3: "Rusak / Error",
        4: "Sedang Diformat",
        5: "Dikeluarkan (Ejected)",
        6: "Sedang Diperbaiki",
        8: "Belum Diinisialisasi"
    }
    total_kb = out.get("sd_total") or 0
    free_kb = out.get("sd_free") or 0
    used_kb = out.get("sd_used") or (total_kb - free_kb if total_kb >= free_kb else 0)

    data = {
        "image_flip": out.get("image_flip", 0),
        "time_watermark": bool(out.get("time_watermark", True)),
        "wdr_mode": bool(out.get("wdr_mode", True)),
        "glimmer_color": bool(out.get("glimmer_color", True)),
        "status_led": bool(out.get("status_led", True)),
        "speaker_volume": int(out.get("speaker_volume", 100)),
        "sdcard": {
            "status": sd_status if sd_status is not None else 1,
            "status_text": sd_status_map.get(sd_status, "Tidak Diketahui"),
            "total_mb": round(total_kb / 1024, 1),
            "free_mb": round(free_kb / 1024, 1),
            "used_mb": round(used_kb / 1024, 1),
        }
    }
    with _advanced_lock:
        _advanced_cache["data"] = data
        _advanced_cache["timestamp"] = now
    return data

def send_miio_rpc(method, params, timeout=2.5):
    hello = bytes.fromhex("21310020ffffffffffffffffffffffffffffffffffffffffffffffffffffffff")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(hello, (CAMERA_IP, CAMERA_PORT))
        resp, _ = sock.recvfrom(1024)
        dev_id, stamp = resp[8:12], resp[12:16]

        key = hashlib.md5(TOKEN).digest()
        iv = hashlib.md5(key + TOKEN).digest()

        req = {"id": int(time.time() * 1000) % 100000, "method": method, "params": params}
        payload = json.dumps(req).encode()
        pad_len = 16 - (len(payload) % 16)
        padded = payload + bytes([pad_len] * pad_len)
        encrypted = AES.new(key, AES.MODE_CBC, iv).encrypt(padded)

        length = 32 + len(encrypted)
        header = bytes.fromhex("2131") + length.to_bytes(2, "big") + bytes(4) + dev_id + stamp
        checksum = hashlib.md5(header[:16] + TOKEN + encrypted).digest()
        packet = header[:16] + checksum + encrypted

        sock.sendto(packet, (CAMERA_IP, CAMERA_PORT))
        res_data, _ = sock.recvfrom(4096)
        decrypted = AES.new(key, AES.MODE_CBC, iv).decrypt(res_data[32:])
        return json.loads(decrypted[:-decrypted[-1]].decode())
    finally:
        sock.close()

class CCTVHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=PUBLIC_DIR, **kwargs)

    def setup(self):
        super().setup()
        try:
            self.request.settimeout(15.0)
        except Exception:
            pass

    def _get_client_ip(self) -> str:
        peer_ip = self.client_address[0] if self.client_address else "unknown"
        if peer_ip in ("127.0.0.1", "::1"):
            real_ip = self.headers.get("X-Real-IP", "").strip()
            if real_ip:
                return real_ip
            xff = self.headers.get("X-Forwarded-For", "").strip()
            if xff:
                return xff.split(",")[-1].strip()
        return peer_ip

    def _build_pin_cookie(self, value: str, max_age: int) -> str:
        parts = [
            f"{_PIN_COOKIE_NAME}={value}",
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={max_age}",
        ]
        if self.headers.get("X-Forwarded-Proto", "").lower() == "https":
            parts.append("Secure")
        return "; ".join(parts)

    def _is_pin_unlocked(self) -> bool:
        return _verify_pin_cookie(self.headers.get("Cookie", ""))

    def _require_pin_unlocked(self) -> bool:
        if self._is_pin_unlocked():
            return True
        self.send_json({
            "success": False,
            "pin_required": True,
            "error": "PIN keamanan diperlukan untuk aksi ini",
        }, status=401)
        return False

    def _call_miio_or_502(self, method, params, timeout=2.5):
        try:
            return send_miio_rpc(method, params, timeout=timeout)
        except Exception as e:
            self.send_json({"success": False, "error": f"Kamera tidak merespons: {e}"}, status=502)
            return None

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urlparse(self.path)
        if any(part.startswith(".") for part in parsed.path.split("/") if part):
            self.send_error(403, "Forbidden")
            return
        if parsed.path == "/api/status":
            self.handle_api_status()
        elif parsed.path == "/api/streams/standby":
            self.send_json({"standby": _global_standby})
        elif parsed.path == "/api/pin/status":
            self.send_json({
                "pin_enabled": _is_pin_enabled(),
                "unlocked": self._is_pin_unlocked(),
            })
        elif parsed.path == "/api/wizard/check":
            self.send_json(get_wizard_configuration_status())
        elif parsed.path == "/api/wizard/status":
            self.send_json(wizard_session.poll_qr_status())
        elif parsed.path == "/api/wizard/devices":
            devices = wizard_session.discover_cameras()
            if not devices.get("cameras"):
                status = get_wizard_configuration_status()
                if status.get("configured") and status.get("camera"):
                    cam = status["camera"]
                    devices = {
                        "success": True,
                        "cameras": [{
                            "name": CCTV_NAME or "Xiaomi CCTV",
                            "did": str(DID),
                            "model": cam.get("model", "chuangmi.camera.075ae1"),
                            "ip": CAMERA_IP,
                            "lens_type": cam.get("lens_type", "dual"),
                            "region": os.environ.get("XIAOMI_REGION", "sg")
                        }]
                    }
            else:
                devices = {
                    **devices,
                    "cameras": [
                        {k: v for k, v in c.items() if k != "token"}
                        for c in devices.get("cameras", [])
                    ]
                }
            self.send_json(devices)
        elif parsed.path == "/api/ping":
            self.handle_api_ping()
        elif parsed.path == "/api/auth/status":
            self.handle_auth_status()
        elif parsed.path.startswith("/api/snapshot/"):
            self.handle_snapshot(parsed.path)
        elif parsed.path in ("/settings", "/settings/"):
            self.path = "/settings.html"
            super().do_GET()
        elif parsed.path == "/api/camera/advanced":
            if not is_device_authenticated():
                self.send_json({"success": False, "authenticated": False, "error": "Autentikasi akun Xiaomi diperlukan"}, status=401)
                return
            adv_data = get_advanced_camera_status()
            self.send_json({
                "success": True,
                "authenticated": True,
                "data": adv_data,
                "camera": {
                    "name": CCTV_NAME,
                    "model": CCTV_MODEL,
                    "lens_type": CCTV_LENS_MODE
                }
            })
        elif parsed.path == "/api/record/status":
            self.send_json(recorder.get_status())
        elif parsed.path == "/api/youtube/status":
            self.send_json(youtube_streamer.get_status())
        elif parsed.path == "/api/recordings":
            self.send_json({
                "recordings": recorder.list_recordings(),
                "status": recorder.get_status()
            })
        elif parsed.path.startswith("/api/recordings/") and parsed.path.endswith("/stream"):
            # Format: /api/recordings/<filename>/stream
            parts = parsed.path.strip("/").split("/")
            if len(parts) >= 4:
                filename = parts[2]
                self.handle_video_stream(filename, as_attachment=False)
            else:
                self.send_error(400, "Invalid stream URL")
        elif parsed.path.startswith("/api/recordings/") and parsed.path.endswith("/download"):
            # Format: /api/recordings/<filename>/download
            parts = parsed.path.strip("/").split("/")
            if len(parts) >= 4:
                filename = parts[2]
                self.handle_video_stream(filename, as_attachment=True)
            else:
                self.send_error(400, "Invalid download URL")
        else:
            super().do_GET()

    def _is_same_origin(self) -> bool:
        origin = self.headers.get("Origin", "").strip()
        if not origin:
            return True
        try:
            origin_host = (urlparse(origin).hostname or "").lower()
        except Exception:
            return False
        req_host = (self.headers.get("Host", "").split(":")[0] or "").lower()
        if origin_host in ("127.0.0.1", "localhost", "::1") and req_host in ("127.0.0.1", "localhost", "::1"):
            return True
        return bool(origin_host and origin_host == req_host)

    def do_OPTIONS(self):
        if not self._is_same_origin():
            self.send_error(403, "Cross-origin request forbidden")
            return
        self.send_response(204)
        origin = self.headers.get("Origin")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
        self.end_headers()

    def do_DELETE(self):
        if not self._is_same_origin():
            self.send_json({"success": False, "error": "Cross-origin request forbidden"}, status=403)
            return
        if not self._require_pin_unlocked():
            return
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/recordings/"):
            filename = parsed.path.replace("/api/recordings/", "").strip("/")
            success, msg = recorder.delete_recording(filename)
            self.send_json({"success": success, "message": msg}, status=200 if success else 400)
        else:
            self.send_error(404, "Endpoint not found")

    def do_POST(self):
        global _global_standby
        if not self._is_same_origin():
            self.send_json({"success": False, "error": "Cross-origin request forbidden"}, status=403)
            return
        parsed = urlparse(self.path)
        raw_cl = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_cl)
        except (ValueError, TypeError):
            self.send_json({"success": False, "error": "Invalid Content-Length"}, status=400)
            return
        if length < 0:
            self.send_json({"success": False, "error": "Invalid Content-Length"}, status=400)
            return
        if length > 65536:
            self.send_json({"success": False, "error": "Payload too large"}, status=413)
            return
        body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(body.decode("utf-8")) if body else {}
        except Exception:
            data = {}

        if parsed.path == "/api/pin/verify":
            if not _is_pin_enabled():
                self.send_json({"success": True, "pin_enabled": False, "unlocked": True})
                return
            client_ip = self._get_client_ip()
            retry_after = _check_pin_rate_limit(client_ip)
            if retry_after > 0:
                self.send_json({
                    "success": False,
                    "locked": True,
                    "retry_after": retry_after,
                    "error": f"Terlalu banyak percobaan PIN. Coba lagi dalam {retry_after} detik.",
                }, status=429)
                return
            pin_input = str(data.get("pin", "")).strip()
            matched = hmac.compare_digest(pin_input.encode("utf-8"), CCTV_PIN.strip().encode("utf-8"))
            lock_secs = _record_pin_result(client_ip, matched)
            if not matched:
                if lock_secs > 0:
                    self.send_json({
                        "success": False,
                        "locked": True,
                        "retry_after": lock_secs,
                        "error": f"Terlalu banyak percobaan PIN. Coba lagi dalam {lock_secs} detik.",
                    }, status=429)
                else:
                    self.send_json({"success": False, "locked": False, "error": "PIN salah"}, status=403)
                return
            token = _sign_pin_token(int(time.time()))
            cookie_hdr = self._build_pin_cookie(token, _PIN_SESSION_TTL)
            self.send_json(
                {"success": True, "pin_enabled": True, "unlocked": True},
                extra_headers=[("Set-Cookie", cookie_hdr)],
            )
            return

        if parsed.path == "/api/pin/lock":
            cookie_hdr = self._build_pin_cookie("", 0)
            self.send_json(
                {"success": True, "pin_enabled": _is_pin_enabled(), "unlocked": not _is_pin_enabled()},
                extra_headers=[("Set-Cookie", cookie_hdr)],
            )
            return

        if not self._require_pin_unlocked():
            return

        if parsed.path == "/api/control/light":
            state = bool(data.get("state", False))
            res = self._call_miio_or_502("set_properties", [{"did": DID, "siid": 16, "piid": 1, "value": state}])
            if res is None:
                return
            invalidate_status_cache()
            self.send_json({"success": True, "result": res, "state": state})

        elif parsed.path == "/api/control/power":
            state = bool(data.get("state", True))
            res = self._call_miio_or_502("set_properties", [{"did": DID, "siid": 2, "piid": 1, "value": state}])
            if res is None:
                return
            invalidate_status_cache()
            self.send_json({"success": True, "result": res, "state": state})

        elif parsed.path == "/api/control/nightshot":
            try:
                val = int(data.get("value", 2))
            except (ValueError, TypeError) as e:
                self.send_json({"success": False, "error": f"Nilai nightshot tidak valid: {e}"}, status=400)
                return
            res = self._call_miio_or_502("set_properties", [{"did": DID, "siid": 2, "piid": 3, "value": val}])
            if res is None:
                return
            invalidate_status_cache()
            self.send_json({"success": True, "result": res, "value": val})

        elif parsed.path == "/api/action/p2p":
            res = self._call_miio_or_502("action", {"did": DID, "siid": 9, "aiid": 1, "in": []})
            if res is None:
                return
            self.send_json({"success": True, "result": res})

        elif parsed.path == "/api/action/reboot":
            res = self._call_miio_or_502("action", {"did": DID, "siid": 2, "aiid": 2, "in": []})
            if res is None:
                return
            invalidate_status_cache()
            self.send_json({"success": True, "result": res})

        elif parsed.path == "/api/control/siren":
            res = self._call_miio_or_502("action", {"did": DID, "siid": 20, "aiid": 1, "in": []})
            if res is None:
                return
            self.send_json({"success": True, "result": res})

        elif parsed.path == "/api/control/ai":
            prop_type = data.get("type", "")
            val = bool(data.get("value", False))
            if prop_type == "motion":
                res = self._call_miio_or_502("set_properties", [{"did": DID, "siid": 5, "piid": 1, "value": val}])
                if res is None:
                    return
            elif prop_type == "human":
                res = self._call_miio_or_502("set_properties", [{"did": DID, "siid": 8, "piid": 6, "value": val}])
                if res is None:
                    return
            elif prop_type == "car":
                res = self._call_miio_or_502("set_properties", [{"did": DID, "siid": 8, "piid": 21, "value": val}])
                if res is None:
                    return
            else:
                res = None
            invalidate_status_cache()
            self.send_json({"success": True, "result": res, "type": prop_type, "value": val})

        elif parsed.path == "/api/control/ptz":
            self.send_json({"success": False, "message": f"Kamera {CCTV_NAME} bertipe Fixed Lens (tanpa motor mekanis PTZ)"})

        elif parsed.path == "/api/telegram/test":
            token = str(data.get("bot_token", "")).strip()
            chat_id = str(data.get("chat_id", "")).strip()
            if not token or not chat_id:
                self.send_json({"success": False, "error": "Token dan Chat ID Telegram wajib diisi"}, status=400)
            elif not _RE_TELEGRAM_TOKEN.match(token) or not _RE_TELEGRAM_CHAT_ID.match(chat_id):
                self.send_json({"success": False, "error": "Format Token Bot atau Chat ID Telegram tidak valid"}, status=400)
            else:
                try:
                    with urllib.request.urlopen(f"{GO2RTC_API}/api/frame.jpeg?src={STREAM_LEFT}", timeout=6) as resp:
                        img_bytes = resp.read()

                    boundary = "----TelegramFormBoundaryCCTV789"
                    parts = []
                    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n".encode())
                    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n[ALERT] Notifikasi Snapshot CCTV {CCTV_NAME}\nWaktu: {time.strftime('%d %b %Y %H:%M:%S')}\nStatus: Pemantauan Aktif\r\n".encode())
                    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"cctv_snapshot.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n".encode() + img_bytes + b"\r\n")
                    parts.append(f"--{boundary}--\r\n".encode())
                    req_body = b"".join(parts)

                    t_req = urllib.request.Request(
                        f"https://api.telegram.org/bot{token}/sendPhoto",
                        data=req_body,
                        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}
                    )
                    with urllib.request.urlopen(t_req, timeout=12) as t_resp:
                        t_data = json.loads(t_resp.read().decode())
                        self.send_json({"success": True, "telegram": t_data})
                except Exception as e:
                    self.send_json({"success": False, "error": str(e)})

        elif parsed.path == "/api/record/timelapse":
            lens = data.get("lens", "left")
            ok, msg = recorder.generate_timelapse(lens)
            self.send_json({"success": ok, "filename": msg if ok else None, "error": None if ok else msg})

        # DVR / Recording Endpoints
        elif parsed.path == "/api/record/start":
            lens = data.get("lens", "both")
            res = recorder.start_manual(lens)
            self.send_json({"success": True, "result": res, "status": recorder.get_status()})

        elif parsed.path == "/api/record/stop":
            lens = data.get("lens", "both")
            res = recorder.stop_manual(lens)
            self.send_json({"success": True, "result": res, "status": recorder.get_status()})

        elif parsed.path == "/api/record/settings":
            new_status = recorder.update_config(data)
            self.send_json({"success": True, "status": new_status})

        elif parsed.path == "/api/recordings/delete":
            filename = data.get("filename", "")
            success, msg = recorder.delete_recording(filename)
            self.send_json({"success": success, "message": msg, "status": recorder.get_status()})

        # Xiaomi Auth Endpoints (Deprecated: Password login removed, use QR Setup Wizard)
        elif parsed.path in ("/api/auth/login", "/api/auth/verify_otp"):
            self.send_json({
                "success": False,
                "error": "Endpoint autentikasi password sudah dinonaktifkan. Gunakan Setup Wizard QR (/api/wizard/start)."
            }, status=410)

        elif parsed.path == "/api/wizard/start":
            self.send_json(wizard_session.start_qr_session())

        elif parsed.path == "/api/wizard/save":
            did = str(data.get("did", "")).strip()
            custom_ip = str(data.get("ip", "")).strip()
            cam_info = None
            for c in wizard_session.discovered_cameras:
                if str(c.get("did")) == did:
                    cam_info = dict(c)
                    break

            if not cam_info:
                if is_device_authenticated() and did == str(DID):
                    existing_pass_token = ""
                    yaml_path = os.path.join(BASE_DIR, "go2rtc.yaml")
                    if os.path.exists(yaml_path):
                        try:
                            with open(yaml_path, "r", encoding="utf-8") as yf:
                                m = re.search(r'^\s*"[^"]+"\s*:\s*(V1:[^\r\n]+)', yf.read(), re.MULTILINE)
                                if m:
                                    existing_pass_token = m.group(1).strip()
                        except Exception:
                            pass
                    cam_info = {
                        "did": str(DID),
                        "ip": custom_ip or CAMERA_IP,
                        "token": TOKEN_HEX,
                        "name": CCTV_NAME,
                        "model": CCTV_MODEL,
                        "lens_type": CCTV_LENS_MODE,
                        "region": os.environ.get("XIAOMI_REGION", "sg"),
                        "user_id": XIAOMI_USER_ID if XIAOMI_USER_ID != "-" else "",
                        "email": XIAOMI_USER_EMAIL,
                        "pass_token": existing_pass_token,
                    }
                elif not is_device_authenticated():
                    cam_info = {
                        "did": did,
                        "ip": custom_ip or data.get("ip", "192.168.1.11"),
                        "token": data.get("token", "0" * 32),
                        "name": data.get("name", "Xiaomi CCTV"),
                        "model": data.get("model", "chuangmi.camera.075ae1"),
                        "lens_type": data.get("lens_type", "dual"),
                        "region": data.get("region", wizard_session.active_region),
                    }
                else:
                    self.send_json({
                        "success": False,
                        "error": "Sesi Setup Wizard belum diotorisasi. Silakan scan QR login terlebih dahulu."
                    }, status=403)
                    return

            if custom_ip:
                cam_info["ip"] = custom_ip

            try:
                cam_info = sanitize_camera_data(cam_info)
            except ValueError as ve:
                self.send_json({"success": False, "error": str(ve)}, status=400)
                return

            ok = wizard_session.apply_camera_config(cam_info, base_dir=BASE_DIR)
            if ok:
                refresh_runtime_config()
                try:
                    req = urllib.request.Request(f"{GO2RTC_API}/api/restart", data=b"", method="POST")
                    urllib.request.urlopen(req, timeout=3)
                except:
                    pass
                safe_cam = {k: v for k, v in cam_info.items() if k not in ("token", "pass_token")}
                self.send_json({"success": True, "message": "Konfigurasi kamera berhasil disimpan dan diterapkan!", "camera": safe_cam})
            else:
                self.send_json({"success": False, "error": "Gagal menyimpan konfigurasi kamera"}, status=500)

        elif parsed.path == "/api/auth/reload_streams":
            try:
                yaml_path = os.path.join(BASE_DIR, "go2rtc.yaml")
                streams_info = {}
                if os.path.exists(yaml_path):
                    with open(yaml_path, "r", encoding="utf-8") as yf:
                        cfg_text = yf.read()
                    for sname in (STREAM_LEFT, STREAM_RIGHT):
                        if f"{sname}:" in cfg_text:
                            streams_info[sname] = {"configured": True}
                self.send_json({"success": True, "streams": streams_info})
            except Exception as e:
                self.send_json({"success": False, "error": str(e)})

        elif parsed.path == "/api/youtube/start":
            stream_key = data.get("stream_key")
            if stream_key is not None and str(stream_key).strip() and not validate_stream_key(str(stream_key)):
                self.send_json({"success": False, "error": "Format Stream Key YouTube tidak valid.", "message": "Format Stream Key YouTube tidak valid."}, status=400)
                return
            lens = data.get("lens")
            quality = data.get("quality")
            silent_audio = data.get("silent_audio")
            auto_start = data.get("auto_start")
            layout_options = {k: data[k] for k in ("layout", "swap", "fit", "pip_corner", "pip_size") if k in data}
            success, msg = youtube_streamer.start(
                stream_key=stream_key,
                lens=lens,
                quality=quality,
                silent_audio=silent_audio,
                auto_start=auto_start,
                layout_options=layout_options
            )
            if success:
                with _global_standby_lock:
                    _global_standby = False
                invalidate_status_cache()
            self.send_json({"success": success, "message": msg, "status": youtube_streamer.get_status()}, status=200 if success else 400)

        elif parsed.path == "/api/youtube/stop":
            success, msg = youtube_streamer.stop()
            self.send_json({"success": success, "message": msg, "status": youtube_streamer.get_status()})

        elif parsed.path == "/api/youtube/config":
            if "stream_key" in data and data["stream_key"]:
                raw_key = str(data["stream_key"]).strip()
                if not validate_stream_key(raw_key):
                    self.send_json({"success": False, "error": "Format Stream Key YouTube tidak valid."}, status=400)
                    return
                youtube_streamer.config["stream_key"] = raw_key
            if data.get("lens") in ("left", "right", "both"):
                youtube_streamer.config["lens"] = data["lens"]
            layout_options = {k: data[k] for k in ("layout", "swap", "fit", "pip_corner", "pip_size") if k in data}
            if layout_options:
                youtube_streamer.config.update(normalize_layout_options({**youtube_streamer.config, **layout_options}))
            if data.get("quality") in QUALITY_CHOICES:
                youtube_streamer.config["quality"] = data["quality"]
            if "silent_audio" in data:
                youtube_streamer.config["silent_audio"] = bool(data["silent_audio"])
            if "auto_start" in data:
                youtube_streamer.config["auto_start"] = bool(data["auto_start"])
            youtube_streamer.save_config()
            self.send_json({"success": True, "status": youtube_streamer.get_status()})

        elif parsed.path == "/api/streams/standby":
            target_standby = bool(data.get("standby", not _global_standby))
            with _global_standby_lock:
                _global_standby = target_standby
            invalidate_status_cache()

            if _global_standby:
                if hasattr(youtube_streamer, "pause_for_standby"):
                    youtube_streamer.pause_for_standby()
                if hasattr(recorder, "pause_for_standby"):
                    recorder.pause_for_standby()
                try:
                    req = urllib.request.Request(f"{GO2RTC_API}/api/restart", data=b"", method="POST")
                    urllib.request.urlopen(req, timeout=3)
                except Exception:
                    pass
            else:
                if hasattr(youtube_streamer, "resume_from_standby"):
                    youtube_streamer.resume_from_standby()
                if hasattr(recorder, "resume_from_standby"):
                    recorder.resume_from_standby()

            self.send_json({"success": True, "standby": _global_standby})

        elif parsed.path == "/api/streams/release":
            with _global_standby_lock:
                _global_standby = True
            invalidate_status_cache()
            if hasattr(youtube_streamer, "pause_for_standby"):
                youtube_streamer.pause_for_standby()
            if hasattr(recorder, "pause_for_standby"):
                recorder.pause_for_standby()
            try:
                req = urllib.request.Request(f"{GO2RTC_API}/api/restart", data=b"", method="POST")
                urllib.request.urlopen(req, timeout=3)
                self.send_json({"success": True, "standby": True, "message": "Semua sesi streaming kamera berhasil dilepas secara instan."})
            except Exception as e:
                self.send_json({"success": False, "error": str(e)}, status=500)

        elif parsed.path == "/api/camera/advanced":
            if not is_device_authenticated():
                self.send_json({"success": False, "authenticated": False, "error": "Autentikasi akun Xiaomi diperlukan"}, status=401)
                return
            prop_name = str(data.get("property", "")).strip()
            if prop_name not in ADVANCED_PROP_MAP:
                self.send_json({"success": False, "error": f"Properti tidak dikenal: {prop_name}"}, status=400)
                return
            prop_info = ADVANCED_PROP_MAP[prop_name]
            raw_val = data.get("value")
            try:
                target_val = bool(raw_val) if prop_info["type"] is bool else int(raw_val)
            except Exception as e:
                self.send_json({"success": False, "error": f"Nilai tidak valid: {e}"}, status=400)
                return

            res = self._call_miio_or_502("set_properties", [{
                "did": DID,
                "siid": prop_info["siid"],
                "piid": prop_info["piid"],
                "value": target_val
            }])
            if res is None:
                return
            invalidate_advanced_cache()
            invalidate_status_cache()
            self.send_json({
                "success": True,
                "authenticated": True,
                "property": prop_name,
                "value": target_val,
                "result": res
            })

        elif parsed.path == "/api/camera/sdcard":
            self.send_json({"success": False, "authenticated": True, "error": "Fitur manipulasi MicroSD dinonaktifkan demi stabilitas kamera dan kompatibilitas aplikasi Mi Home."}, status=400)

        else:
            self.send_error(404, "Endpoint not found")

    def _stream_file_range(self, filepath: str, start: int, length: int):
        with open(filepath, "rb") as f:
            f.seek(start)
            remaining = length
            chunk_size = 64 * 1024
            while remaining > 0:
                buf = f.read(min(remaining, chunk_size))
                if not buf:
                    break
                try:
                    self.wfile.write(buf)
                except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
                    break
                remaining -= len(buf)

    def handle_video_stream(self, filename, as_attachment=False):
        clean_name = os.path.basename(filename)
        if clean_name != filename or not _RE_MP4_FILENAME.match(clean_name):
            self.send_error(400, "Invalid filename")
            return

        storage_dir = os.path.realpath(recorder.config["storage_dir"])
        filepath = os.path.realpath(os.path.join(storage_dir, clean_name))
        if not filepath.startswith(storage_dir + os.sep) or not os.path.isfile(filepath):
            self.send_error(404, "Recording not found")
            return

        try:
            file_size = os.path.getsize(filepath)
        except Exception as e:
            self.send_error(500, f"Cannot stat file: {e}")
            return

        try:
            self.request.settimeout(60.0)
        except Exception:
            pass

        if as_attachment:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Disposition", f'attachment; filename="{clean_name}"')
            self.send_header("Content-Length", str(file_size))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self._stream_file_range(filepath, 0, file_size)
            return

        range_header = self.headers.get("Range")
        if range_header:
            try:
                byte_range = range_header.strip().split("=")[1]
                parts = byte_range.split("-")
                start = int(parts[0]) if parts[0] else 0
                end = int(parts[1]) if parts[1] else file_size - 1
            except Exception:
                start = 0
                end = file_size - 1

            if start >= file_size or end >= file_size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return

            chunk_length = end - start + 1
            self.send_response(206)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.send_header("Content-Length", str(chunk_length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self._stream_file_range(filepath, start, chunk_length)
        else:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(file_size))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self._stream_file_range(filepath, 0, file_size)

    def handle_api_status(self):
        now = time.time()
        with _status_lock:
            if _status_cache["data"] is not None and (now - _status_cache["timestamp"]) < 4.0:
                cached = dict(_status_cache["data"])
                cached["standby"] = _global_standby
                self.send_json(cached)
                return

        try:
            info = send_miio_rpc("miIO.info", [])
            props = send_miio_rpc("get_properties", [
                {"did": DID, "siid": 2, "piid": 1},   # Power
                {"did": DID, "siid": 16, "piid": 1},  # Light
                {"did": DID, "siid": 2, "piid": 3},   # Nightshot
                {"did": DID, "siid": 9, "piid": 1},   # Video Codec
                {"did": DID, "siid": 9, "piid": 9},   # Resolution
                {"did": DID, "siid": 5, "piid": 1},   # Motion Detection
                {"did": DID, "siid": 8, "piid": 6},   # Human Detection
                {"did": DID, "siid": 8, "piid": 21},  # Car Detection
            ])
            info_result = dict(info.get("result", {}) or {})
            info_result.pop("token", None)
            payload = {
                "online": True,
                "info": info_result,
                "properties": props.get("result", []),
                "standby": _global_standby,
                "camera": {
                    "name": CCTV_NAME,
                    "model": CCTV_MODEL,
                    "lens_type": CCTV_LENS_MODE
                },
                "timestamp": now
            }
            with _status_lock:
                _status_cache["data"] = payload
                _status_cache["timestamp"] = now
            self.send_json(payload)
        except Exception as e:
            self.send_json({"online": False, "standby": _global_standby, "error": str(e)}, status=500)

    def handle_api_ping(self):
        start = time.time()
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(1.0)
            s.sendto(bytes.fromhex("21310020ffffffffffffffffffffffffffffffffffffffffffffffffffffffff"), (CAMERA_IP, CAMERA_PORT))
            s.recvfrom(1024)
            rtt_ms = round((time.time() - start) * 1000, 2)
            self.send_json({"alive": True, "rtt_ms": rtt_ms})
        except Exception as e:
            self.send_json({"alive": False, "error": str(e)}, status=500)
        finally:
            if s is not None:
                s.close()

    def handle_auth_status(self):
        try:
            yaml_path = os.path.join(BASE_DIR, "go2rtc.yaml")
            if os.path.exists(yaml_path):
                with open(yaml_path, "r", encoding="utf-8") as yf:
                    cfg_text = yf.read()
            else:
                with urllib.request.urlopen(f"{GO2RTC_API}/api/config", timeout=3) as resp:
                    cfg_text = resp.read().decode("utf-8")
            has_xiaomi = "xiaomi:" in cfg_text and "V1:" in cfg_text
            self.send_json({
                "authenticated": has_xiaomi,
                "user_id": XIAOMI_USER_ID,
                "email": XIAOMI_USER_EMAIL,
                "region": os.environ.get("XIAOMI_REGION", "sg"),
                "did": DID,
                "model": CCTV_MODEL,
                "cctv_name": CCTV_NAME,
                "streams": {
                    "kiri": STREAM_LEFT,
                    "kanan": STREAM_RIGHT
                }
            })
        except Exception as e:
            self.send_json({"authenticated": False, "error": str(e)})

    def handle_snapshot(self, path):
        stream_name = STREAM_RIGHT if "right" in path or "kanan" in path else STREAM_LEFT
        enhance = "enhance=1" in path or "enhance=true" in path or "clarity=1" in path
        try:
            with urllib.request.urlopen(f"{GO2RTC_API}/api/frame.jpeg?src={stream_name}", timeout=6) as resp:
                data = resp.read()

            if enhance and data:
                try:
                    proc = subprocess.Popen(
                        ["ffmpeg", "-v", "error", "-i", "-", "-vf", "cas=0.50", "-q:v", "2", "-f", "image2", "-"],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL
                    )
                    enhanced_data, _ = proc.communicate(input=data, timeout=3)
                    if proc.returncode == 0 and enhanced_data:
                        data = enhanced_data
                except Exception as ex:
                    print(f"[Snapshot Enhance] Fallback to raw frame: {ex}", file=sys.stderr)

            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            self.send_error(502, f"Failed to fetch snapshot from go2rtc: {e}")

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "same-origin")
        if self.path.endswith(".html") or self.path.endswith(".js") or self.path == "/" or ".js?" in self.path:
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        super().end_headers()

    def send_json(self, payload, status=200, extra_headers=None):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        origin = self.headers.get("Origin")
        if origin and self._is_same_origin():
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
        if extra_headers:
            for hdr_name, hdr_val in extra_headers:
                self.send_header(hdr_name, hdr_val)
        self.end_headers()
        self.wfile.write(data)

class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True
    _conn_sem = threading.BoundedSemaphore(64)

    def process_request(self, request, client_address):
        if not self._conn_sem.acquire(timeout=2.0):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: text/plain\r\n"
                    b"Content-Length: 19\r\n"
                    b"Connection: close\r\n\r\n"
                    b"Server busy, retry."
                )
            except Exception:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

_shutdown_lock = threading.Lock()
_shutdown_done = False

def _cleanup_subsystems():
    global _shutdown_done
    with _shutdown_lock:
        if _shutdown_done:
            return
        _shutdown_done = True
    try:
        youtube_streamer.stop()
    except Exception:
        pass
    try:
        recorder.stop_all()
    except Exception:
        pass

if __name__ == "__main__":
    os.makedirs(PUBLIC_DIR, exist_ok=True)
    server = ThreadedTCPServer(("", PORT), CCTVHandler)
    atexit.register(_cleanup_subsystems)

    def _handle_signal(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    recorder.maybe_auto_start()
    youtube_streamer.maybe_auto_start(initial_delay=3.0)
    print(f"CCTV Dashboard Server listening on http://0.0.0.0:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _cleanup_subsystems()
        server.server_close()
