# REST API Documentation

The CCTV Dashboard Server (`server.py`) exposes a REST API on port `8088`. All requests and responses use standard JSON formatting unless streaming binary media.

---

## 1. System & Hardware Status

### `GET /api/status`
Returns live camera state queried directly via local MIIO protocol (UDP 54321).

**Response (200 OK):**
```json
{
  "online": true,
  "info": {
    "model": "chuangmi.camera.075ae1",
    "mac": "AA:BB:CC:DD:EE:FF",
    "fw_ver": "4.3.7_0320",
    "ap": {
      "ssid": "Home-Network",
      "bssid": "00:11:22:33:44:55",
      "rssi": -42
    }
  },
  "properties": [
    {"did": "1234567890", "siid": 2, "piid": 1, "code": 0, "value": true},
    {"did": "1234567890", "siid": 16, "piid": 1, "code": 0, "value": false},
    {"did": "1234567890", "siid": 2, "piid": 3, "code": 0, "value": 2},
    {"did": "1234567890", "siid": 9, "piid": 1, "code": 0, "value": 2},
    {"did": "1234567890", "siid": 9, "piid": 9, "code": 0, "value": 0},
    {"did": "1234567890", "siid": 5, "piid": 1, "code": 0, "value": true},
    {"did": "1234567890", "siid": 8, "piid": 6, "code": 0, "value": true},
    {"did": "1234567890", "siid": 8, "piid": 21, "code": 0, "value": false}
  ],
  "timestamp": 1730300000.123
}
```

### `GET /api/ping`
Tests low-level network round-trip time (RTT) directly to camera UDP port 54321.

**Response (200 OK):**
```json
{
  "alive": true,
  "rtt_ms": 1.42
}
```

### `GET /api/auth/status`
Returns Xiaomi Cloud authentication state and configured stream names.

**Response (200 OK):**
```json
{
  "authenticated": true,
  "user_id": "1234567890",
  "email": "user@example.com",
  "region": "sg",
  "did": "1234567890",
  "model": "chuangmi.camera.075ae1",
  "cctv_name": "Xiaomi CW100 Dual",
  "streams": {
    "kiri": "cctv_lensa_kiri",
    "kanan": "cctv_lensa_kanan"
  }
}
```

---

## 2. Hardware Controls

### `POST /api/control/light`
Toggles the dual LED spotlights.
- **Payload:** `{"state": true}` or `{"state": false}`
- **Response:** `{"success": true, "state": true}`

### `POST /api/control/power`
Toggles camera standby mode (both sensor lenses on/off).
- **Payload:** `{"state": true}` (active) or `{"state": false}` (sleep)
- **Response:** `{"success": true, "state": true}`

### `POST /api/control/nightshot`
Configures night vision / infrared behavior.
- **Payload:** `{"value": 0}` (Off), `{"value": 1}` (Always On), `{"value": 2}` (Auto)
- **Response:** `{"success": true, "value": 2}`

### `POST /api/control/siren`
Triggers the physical emergency siren buzzer on the camera hardware.
- **Payload:** `{}`
- **Response:** `{"success": true, "result": {...}}`

### `POST /api/control/ai`
Toggles individual AI analytics filters on camera firmware.
- **Payload:**
  - `{"type": "motion", "value": true}`
  - `{"type": "human", "value": true}`
  - `{"type": "car", "value": false}`
- **Response:** `{"success": true, "type": "human", "value": true}`

### `POST /api/control/ptz`
Controls physical pan-tilt-zoom motor (if supported by firmware).
- **Payload:** `{"action": "left" | "right" | "up" | "down"}`
- **Response:** `{"success": true, "result": {...}}`

### `POST /api/action/reboot`
Restarts the camera operating system remotely.
- **Payload:** `{}`
- **Response:** `{"success": true, "result": {...}}`

---

## 3. Snapshots & Telegram

### `GET /api/snapshot/<lens>`
Fetches an instant full-resolution JPEG snapshot from the video gateway.
- **Parameters:** `<lens>` can be `kiri`, `left`, `kanan`, or `right`.
- **Response:** `image/jpeg` binary data.

### `POST /api/telegram/send`
Captures a live snapshot and forwards it directly to a Telegram user or group.
- **Payload:**
  ```json
  {
    "bot_token": "123456789:ABCdefGhIJKlmNoPQR",
    "chat_id": "987654321",
    "lens": "left"
  }
  ```
- **Response:** `{"success": true, "telegram": {...}}`

---

## 4. DVR Recording & Playback

### `GET /api/record/status`
Returns active recording state and disk utilization.

**Response (200 OK):**
```json
{
  "active": true,
  "manual_recording": false,
  "config": {
    "enabled": true,
    "segment_minutes": 15,
    "retention_days": 7,
    "record_left": true,
    "record_right": true,
    "storage_dir": "/root/cctv_dashboard/recordings"
  },
  "current_files": {
    "left": "rec_left_20261030_160000.mp4",
    "right": "rec_right_20261030_160000.mp4"
  },
  "disk": {
    "total_gb": 120.5,
    "used_gb": 45.2,
    "free_gb": 75.3,
    "percent": 37.5
  }
}
```

### `POST /api/record/start`
Starts a manual recording session.
- **Payload:** `{"lens": "left" | "right" | "both"}`
- **Response:** `{"success": true, "result": {...}, "status": {...}}`

### `POST /api/record/stop`
Stops an ongoing manual recording session.
- **Payload:** `{"lens": "left" | "right" | "both"}`
- **Response:** `{"success": true, "result": {...}, "status": {...}}`

### `POST /api/record/settings`
Updates DVR operational parameters dynamically without restarting the server.
- **Payload:**
  ```json
  {
    "enabled": true,
    "segment_minutes": 30,
    "retention_days": 14,
    "record_left": true,
    "record_right": true
  }
  ```
- **Response:** `{"success": true, "status": {...}}`

### `GET /api/recordings`
Lists all stored MP4 recording files sorted chronologically.

**Response (200 OK):**
```json
{
  "recordings": [
    {
      "filename": "rec_left_20261030_154500.mp4",
      "lens": "left",
      "size_bytes": 178257920,
      "size_mb": 170.0,
      "mtime": 1730303100.0,
      "timestamp_str": "2026-10-30 16:00:00"
    }
  ],
  "status": {...}
}
```

### `GET /api/recordings/<filename>/stream`
Streams an MP4 file with full **HTTP 206 Partial Content** byte-range support. Supports browser scrubbing, forward seeking, and resumption.

### `GET /api/recordings/<filename>/download`
Initiates a standard file download attachment (`Content-Disposition: attachment`).

### `DELETE /api/recordings/<filename>`
Permanently removes a video recording from disk.
- **Response:** `{"success": true, "message": "Recording deleted successfully"}`

### `POST /api/record/timelapse`
Compiles recent recordings into a timelapse MP4 video.
- **Payload:** `{"lens": "left" | "right"}`
- **Response:** `{"success": true, "filename": "timelapse_left_1730303500.mp4"}`

---

## 5. Xiaomi Cloud Authentication

### `POST /api/auth/login` (Deprecated — `410 Gone`)
Legacy password-based Xiaomi authentication has been retired. Returns `410 Gone`. Use the QR Setup Wizard (`POST /api/wizard/start`) instead.

### `POST /api/auth/verify_otp` (Deprecated — `410 Gone`)
Legacy 2FA OTP forwarding endpoint has been retired. Returns `410 Gone`. Use the QR Setup Wizard (`POST /api/wizard/start`) instead.

### `GET /api/auth/reload_streams`
Triggers go2rtc to reload live streams from configuration.
- **Response:** `{"success": true, "streams": {...}}`

---

## 6. YouTube Live Streaming Relay

### `GET /api/youtube/status`
Returns current YouTube streaming status and configuration. Stream key is masked for privacy.

**Response (200 OK):**
```json
{
  "active": false,
  "reconnecting": false,
  "paused_by_standby": false,
  "fail_count": 0,
  "stream_key_set": true,
  "masked_key": "abcd••••5678",
  "lens": "both",
  "quality": "native",
  "silent_audio": true,
  "auto_start": false,
  "layout": "side",
  "swap": false,
  "fit": "contain",
  "pip_corner": "br",
  "pip_size": 30,
  "started_at": null,
  "uptime_sec": 0,
  "last_error": null
}
```

### `POST /api/youtube/start`
Starts broadcasting the selected camera stream to YouTube Live using FFmpeg RTMP/RTMPS relay.
- **Payload:** Optional JSON configuration updates (see `POST /api/youtube/config`).
- **Response:** `{"success": true, "status": {...}}`

### `POST /api/youtube/stop`
Terminates active YouTube Live broadcasting process.
- **Response:** `{"success": true, "status": {...}}`

### `POST /api/youtube/config`
Persists YouTube streaming configuration parameters to disk (`youtube_config.json`).
- **Payload:**
```json
{
  "stream_key": "live_12345678_abcdefghijk",
  "lens": "both",
  "quality": "native",
  "silent_audio": true,
  "auto_start": false,
  "layout": "side",
  "swap": false,
  "fit": "contain",
  "pip_corner": "br",
  "pip_size": 30
}
```
- Parameters:
  - `lens`: `"left"` (Wide-angle), `"right"` (Telephoto), or `"both"` (Unified dual-lens broadcast).
  - `quality`: `"native"` (2.5K / 1080p unified), `"1080p"`, `"720p"`, or `"720p_eco"` (15fps Capped CRF low-bandwidth mode).
  - `layout`: `"side"` (Side-by-Side), `"stack"` (Vertical Stack), or `"pip"` (Picture-in-Picture).
  - `swap`: `false` (Lens 1 primary) or `true` (Lens 2 primary).
  - `fit`: `"contain"` (Preserve aspect ratio with letterboxing) or `"cover"` (Fill frame with edge crop).
  - `pip_corner`: `"br"` (Bottom Right), `"bl"` (Bottom Left), `"tr"` (Top Right), or `"tl"` (Top Left).
  - `pip_size`: Secondary lens scale percentage (`15` to `50`, default `30`).
- **Response:** `{"success": true, "status": {...}}`

---

## 7. Camera Hardware Stream Standby & Session Release

### `GET /api/streams/standby`
Returns global standby state.
- **Response (200 OK):**
```json
{
  "standby": false
}
```

### `POST /api/streams/standby`
Toggles or sets the global stream standby mode, suspending web streams and releasing camera P2P hardware sessions.
- **Payload:**
```json
{
  "standby": true
}
```
- **Response:** `{"success": true, "standby": true}`

### `POST /api/streams/release`
Instantly terminates active go2rtc camera sessions on demand, freeing all P2P channels for the official Xiaomi Home mobile app.
- **Response:**
```json
{
  "success": true,
  "standby": true,
  "message": "Semua sesi streaming kamera berhasil dilepas secara instan."
}
```

---

## 8. Security & Validation Controls

- **Token Redaction & File Permissions:** `GET /api/status`, `GET /api/wizard/devices`, and `POST /api/wizard/save` automatically strip the 32-character MIIO hardware encryption token (`token`) and Xiaomi `pass_token` before returning JSON payloads. Secret configs (`.env`, `go2rtc.yaml`, `youtube_config.json`, backups) enforce `0600` file mode.
- **CSRF / Same-Origin Protection & Request Bounds:** All mutating endpoints (`POST`, `DELETE`, `OPTIONS`) validate the `Origin` header when present (`403 Forbidden` on cross-origin) and enforce valid non-negative integer `Content-Length` (`<= 65536`, `400`/`413` on invalid payloads). Server request threads are bounded (`BoundedSemaphore(64)`) with `15s` default and `60s` playback socket timeouts.
- **Strict Filename & Config Injection Defense:** Video streaming and deletion validate filenames against `^[A-Za-z0-9][A-Za-z0-9._-]*\.mp4$` with `os.path.realpath` directory containment. Setup Wizard saves validate camera fields via `sanitize_camera_data()` and reject unauthorized DID overwrites (`403`).
- **YouTube Stream Key, Telegram SSRF & DVR Directory Lock:** `POST /api/youtube/start` and `POST /api/youtube/config` require `stream_key` to match `^[A-Za-z0-9_-]{4,128}$`. `POST /api/telegram/test` validates `bot_token` (`^[0-9]{5,16}:[A-Za-z0-9_-]{20,64}$`) and `chat_id` (`^(-?[0-9]{1,24}|@[A-Za-z0-9_]{5,64})$`). `POST /api/record/settings` locks `storage_dir` to the server's configured `CCTV_STORAGE_DIR`.
- **`go2rtc` Gateway & Reverse Proxy Hardening (`:1984`, `:1985`, `127.0.0.1:8554`):**
  - `app.modules` whitelist (`api`, `ws`, `rtsp`, `webrtc`, `mp4`, `mjpeg`, `xiaomi`) disables `exec`, `echo`, `expr`, `ffmpeg` stream redirector, `http`, `ngrok`, `pinggy`, and `debug` at process startup.
  - `api.allow_paths` restricts routes strictly to `/api/ws`, `/api/webrtc`, `/api/frame.jpeg`, and `/api/restart`; wildcard `origin: "*"` is removed; same-host WebSocket `CheckOrigin` compares hostnames ignoring port and rejects foreign origins (`403`).
  - `exec.allow_paths` and `echo.allow_paths` are locked to `["/nonexistent/disabled"]`.
  - Dynamic stream mutation (`PUT`, `PATCH`, `POST`, `DELETE` on `/api/streams` and ad-hoc `GetOrPatch` query creation) is disabled, RTSP `ANNOUNCE` push is blocked, and loopback-only handlers (`/api/restart`, `/api/exit`, `/api/log`, `/api/config`, `/api/xiaomi`) enforce `IsDirectLoopback` (rejecting forwarded `X-Forwarded-For`, `X-Real-IP`, `Forwarded` headers).
  - Nginx `:1985` reverse proxy allows only exact-match `/api/ws` and `/api/webrtc`, returning `403` for all other routes.

---

## 9. Opt-in Dashboard PIN Session Guard (`CCTV_PIN`)

When `CCTV_PIN` is set in `.env`, all mutating `POST` and `DELETE` endpoints require an authenticated session cookie (except `/api/pin/verify` and `/api/pin/lock`). When `CCTV_PIN` is unset/empty, LAN access works without a PIN gate.

### `GET /api/pin/status`
Returns whether server-side PIN enforcement is active and whether the current request session cookie is unlocked.
- **Response:** `{"pin_enabled": true, "unlocked": false}`

### `POST /api/pin/verify`
Validates the PIN against `CCTV_PIN` using constant-time HMAC comparison, issuing an HMAC-SHA256 `cctv_pin_session` cookie (`HttpOnly; SameSite=Strict`, plus `Secure` over HTTPS). Rate-limited to 5 consecutive failures per client IP (locks out for 60s with HTTP `429`).
- **Payload:** `{"pin": "123456"}`
- **Response (200 OK):** `{"success": true, "pin_enabled": true, "unlocked": true}`
- **Errors:** `403 Forbidden` (wrong PIN), `429 Too Many Requests` (rate-limit lockout).

### `POST /api/pin/lock`
Clears the active `cctv_pin_session` cookie (`Max-Age=0`) and re-locks mutating routes until re-verified.
- **Response:** `{"success": true, "pin_enabled": true, "unlocked": false}`
