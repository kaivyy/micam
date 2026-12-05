# System Architecture

This document describes the high-level architecture, network protocols, and data flow of the Xiaomi Outdoor Camera CW100 Dual surveillance and NVR system.

## Overview

The system is designed as a lightweight, self-hosted, and low-latency surveillance gateway for the Xiaomi Outdoor Camera CW100 Dual-Lens (`chuangmi.camera.075ae1`). It bridges proprietary camera protocols (MIIO and TUTK/MISS P2P) into open standards: WebRTC for live viewing, RTSP for NVR ingestion, and MP4 stream copy for local DVR storage.

```mermaid
flowchart TD
    subgraph Camera ["Xiaomi CW100 Hardware"]
        CAM_L1["Primary Lens (Wide Angle)"]
        CAM_L2["Secondary Lens (Telephoto)"]
        CAM_MIIO["MIIO Daemon (UDP 54321 / AES-128-CBC)"]
        CAM_SPK["Physical Speaker (Opus Audio Sink)"]
    end

    subgraph Host ["Host Server / Gateway"]
        subgraph Stream_Gateway ["go2rtc (Port 1984 / 8554)"]
            P2P["Xiaomi P2P Driver (PassToken V1)"]
            WRTC_SRV["WebRTC / WebSocket Engine (:1984)"]
            RTSP_SRV["RTSP Server (:8554)"]
        end

        subgraph Backend ["Python Application Server (:8088)"]
            SRV["REST API Handler (server.py)"]
            MIIO_CLIENT["Encrypted MIIO Client"]
            DVR["DVR Recording Engine (recorder.py)"]
        end

        STORAGE[("Local Storage / Disk<br/>(MP4 Segments)")]
    end

    subgraph Clients ["Client Layer"]
        BROWSER["Web Dashboard (video-rtc Web Component)"]
        NVR["Third-Party NVR (Frigate / Home Assistant / Scrypted)"]
    end

    CAM_L1 -->|MISS P2P Video| P2P
    CAM_L2 -->|MISS P2P Video| P2P
    MIIO_CLIENT <-->|UDP 54321 RPC| CAM_MIIO

    P2P --> WRTC_SRV
    P2P --> RTSP_SRV

    WRTC_SRV <-->|WebRTC (H.265 / Opus)| BROWSER
    BROWSER -->|Two-Way Audio Backchannel| WRTC_SRV
    WRTC_SRV -->|Audio Uplink| CAM_SPK

    RTSP_SRV -->|RTSP Stream| NVR
    RTSP_SRV -->|RTSP Stream Copy (-c copy)| DVR

    DVR -->|MP4 Segment Chunks| STORAGE
    STORAGE -->|HTTP 206 Partial Content| SRV
    SRV <-->|REST API / Controls| BROWSER
```

---

## Core Components

### 1. Media Streaming Gateway (`go2rtc`)
- **Role:** Handles direct peer-to-peer connection with the camera firmware over the local network using Xiaomi cloud credentials (PassToken).
- **Inbound Protocol:** Xiaomi MISS / TUTK CS2 P2P tunnel directly to camera IP on port 54321/UDP.
- **Outbound Streams:**
  - **WebRTC (`/api/ws` on port 1984):** Ultra low-latency (~200ms) video delivery to browsers without re-encoding.
  - **RTSP (`rtsp://host:8554/<stream_name>`):** Standard RTSP stream for local DVR recorder, Frigate, and Home Assistant.
  - **Two-Way Audio (Intercom):** Captures browser microphone input and routes Opus/G.711 stream back into the camera speaker via WebRTC backchannel.

### 2. Backend Server (`server.py`)
- **Role:** Central REST API server and static web host running on port 8088. Built entirely with Python's standard library (`http.server`, `socket`, `hashlib`, `urllib`) plus `pycryptodome` for MIIO encryption.
- **Key Responsibilities:**
  - Manages hardware properties (LED spotlights, night vision modes, siren, motion/human/car AI toggles).
  - Encrypts and decrypts Xiaomi MIIO packets using AES-128-CBC with device tokens.
  - Serves recorded MP4 videos with HTTP 206 Partial Content support for fast browser seeking.
  - Manages DVR manual recording, status inspection, and background tasks.

### 3. DVR & Storage Engine (`recorder.py`)
- **Role:** Continuous and manual 24/7 video recorder.
- **Architecture:**
  - Spawns persistent background worker threads that monitor `ffmpeg` recording jobs.
  - Uses `-c copy` (stream copy) directly from the local RTSP endpoint. No transcoding or GPU acceleration required; CPU utilization remains negligible (~0-1%).
  - Automatically splits recording files into configurable time chunks (default 15 minutes).
  - Enforces automatic retention policy based on retention days and disk safety thresholds (stops or purges oldest files when available disk space is under 5 GB).

### 4. Frontend Web Dashboard (`public/index.html`)
- **Role:** Single-page dashboard designed with an OLED Pure Black interface (`#000000`).
- **Features:**
  - Dual simultaneous WebRTC monitors powered by `video-rtc.js`.
  - Independent digital zoom & pan controls per lens (0–100%).
  - Exclusive audio focus with anti-echo protection (listening to one lens automatically mutes the other).
  - 24-hour visual timeline scrubber with fast seeking.
  - Responsive mobile layout with touch targets conforming to accessibility guidelines (>=44px).
  - Local idle preview standby (`isLocalIdleStandby`) isolates browser inactivity pauses from server-side YouTube Live and DVR broadcasts.

### 5. YouTube Live Relay Engine (`youtube_streamer.py`)
- **Role:** Persistent 24/7 server-side live broadcast worker independent of connected browser tabs.
- **Architecture:**
  - Pulls live streams over local RTSP (`127.0.0.1:8554`), sharing `go2rtc`'s multiplexed camera session with zero extra hardware P2P slots.
  - Uses real-time low-delay RTSP ingest flags (`-fflags +nobuffer+discardcorrupt+genpts`, `-flags low_delay`, `-timeout 10000000`), paced `anullsrc` silent audio (`-re`), dual-lens compositing capped at `FPS_BOTH = 20` and `-threads 2`, `-force_key_frames`, `-rw_timeout`, and `-tcp_nodelay 1`.
  - Generation-guarded single supervisor thread with endless exponential backoff (`5s–60s`), bounded stderr tail (`deque(maxlen=40)`), and atomic `0600` config persistence (`youtube_config.json`).

---

## Network Ports & Protocols

| Port | Protocol | Service | Description |
| :--- | :--- | :--- | :--- |
| **8088** | TCP (HTTP) | `server.py` | Dashboard UI, REST API, DVR HTTP 206 video playback |
| **1984** | TCP (HTTP/WS) | `go2rtc` | WebRTC signaling, MSE stream, HTTP snapshot API (hardened `allow_paths`) |
| **1985** | TCP (HTTPS/WSS) | Nginx -> `go2rtc` | TLS reverse proxy restricted to `= /api/ws` and `= /api/webrtc` (`403` elsewhere) |
| **8554** | TCP (RTSP) | `go2rtc` | Loopback RTSP server for DVR engine and YouTube relay |
| **8555** | TCP/UDP | `go2rtc` | WebRTC ICE candidate gathering and peer exchange |
| **54321** | UDP | Camera MIIO | Xiaomi encrypted local control RPC & P2P handshake |

---

## Security Architecture & Hardening

1. **`go2rtc` Module Loader, Origin Check & Proxy Bypass Defense:**
   - `ensure_hardened_go2rtc_yaml()` runs automatically in `start.sh` and `server.py` before `go2rtc` starts, ensuring first-run and upgraded installations always have a hardened `go2rtc.yaml` without wildcard `origin: "*"` and stripped of injected `exec:`, `echo:`, or `expr:` lines.
   - `go2rtc.yaml` restricts active modules via `app.modules` (`api`, `ws`, `rtsp`, `webrtc`, `mp4`, `mjpeg`, `xiaomi`) so `exec`, `echo`, `expr`, `ffmpeg` stream redirector, `http`, `ngrok`, `pinggy`, and `debug` are never initialized.
   - `api.allow_paths` restricts HTTP routes strictly to `/api/ws`, `/api/webrtc`, `/api/frame.jpeg`, and `/api/restart`; `exec.allow_paths` and `echo.allow_paths` remain locked to `["/nonexistent/disabled"]`.
   - In the patched `go2rtc` binary (`patches/go2rtc-v1.9.15-shared-session.patch`), `GetOrPatch()` is read-only (`Get(source)`), `/api/streams` rejects mutations (`403`), RTSP `ANNOUNCE` push is blocked, WebSocket `CheckOrigin` compares hostnames across ports and rejects foreign origins (`403`), and `/api/restart`, `/api/exit`, `/api/config`, `/api/log`, and `/api/xiaomi` enforce `IsDirectLoopback` (blocking proxy-forwarded `X-Forwarded-For`/`X-Real-IP`/`Forwarded` headers).
2. **Backend Input Sanitization, Concurrency Caps & Opt-In `CCTV_PIN` (`server.py`, `xiaomi_wizard.py`):**
   - `sanitize_camera_data()` validates camera IPs (`ipaddress.ip_address`) and strict regexes on `did`, `model`, `region`, `token`, `user_id`, and `pass_token`; MIIO hardware tokens are redacted from all HTTP responses; secret files enforce `0600` permissions.
   - Mutating `POST` and `DELETE` requests enforce same-origin `Origin`/`Host` CSRF validation, integer/bounded `Content-Length`, strict `_RE_MP4_FILENAME` + `realpath` recording checks, and optional HMAC-SHA256 cookie auth (`CCTV_PIN`, 5-fail/60s rate limit). Legacy `/api/auth/login` and `/api/auth/verify_otp` return `410 Gone`.
   - `ThreadedTCPServer` caps concurrent workers via `BoundedSemaphore(64)` with socket timeouts and clean `SIGTERM`/`SIGINT`/`atexit` shutdown.
3. **Network Exposure Best Practices:**
   - Do not expose ports `8088`, `1984`, or `8554` directly to the public internet via router port-forwarding or unprotected public VPS interfaces. For remote access outside the home LAN, use an encrypted mesh VPN such as **Tailscale** (`tailnet only`) and keep HTTPS `:1985` restricted strictly to WebSocket/WebRTC paths.
