# Troubleshooting Guide

This guide covers common setup issues, network edge cases, and performance tuning for the Xiaomi CW100 surveillance system.

---

## 1. Credentials & Token Extraction

### Symptom: `server.py` cannot communicate with camera (`online: false` or socket timeout)
- **Root Cause:** Incorrect IP address, invalid token hex, or wrong Device ID (DID).
- **Solution:**
  1. Verify the camera is powered on and connected to your local WiFi.
  2. Ping the camera IP: `ping <CAMERA_IP>`.
  3. Extract fresh credentials using the [Xiaomi Cloud Tokens Extractor](https://github.com/PiotrMachowski/Xiaomi-cloud-tokens-extractor):
     ```bash
     bash <(curl -L -s https://raw.githubusercontent.com/PiotrMachowski/Xiaomi-cloud-tokens-extractor/master/token_extractor.sh)
     ```
  4. Select server region: `sg` (Singapore).
  5. Copy the extracted 32-character hexadecimal token and DID into `.env`:
     ```bash
     CCTV_CAMERA_IP=192.168.1.XX
     CCTV_TOKEN_HEX=your_32_char_hex_token
     CCTV_DID=your_device_did
     ```
  6. Restart the dashboard service:
     ```bash
     sudo systemctl restart cctv-dashboard
     ```

---

## 2. Streaming & WebRTC Gateway (`go2rtc`)

### Symptom: WebRTC stream displays loading spinner indefinitely
- **Check 1: Service Status**
  Verify `go2rtc` is actively running:
  ```bash
  pgrep -l go2rtc
  curl -s http://127.0.0.1:1984/api/streams
  ```
- **Check 2: PassToken Expiry**
  Xiaomi session tokens (`PassToken`) expire periodically. If the stream stops working after several weeks:
  1. Open the dashboard modal: **Manajemen Sesi & Akun Xiaomi**.
  2. Click **Sinkronkan Ulang Gateway Stream** or enter your credentials.
  3. Check `go2rtc.log` for session errors:
     ```bash
     tail -n 50 go2rtc.log
     ```
- **Check 3: UDP Firewall / Ports**
  The camera uses UDP port `54321` for local P2P negotiation. Ensure your host firewall (UFW / iptables) allows local UDP traffic:
  ```bash
  sudo ufw allow 54321/udp
  sudo ufw allow 1984/tcp
  sudo ufw allow 8554/tcp
  sudo ufw allow 8555/udp
  ```

---

## 3. Two-Way Audio / Microphone (Intercom)

### Symptom: Microphone button opens error modal or browser blocks permission
- **Root Cause:** Modern mobile and desktop browsers (Google Chrome, Apple Safari) block `navigator.mediaDevices.getUserMedia` when loaded over insecure HTTP connections (except `localhost`).
- **Solution:**
  - **Local Dev:** Connect using `http://localhost:8088` or `http://127.0.0.1:8088`.
  - **Remote / Mobile Access:** Put the dashboard behind a reverse proxy with an SSL/TLS certificate (such as Nginx Proxy Manager, Caddy, or Cloudflare Tunnel) to access via `https://`.
  - **Quick Alarm:** If mic access is unavailable, use the **Bunyikan Sirine Alarm** button which sends an instant hardware command directly over MIIO without requiring browser microphone permissions.

---

## 4. Mobile Browser Backgrounding & Tab Switching

### Symptom: Video reloads or freezes when switching between apps or browser tabs
- **Root Cause:** Mobile operating systems (iOS Safari and Android Chrome) aggressively freeze WebRTC sockets and suspend video elements in inactive background tabs to conserve battery.
- **Solution:**
  The dashboard includes automatic background recovery:
  1. The `<video-rtc background>` attribute keeps WebRTC peers resilient.
  2. A `visibilitychange` and `pageshow` listener automatically recovers frozen video elements upon re-entering the tab without requiring a manual page refresh.
  3. If video freeze persists due to network handoff (e.g. WiFi to 5G), tap the reload button in the lens header.
  4. Short tab switches (under 30 seconds) keep the stream connected. After 30 seconds hidden, the camera session is released and the last frame stays on screen (dimmed, labelled "Menyambung ulang...") until the stream resumes, which can take a few seconds while the camera sends its next keyframe.

---

## 5. DVR & Storage Issues

### Symptom: Recordings are not saving or files are 0 bytes
- **Check 1: FFmpeg Installation**
  Verify FFmpeg is installed and accessible in the system PATH:
  ```bash
  ffmpeg -version
  ```
- **Check 2: Storage Directory Permissions**
  Ensure the user running `server.py` has write permissions to the recordings directory:
  ```bash
  mkdir -p recordings
  chmod 755 recordings
  ```
- **Check 3: Disk Safety Threshold**
  The DVR engine automatically halts recording and purges expired segments if free disk space falls below **5.0 GB** to prevent system lockups. Check remaining disk space:
  ```bash
  df -h
  ```

---

## 6. Device Limit / "Device Telah Maksimum" in Xiaomi Mi Home App

### Symptom: Mi Home mobile app displays "Device limit reached" or "Perangkat telah maksimum"
- **Root Cause:** Xiaomi smart camera hardware (such as CW100 dual-lens) enforces an internal limit of approximately 2 concurrent P2P client streaming sessions in firmware. In unpatched gateways, opening separate connections for Lens 1 and Lens 2 consumes both slots, locking out the mobile app.
- **Solution (Built-in since v0.1.7):**
  1. **P2P Shared-Session Multiplexing (`&shared=1`)**: The patched `go2rtc` gateway multiplexes both lens channels over a single P2P connection to the physical camera, leaving 1 P2P slot permanently available for the official Mi Home app.
  2. **Non-blocking Buffer Isolation**: Camera socket read loops are decoupled from slow web clients, preventing `pop buffer is full` buffer overflows and reconnection storms.
  3. **Instant Standby ("Bebaskan Kamera")**: If needed, tap the **Bebaskan Kamera** button in the dashboard toolbar or mobile drawer to immediately suspend all web streams and release camera P2P sessions with a single click.

---

## 7. Security Hardening & High CPU Troubleshooting

### Symptom: Unexpectedly high CPU usage or concern over exposed API ports
- **How `micam` uses CPU normally:**
  - **Idle / WebRTC Live View / Local DVR (`-c copy`):** ~0–3% CPU (no video transcoding).
  - **YouTube Live Broadcast (`libx264` encoding):** ~50–80% of 1 CPU core while YouTube Live is actively broadcasting.
- **Built-in Security Protections:**
  1. **`go2rtc` Command, Origin & Config Lockdown:** `go2rtc.yaml` and the patched `go2rtc` binary enforce `app.modules` whitelisting, `api.allow_paths` (disabling `/api/config`, `/api/streams`, and `/api/exit`), `exec.allow_paths: ["/nonexistent/disabled"]`, same-host WebSocket `CheckOrigin` validation (no wildcard `origin: "*"`), read-only `/api/streams`, and `IsDirectLoopback` checks on `/api/restart`, `/api/config`, and `/api/xiaomi` (rejecting forwarded proxy headers).
  2. **Setup Wizard, PIN & API Injection Defense:** `sanitize_camera_data()` validates IP addresses via `ipaddress.ip_address` and rejects YAML/env injection on `POST /api/wizard/save`. Set `CCTV_PIN=<pin>` in `.env` and restart `cctv-dashboard` to enforce HMAC-SHA256 cookie auth (with 5-failure / 60s lockout) on all mutating `POST`/`DELETE` routes.
  3. **Token Redaction, File Modes & CSRF Protection:** Secret configs use `0600` permissions, MIIO tokens are redacted from JSON responses, and cross-origin `POST`/`DELETE` requests are blocked (`403 Forbidden`).
- **Deployment Best Practice:**
  Never port-forward ports `8088`, `1984`, or `8554` directly to the public internet. Always keep `micam` inside your local LAN or behind an authenticated private VPN such as **Tailscale** (`tailnet only`), and keep HTTPS `:1985` limited to WebSocket/WebRTC paths only.

---

## 8. YouTube Live 24/7 Continuity & Reconnect Behavior

- **Closing or Idling the Browser Keeps YouTube Live Running:** YouTube Live runs as a server-side `ffmpeg` relay inside `server.py` pulling local RTSP (`127.0.0.1:8554`). Browser inactivity timeouts activate local idle standby (`isLocalIdleStandby`) to save browser/network bandwidth without calling global standby, and closing browser tabs leaves YouTube Live and server DVR untouched.
- **Understanding Status Badges (`LIVE`, `RECONNECTING`, `STANDBY`):**
  - **`RECONNECTING`:** Transient RTSP/RTMPS drop; `youtube_streamer.py` stays active 24/7 with exponential backoff (`5s–60s`) until the relay reconnects automatically. If YouTube Studio explicitly rejects or ends the stream key permanently (`NetStream.Publish.Rejected`, `Stream has ended`, `403 Forbidden`), reconnect stops immediately and displays the reason.
  - **`STANDBY`:** YouTube broadcast was paused intentionally via **Bebaskan Kamera (Standby)** (`POST /api/streams/standby` or `/api/streams/release`), which frees camera P2P slots for Mi Home and automatically resumes YouTube Live when global standby is deactivated.
- **Stopping in `micam` vs Ending in YouTube Studio:**
  - `micam` stops the FFmpeg encoder gracefully via `SIGINT` (`FCUnpublish`/`deleteStream`), but with only a Stream Key (no YouTube OAuth API), **YouTube Studio** controls when the broadcast container closes. Enable **"Enable auto-stop"** in YouTube Studio's Live Control Room stream settings if you want the broadcast on YouTube to end automatically when stopped from `micam`; otherwise click **End Stream** directly in YouTube Studio.
