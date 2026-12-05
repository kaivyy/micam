import io
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import pytest
from playwright.sync_api import sync_playwright

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import youtube_streamer as ys_mod
from youtube_streamer import (
    DEFAULT_CONFIG,
    FPS_BOTH,
    QUALITY_CHOICES,
    YouTubeStreamer,
    build_both_filter,
    is_permanent_rtmp_error,
)


class _FastBackoffEvent:
    """Test double for threading.Event that captures backoff waits without sleeping."""

    def __init__(self, max_waits):
        self._max_waits = max_waits
        self._flag = False
        self.waits = []

    def clear(self):
        self._flag = False

    def set(self):
        self._flag = True

    def is_set(self):
        return self._flag

    def wait(self, timeout=None):
        if self._flag:
            return True
        self.waits.append(timeout)
        if len(self.waits) >= self._max_waits:
            self._flag = True
            return True
        return False


def _make_isolated_streamer():
    inst = YouTubeStreamer.__new__(YouTubeStreamer)
    inst.lock = threading.Lock()
    inst.config = dict(DEFAULT_CONFIG)
    inst.config["stream_key"] = "live_12345678_abcdefghijk"
    inst.process = None
    inst.supervisor_thread = None
    inst.running = False
    inst.started_at = None
    inst.last_error = None
    inst.paused_by_standby = False
    inst.fail_count = 0
    inst._stop_event = threading.Event()
    inst._generation = 0
    inst.save_config = lambda: None
    return inst


def test_ffmpeg_realtime_flags_and_cpu_bounds():
    assert FPS_BOTH == 20
    inst = _make_isolated_streamer()

    cmd_single = inst._build_ffmpeg_cmd("live_12345678_abcd", "left", "native", True)
    assert "-stimeout" not in cmd_single
    assert "-threads" in cmd_single and cmd_single[cmd_single.index("-threads") + 1] == "2"
    assert "-fflags" in cmd_single and "+nobuffer+discardcorrupt+genpts" in cmd_single
    assert "-flags" in cmd_single and "low_delay" in cmd_single
    assert "-timeout" in cmd_single and cmd_single[cmd_single.index("-timeout") + 1] == "10000000"
    assert "-force_key_frames" in cmd_single
    assert "-max_muxing_queue_size" in cmd_single and cmd_single[cmd_single.index("-max_muxing_queue_size") + 1] == "1024"
    assert "-rw_timeout" in cmd_single and cmd_single[cmd_single.index("-rw_timeout") + 1] == "15000000"
    assert "-tcp_nodelay" in cmd_single and cmd_single[cmd_single.index("-tcp_nodelay") + 1] == "1"

    rtsp_arg_idx = next(i for i, tok in enumerate(cmd_single) if str(tok).startswith("rtsp://"))
    assert "-re" not in cmd_single[:rtsp_arg_idx]

    anull_idx = next(i for i, tok in enumerate(cmd_single) if "anullsrc" in str(tok))
    assert "-re" in cmd_single[rtsp_arg_idx:anull_idx]

    cmd_both = inst._build_ffmpeg_cmd("live_12345678_abcd", "both", "1080p", True)
    assert cmd_both[cmd_both.index("-threads") + 1] == "2"
    fc_idx = cmd_both.index("-filter_complex") + 1
    assert f"setpts=PTS-STARTPTS,fps={FPS_BOTH}" in cmd_both[fc_idx]

    pip_graph, _, _ = build_both_filter("1080p", "pip", False, "contain", "br", 30)
    assert "eof_action=repeat" in pip_graph


def test_supervisor_exponential_backoff_and_clean_stop(monkeypatch):
    inst = _make_isolated_streamer()
    fake_event = _FastBackoffEvent(max_waits=6)
    inst._stop_event = fake_event

    def fake_popen(*args, **kwargs):
        lines = "".join(f"ffmpeg diagnostic line {i}\n" for i in range(120))

        class _FakeProc:
            stderr = io.StringIO(lines)

            def poll(self):
                return 1

            def wait(self, timeout=None):
                return 1

            def terminate(self):
                pass

            def kill(self):
                pass

        return _FakeProc()

    monkeypatch.setattr(ys_mod.subprocess, "Popen", fake_popen)

    ok, _ = inst.start()
    assert ok is True
    assert inst.supervisor_thread is not None
    t_initial = inst.supervisor_thread

    # Calling start() while already alive must NOT launch a second thread
    ok2, msg2 = inst.start()
    assert ok2 is True
    assert "sudah aktif" in msg2
    assert inst.supervisor_thread is t_initial

    t_initial.join(timeout=3)
    assert not t_initial.is_alive()

    # Exponential backoff must continue indefinitely beyond 3 failures: 5, 10, 20, 40, 60, 60
    assert fake_event.waits == [5, 10, 20, 40, 60, 60]
    assert inst.fail_count == 6
    assert inst.running is True
    assert inst.last_error is not None
    assert "line 119" in inst.last_error
    assert "line 0\n" not in inst.last_error

    stopped, _ = inst.stop()
    assert stopped is True
    assert inst.running is False


def test_permanent_rtmp_error_stops_reconnect_loop_and_graceful_sigint(monkeypatch):
    assert is_permanent_rtmp_error("Server error: NetStream.Publish.Rejected") is True
    assert is_permanent_rtmp_error("Stream has ended") is True
    assert is_permanent_rtmp_error("Broken pipe") is False

    inst = _make_isolated_streamer()
    fake_event = _FastBackoffEvent(max_waits=5)
    inst._stop_event = fake_event

    def fake_popen(*args, **kwargs):
        class _FakeProc:
            stderr = io.StringIO("rtmps://a.rtmps.youtube.com/live2/abc: Server error: NetStream.Publish.Rejected\n")

            def poll(self):
                return 1

            def wait(self, timeout=None):
                return 1

        return _FakeProc()

    monkeypatch.setattr(ys_mod.subprocess, "Popen", fake_popen)
    ok, _ = inst.start()
    assert ok is True
    inst.supervisor_thread.join(timeout=3)
    assert not inst.supervisor_thread.is_alive()
    assert inst.running is False
    assert fake_event.waits == []
    assert inst.last_error and "YouTube Studio" in inst.last_error

    # Verify _terminate_proc prefers SIGINT before kill()
    signals_sent = []

    class _FakeRunningProc:
        def poll(self):
            return None

        def send_signal(self, sig):
            signals_sent.append(sig)

        def wait(self, timeout=None):
            return 0

    YouTubeStreamer._terminate_proc(_FakeRunningProc())
    assert signals_sent == [signal.SIGINT]


def test_live_ffmpeg_rtsp_dry_run_single_and_both():
    # Ensure go2rtc RTSP listener is active locally
    try:
        with socket.create_connection(("127.0.0.1", 8554), timeout=2):
            pass
    except OSError:
        pytest.skip("go2rtc RTSP listener 127.0.0.1:8554 not reachable")

    inst = _make_isolated_streamer()
    for lens in ("left", "both"):
        cmd = inst._build_ffmpeg_cmd("rtmp://127.0.0.1/dummy", lens, "720p", True)
        # Swap network output URL/flags to a bounded local FLV null sink for 3s
        cut = cmd.index("-rw_timeout")
        dry_cmd = cmd[:cut] + ["-t", "3", "-f", "flv", "-flvflags", "no_duration_filesize", "-y", "/dev/null"]

        t0 = time.time()
        res = subprocess.run(
            dry_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
        )
        elapsed = time.time() - t0
        assert res.returncode == 0, f"FFmpeg dry-run failed for lens={lens}: {res.stderr}"
        assert "Option" not in res.stderr
        assert 1.5 <= elapsed <= 15.0, f"Unexpected dry-run duration {elapsed:.2f}s for lens={lens}"


def test_browser_idle_timeout_keeps_server_streams_alive():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        # Compress only idle delays (>= 60s) to 400ms so watchdog triggers fast in test
        page.add_init_script("""
            const _origSetTimeout = window.setTimeout.bind(window);
            window.setTimeout = function(fn, delay, ...args) {
                const eff = (typeof delay === 'number' && delay >= 60000) ? 400 : delay;
                return _origSetTimeout(fn, eff, ...args);
            };
        """)

        standby_posts = []

        def handle_route(route):
            req = route.request
            if req.url.endswith("/api/youtube/status"):
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body='{"active": true, "reconnecting": false, "paused_by_standby": false, "uptime_sec": 42, "stream_key_set": true, "lens": "left", "quality": "native"}',
                )
            elif req.url.endswith("/api/streams/standby") and req.method == "POST":
                standby_posts.append(req.post_data)
                route.fulfill(status=200, content_type="application/json", body='{"success": true, "standby": true}')
            else:
                route.continue_()

        page.route("**/api/**", handle_route)
        page.goto("http://127.0.0.1:8088", wait_until="domcontentloaded")
        page.wait_for_timeout(800)

        # Select 5-minute idle timeout (compressed to 400ms)
        page.select_option("#selectIdleTimeout", "5")
        page.wait_for_timeout(900)

        txt = page.locator("#txtStandbyState").inner_text()
        assert "Lanjutkan Live" in txt, f"Expected local idle standby UI, got '{txt}'"
        assert standby_posts == [], f"Idle timeout must NOT call /api/streams/standby, got {standby_posts}"

        is_local_idle = page.evaluate("() => ({ standby: isStreamStandby, localIdle: isLocalIdleStandby })")
        assert is_local_idle == {"standby": True, "localIdle": True}

        # Server polling returning standby=false must NOT override local idle standby
        page.evaluate("fetchStatus()")
        page.wait_for_timeout(400)
        still_local_idle = page.evaluate("() => isStreamStandby")
        assert still_local_idle is True

        # Clicking "Lanjutkan Live" resumes locally, then dismissing confirm while YouTube active keeps live
        dialogs = []

        def on_dialog(dialog):
            dialogs.append(dialog.message)
            dialog.dismiss()

        page.on("dialog", on_dialog)
        page.locator("#btnToggleStandby").click()
        page.wait_for_timeout(300)
        assert len(standby_posts) == 1  # resuming cleared standby

        page.locator("#btnToggleStandby").click()
        page.wait_for_timeout(200)
        assert len(dialogs) == 1 and "YouTube Live" in dialogs[0]
        assert len(standby_posts) == 1  # dismissed confirm -> no global standby POST

        browser.close()


def test_720p_eco_capped_crf_and_live_dry_run():
    assert "720p_eco" in QUALITY_CHOICES
    inst = _make_isolated_streamer()

    cmd_single = inst._build_ffmpeg_cmd("live_12345678_abcd", "left", "720p_eco", True)
    assert "fps=15,scale=1280:-2" in cmd_single
    assert cmd_single[cmd_single.index("-preset") + 1] == "superfast"
    assert cmd_single[cmd_single.index("-crf") + 1] == "29"
    assert cmd_single[cmd_single.index("-maxrate") + 1] == "750k"
    assert cmd_single[cmd_single.index("-bufsize") + 1] == "1500k"
    assert cmd_single[cmd_single.index("-g") + 1] == "30"
    assert cmd_single[cmd_single.index("-b:a") + 1] == "64k"
    assert cmd_single[cmd_single.index("-threads") + 1] == "2"

    cmd_both = inst._build_ffmpeg_cmd("live_12345678_abcd", "both", "720p_eco", True)
    fc_idx = cmd_both.index("-filter_complex") + 1
    assert "setpts=PTS-STARTPTS,fps=15" in cmd_both[fc_idx]
    assert cmd_both[cmd_both.index("-crf") + 1] == "29"
    assert cmd_both[cmd_both.index("-maxrate") + 1] == "1300k"
    assert cmd_both[cmd_both.index("-b:a") + 1] == "64k"

    try:
        with socket.create_connection(("127.0.0.1", 8554), timeout=2):
            pass
    except OSError:
        pytest.skip("go2rtc RTSP listener 127.0.0.1:8554 not reachable")

    cut = cmd_single.index("-rw_timeout")
    dry_cmd = cmd_single[:cut] + ["-t", "3", "-f", "flv", "-flvflags", "no_duration_filesize", "-y", "/dev/null"]
    res = subprocess.run(
        dry_cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=20,
    )
    assert res.returncode == 0, f"720p_eco dry-run failed: {res.stderr}"


def test_import_has_no_auto_start_side_effects(monkeypatch):
    # Importing youtube_streamer / instantiating in tests must not spawn live streams even with auto_start=True
    def fake_load(self):
        self.config.update({"auto_start": True, "stream_key": "live_12345678_abcd"})

    monkeypatch.setattr(YouTubeStreamer, "load_config", fake_load)
    inst = YouTubeStreamer()
    assert inst.config["auto_start"] is True
    assert inst.running is False
    assert inst.supervisor_thread is None
