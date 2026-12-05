from collections import deque
from datetime import datetime
import json
import os
import re
import signal
import subprocess
import threading
import time

_RE_STREAM_KEY = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
_PERMANENT_RTMP_ERRORS = (
    "netstream.publish.rejected",
    "netstream.publish.badname",
    "netstream.publish.denied",
    "publish rejected",
    "stream already ended",
    "stream has ended",
    "stream is finished",
    "broadcast ended",
    "invalid stream name",
    "401 unauthorized",
    "403 forbidden",
)


def is_permanent_rtmp_error(err_msg: str) -> bool:
    """Return True when RTMP ingest rejects or permanently ends the broadcast."""
    if not err_msg:
        return False
    lower = err_msg.lower()
    return any(marker in lower for marker in _PERMANENT_RTMP_ERRORS)


def validate_stream_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    return bool(_RE_STREAM_KEY.match(key.strip()))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "youtube_config.json")
RTSP_HOST = os.environ.get("RTSP_HOST", "127.0.0.1:8554")
STREAM_LEFT = os.environ.get("CCTV_STREAM_LEFT", "cctv_lensa_kiri")
STREAM_RIGHT = os.environ.get("CCTV_STREAM_RIGHT", "cctv_lensa_kanan")

DEFAULT_CONFIG = {
    "stream_key": "",
    "lens": "left",
    "quality": "native",
    "silent_audio": True,
    "auto_start": False,
    "layout": "side",
    "swap": False,
    "fit": "contain",
    "pip_corner": "br",
    "pip_size": 30,
}

LENS_CHOICES = ("left", "right", "both")
QUALITY_CHOICES = ("native", "1080p", "720p", "720p_eco")
LAYOUT_CHOICES = ("side", "stack", "pip")
FIT_CHOICES = ("contain", "cover")
PIP_CORNERS = ("tl", "tr", "bl", "br")
PIP_MARGIN = 16
FPS_BOTH = 20

# Canvas used when both lenses share one frame. Native is capped at 1080p
# because two 2.5K H.265 decodes plus a larger encode overload a small host.
CANVAS = {
    "720p_eco": (1280, 720, "1100k", "1300k"),
    "720p": (1280, 720, "2500k", "3000k"),
    "1080p": (1920, 1080, "4500k", "5500k"),
    "native": (1920, 1080, "4500k", "5500k"),
}


def normalize_layout_options(cfg):
    out = {}
    out["layout"] = cfg.get("layout") if cfg.get("layout") in LAYOUT_CHOICES else "side"
    out["swap"] = bool(cfg.get("swap", False))
    out["fit"] = cfg.get("fit") if cfg.get("fit") in FIT_CHOICES else "contain"
    out["pip_corner"] = cfg.get("pip_corner") if cfg.get("pip_corner") in PIP_CORNERS else "br"
    try:
        size = int(cfg.get("pip_size", 30))
    except (TypeError, ValueError):
        size = 30
    out["pip_size"] = max(15, min(50, size))
    return out


def _fit_chain(w, h, fit):
    if fit == "cover":
        return f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},setsar=1"
    return (
        f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
    )


def build_both_filter(quality, layout, swap, fit, pip_corner, pip_size):
    """Return (filter_complex, bitrate, maxrate) for two lenses in one frame."""
    cw, ch, bitrate, maxrate = CANVAS.get(quality, CANVAS["native"])
    first, second = ("1:v", "0:v") if swap else ("0:v", "1:v")
    fps_val = 15 if quality == "720p_eco" else FPS_BOTH
    fps = f"setpts=PTS-STARTPTS,fps={fps_val}"

    if layout == "pip":
        sw = int(cw * pip_size / 100) // 2 * 2
        sh = int(sw * 9 / 16) // 2 * 2
        x = f"{PIP_MARGIN}" if pip_corner in ("tl", "bl") else f"W-w-{PIP_MARGIN}"
        y = f"{PIP_MARGIN}" if pip_corner in ("tl", "tr") else f"H-h-{PIP_MARGIN}"
        graph = (
            f"[{first}]{fps},{_fit_chain(cw, ch, fit)}[main];"
            f"[{second}]{fps},{_fit_chain(sw, sh, 'cover')}[small];"
            f"[main][small]overlay={x}:{y}:shortest=0:eof_action=repeat[v]"
        )
    elif layout == "stack":
        cell_h = ch // 2 // 2 * 2
        graph = (
            f"[{first}]{fps},{_fit_chain(cw, cell_h, fit)}[a];"
            f"[{second}]{fps},{_fit_chain(cw, cell_h, fit)}[b];"
            f"[a][b]vstack=inputs=2[v]"
        )
    else:
        cell_w = cw // 2 // 2 * 2
        graph = (
            f"[{first}]{fps},{_fit_chain(cell_w, ch, fit)}[a];"
            f"[{second}]{fps},{_fit_chain(cell_w, ch, fit)}[b];"
            f"[a][b]hstack=inputs=2[v]"
        )
    return graph, bitrate, maxrate


def mask_stream_key(key):
    if not key:
        return ""
    clean = key.strip()
    if len(clean) <= 8:
        return "••••••••"
    return f"{clean[:4]}••••{clean[-4:]}"


class YouTubeStreamer:
    def __init__(self):
        self.lock = threading.Lock()
        self.config = dict(DEFAULT_CONFIG)
        self.process = None
        self.supervisor_thread = None
        self.running = False
        self.started_at = None
        self.last_error = None
        self.paused_by_standby = False
        self.fail_count = 0
        self._stop_event = threading.Event()
        self._generation = 0
        self.load_config()

    def maybe_auto_start(self, initial_delay=3.0):
        with self.lock:
            if (
                self.config.get("auto_start")
                and validate_stream_key(self.config.get("stream_key", ""))
                and not (self.running and self.supervisor_thread and self.supervisor_thread.is_alive())
            ):
                self._launch_supervisor_locked(initial_delay=initial_delay)

    def load_config(self):
        try:
            if os.path.exists(CONFIG_FILE):
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                    if isinstance(saved, dict):
                        self.config.update(saved)
        except Exception as e:
            self.last_error = f"Error loading config: {e}"

    def save_config(self):
        try:
            tmp_path = CONFIG_FILE + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self.config, f, indent=2)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, CONFIG_FILE)
        except Exception as e:
            self.last_error = f"Error saving config: {e}"

    def _get_stream_rtsp(self, lens):
        stream_name = STREAM_RIGHT if lens == "right" else STREAM_LEFT
        return f"rtsp://{RTSP_HOST}/{stream_name}"

    def _rtsp_input_args(self, rtsp_url, queue_size):
        return [
            "-fflags", "+nobuffer+discardcorrupt+genpts",
            "-flags", "low_delay",
            "-analyzeduration", "1000000",
            "-probesize", "1000000",
            "-timeout", "10000000",
            "-thread_queue_size", str(queue_size),
            "-rtsp_transport", "tcp",
            "-i", rtsp_url,
        ]

    def _build_ffmpeg_cmd(self, stream_key, lens, quality, silent_audio):
        clean_key = stream_key.strip()
        if clean_key.startswith("rtmp://") or clean_key.startswith("rtmps://"):
            rtmp_url = clean_key
        else:
            # Modern standard: RTMPS (Secure RTMP over TLS port 443)
            rtmp_url = f"rtmps://a.rtmps.youtube.com/live2/{clean_key}"

        both = lens == "both"
        cmd = ["ffmpeg", "-hide_banner", "-v", "warning"]

        if both:
            for name in (STREAM_LEFT, STREAM_RIGHT):
                cmd.extend(self._rtsp_input_args(f"rtsp://{RTSP_HOST}/{name}", 512))
        else:
            cmd.extend(self._rtsp_input_args(self._get_stream_rtsp(lens), 256))

        audio_index = 2 if both else 1
        if silent_audio:
            cmd.extend(["-re", "-thread_queue_size", "128", "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])

        is_eco = quality == "720p_eco"
        target_fps = 15 if is_eco else FPS_BOTH
        gop = str(target_fps * 2)
        preset = "superfast" if is_eco else "ultrafast"
        audio_bitrate = "64k" if (is_eco and silent_audio) else "128k"

        if both:
            opts = normalize_layout_options(self.config)
            graph, bitrate, maxrate = build_both_filter(
                quality, opts["layout"], opts["swap"], opts["fit"], opts["pip_corner"], opts["pip_size"]
            )
            if is_eco:
                buf_k = f"{int(maxrate[:-1]) * 2}k"
                cmd.extend(["-filter_complex", graph, "-crf", "29", "-maxrate", maxrate, "-bufsize", buf_k])
            else:
                cmd.extend(["-filter_complex", graph, "-b:v", bitrate, "-maxrate", maxrate, "-bufsize", maxrate])
            video_map = "[v]"
        else:
            if is_eco:
                cmd.extend(["-vf", "fps=15,scale=1280:-2", "-crf", "29", "-maxrate", "750k", "-bufsize", "1500k"])
            elif quality == "720p":
                cmd.extend(["-vf", "scale=1280:-2", "-b:v", "1200k", "-maxrate", "1500k", "-bufsize", "1500k"])
            elif quality == "1080p":
                cmd.extend(["-vf", "scale=1920:-2", "-b:v", "2000k", "-maxrate", "2500k", "-bufsize", "2500k"])
            else:
                # Native 2.5K (2304x1296)
                cmd.extend(["-b:v", "2500k", "-maxrate", "3000k", "-bufsize", "3000k"])
            video_map = "0:v:0"

        cmd.extend(
            [
                "-c:v", "libx264",
                "-preset", preset,
                "-tune", "zerolatency",
                "-threads", "2",
                "-g", gop,
                "-keyint_min", gop,
                "-sc_threshold", "0",
                "-force_key_frames", "expr:gte(t,n_forced*2)",
                "-pix_fmt", "yuv420p",
            ]
        )

        if silent_audio:
            cmd.extend(["-map", video_map, "-map", f"{audio_index}:a:0", "-c:a", "aac", "-b:a", audio_bitrate, "-ar", "44100"])
        else:
            cmd.extend(["-map", video_map, "-map", "0:a:0?", "-c:a", "aac", "-b:a", "128k", "-ar", "44100"])

        cmd.extend([
            "-max_muxing_queue_size", "1024",
            "-rw_timeout", "15000000",
            "-tcp_nodelay", "1",
            "-f", "flv",
            "-flvflags", "no_duration_filesize",
            rtmp_url,
        ])
        return cmd

    def _launch_supervisor_locked(self, initial_delay=0.0):
        self._generation += 1
        gen = self._generation
        self._stop_event.clear()
        self.running = True
        self.started_at = datetime.now()
        self.last_error = None
        self.fail_count = 0
        self.supervisor_thread = threading.Thread(
            target=self._supervisor_loop,
            args=(gen, initial_delay),
            daemon=True,
        )
        self.supervisor_thread.start()

    @staticmethod
    def _terminate_proc(proc):
        if not proc or proc.poll() is not None:
            return
        try:
            # SIGINT triggers FFmpeg FLV/RTMP graceful close (FCUnpublish/deleteStream)
            if hasattr(proc, "send_signal"):
                proc.send_signal(signal.SIGINT)
            else:
                proc.terminate()
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass
            except Exception:
                pass
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass

    def start(self, stream_key=None, lens=None, quality=None, silent_audio=None, auto_start=None, layout_options=None):
        with self.lock:
            if stream_key is not None:
                clean_key = str(stream_key).strip()
                if clean_key and not validate_stream_key(clean_key):
                    return False, "Format Stream Key YouTube tidak valid."
                self.config["stream_key"] = clean_key
            if lens is not None and lens in LENS_CHOICES:
                self.config["lens"] = lens
            if layout_options:
                self.config.update(normalize_layout_options({**self.config, **layout_options}))
            if quality is not None and quality in QUALITY_CHOICES:
                self.config["quality"] = quality
            if silent_audio is not None:
                self.config["silent_audio"] = bool(silent_audio)
            if auto_start is not None:
                self.config["auto_start"] = bool(auto_start)

            self.save_config()

            key = self.config.get("stream_key", "").strip()
            if not key:
                return False, "Stream Key YouTube belum diisi."
            if not validate_stream_key(key):
                return False, "Format Stream Key YouTube tidak valid."

            self.paused_by_standby = False
            if self.running and self.supervisor_thread and self.supervisor_thread.is_alive():
                return True, "Streaming YouTube sudah aktif."

            self._launch_supervisor_locked()
            return True, "Streaming YouTube berhasil dimulai."

    def _supervisor_loop(self, gen, initial_delay=0.0):
        if initial_delay > 0 and self._stop_event.wait(initial_delay):
            return

        while not self._stop_event.is_set():
            proc = None
            with self.lock:
                if not self.running or self._generation != gen:
                    break
                key = self.config.get("stream_key", "").strip()
                if not validate_stream_key(key):
                    self.running = False
                    self.last_error = "Stream Key YouTube tidak valid."
                    break
                lens = self.config.get("lens", "left")
                quality = self.config.get("quality", "native")
                silent = self.config.get("silent_audio", True)
                cmd = self._build_ffmpeg_cmd(key, lens, quality, silent)
                start_t = time.time()
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,
                    )
                    self.process = proc
                except Exception as e:
                    self.last_error = f"FFmpeg execution failed: {e}"
                    proc = None

            err_tail = deque(maxlen=40)
            exit_code = -1
            if proc is not None:
                try:
                    if proc.stderr is not None:
                        for line in proc.stderr:
                            stripped = line.rstrip()
                            if stripped:
                                err_tail.append(stripped)
                        try:
                            proc.stderr.close()
                        except Exception:
                            pass
                    exit_code = proc.wait()
                except Exception as e:
                    self.last_error = f"FFmpeg monitor failed: {e}"
                    self._terminate_proc(proc)
                    exit_code = -1

            elapsed = time.time() - start_t
            with self.lock:
                if self.process is proc:
                    self.process = None
                if not self.running or self._generation != gen:
                    break

                if elapsed > 60:
                    self.fail_count = 0
                else:
                    self.fail_count += 1

                err_msg = "\n".join(err_tail).strip()[-300:] if err_tail else ""
                if err_msg and is_permanent_rtmp_error(err_msg):
                    self.running = False
                    self.started_at = None
                    self.fail_count = 0
                    self.last_error = f"Siaran ditolak atau diakhiri di YouTube Studio: {err_msg}"
                    break
                if proc is not None and exit_code != 0:
                    self.last_error = f"FFmpeg exit ({exit_code}): {err_msg}" if err_msg else f"FFmpeg exit code {exit_code}"

                if elapsed > 60:
                    backoff = 2
                else:
                    backoff = min(60, 5 * (2 ** min(max(self.fail_count - 1, 0), 4)))

            if self._stop_event.wait(backoff):
                break

    def stop(self):
        with self.lock:
            was_active = self.running or self.process is not None or self.paused_by_standby
            self._generation += 1
            self._stop_event.set()
            self.running = False
            self.started_at = None
            self.paused_by_standby = False
            self.fail_count = 0
            proc = self.process
            self.process = None

        self._terminate_proc(proc)
        if not was_active:
            return True, "Streaming YouTube sudah tidak aktif."
        return True, "Streaming YouTube berhasil dihentikan."

    def pause_for_standby(self):
        with self.lock:
            if self.running or (self.process and self.process.poll() is None):
                self.paused_by_standby = True
                self._generation += 1
                self._stop_event.set()
                self.running = False
                self.fail_count = 0
                proc = self.process
                self.process = None
            else:
                proc = None

        self._terminate_proc(proc)

    def resume_from_standby(self):
        with self.lock:
            if self.paused_by_standby:
                self.paused_by_standby = False
                key = self.config.get("stream_key", "").strip()
                if validate_stream_key(key):
                    if not (self.running and self.supervisor_thread and self.supervisor_thread.is_alive()):
                        self._launch_supervisor_locked()

    def get_status(self):
        with self.lock:
            is_alive = bool(self.running and self.process and self.process.poll() is None)
            reconnecting = bool(self.running and not is_alive)
            uptime_sec = 0
            if (is_alive or self.running) and self.started_at:
                uptime_sec = int((datetime.now() - self.started_at).total_seconds())

            return {
                "active": is_alive,
                "reconnecting": reconnecting,
                "paused_by_standby": self.paused_by_standby,
                "fail_count": self.fail_count,
                "stream_key_set": bool(self.config.get("stream_key")),
                "masked_key": mask_stream_key(self.config.get("stream_key", "")),
                "lens": self.config.get("lens", "left"),
                "quality": self.config.get("quality", "native"),
                "silent_audio": self.config.get("silent_audio", True),
                "auto_start": self.config.get("auto_start", False),
                **normalize_layout_options(self.config),
                "started_at": self.started_at.strftime("%Y-%m-%d %H:%M:%S") if self.started_at else None,
                "uptime_sec": uptime_sec,
                "last_error": self.last_error,
            }


youtube_streamer = YouTubeStreamer()
