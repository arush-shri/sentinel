#!/usr/bin/env python3
"""
Offline tests for Sentinel's token refresh (cam5 / qubopy). No camera, network or rclone needed.

    python3 -m unittest tests.test_token_refresh -v      # from the repo root

Flow being tested:
  config says cam5 uses {token}  ->  command runs at startup + every interval  ->  rtsps URL is
  parsed from its output and kept IN MEMORY  ->  the capture loop uses the newest URL on every
  ffmpeg start (and never starts ffmpeg on the "{token}" placeholder).
"""
import asyncio
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import sentinel as S  # noqa: E402

# Fake values, same SHAPE as real `qubopy stream --quality high` output
URL1 = ("rtsps://wowza.platform.quboworld.com:443/hero-iot-live/abc123?wowzatoken=TOKEN_ONE%3D%3D"
        "&sourceDevice=dev-1&sessionId=SESSION_ONE&userUUID=USER_ONE&unitUUID=UNIT_ONE&camSessionId=CAMSESS_ONE")
URL2 = URL1.replace("_ONE", "_TWO")
SECRETS = ["TOKEN_ONE", "SESSION_ONE", "USER_ONE", "UNIT_ONE", "CAMSESS_ONE",
           "TOKEN_TWO", "SESSION_TWO", "USER_TWO", "UNIT_TWO", "CAMSESS_TWO"]


def qubopy_output(url):
    return textwrap.dedent(f"""\
        Requesting live stream for Cam 360 3MP (dev-1) ...

        Live RTSPS Stream URL:
        {url}

        Playback Instructions:
          - VLC / ffplay: Must use TCP interleaved transport:
              vlc --rtsp-tcp "{url}"
              ffplay -rtsp_transport tcp "{url}"
          - Web Browsers: Browsers do not support RTSP/RTSPS directly.
              Use go2rtc, WebRTC proxy, or Home Assistant Generic Camera / WebRTC card.
          - Note: Video Doorbells (HCD) also support local P2P UDP streaming (see README).
    """)


CONFIG = textwrap.dedent("""\
    global: {segment_duration: 30, buffer_dir: "./data/buffer", max_buffer_mb: 500, log_level: "info"}
    accounts:
      cam1_gdrive: {type: gdrive, remote_name: gdrive_cam1, path: cctv/cam1}
      cam5_gdrive: {type: gdrive, remote_name: gdrive_cam5, path: cctv/cam5}
    cameras:
      - id: "cam1"
        name: "Car Main Gate"
        rtsp_url: "rtsp://admin:pw@192.168.1.2:554/cam/realmonitor?channel=1&subtype=0"
        account: "cam1_gdrive"
        ffmpeg_input_opts: "-rtsp_transport tcp -timeout 10000000"
        ffmpeg_output_opts: "-c copy -f segment -reset_timestamps 1 -strftime 1"
        segment_pattern: "cam1_%Y%m%d_%H%M%S.mp4"
      - id: "cam5"
        name: "WiFi Hall"
        rtsp_url: "{token}"
        account: "cam5_gdrive"
        ffmpeg_input_opts: "-rtsp_transport tcp -timeout 10000000"
        ffmpeg_output_opts: "-c copy -f segment -reset_timestamps 1 -strftime 1"
        segment_pattern: "cam5_%Y%m%d_%H%M%S.mp4"
    health: {port: 0}
    token_refresh:
      enabled: true
      interval_minutes: 30
      camera_ids: ["cam5"]
      command: "echo unused"
""")


class Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.cfg = self.write_cfg(CONFIG)
        self.apps = []

    def tearDown(self):
        for a in self.apps:
            a.db.close()
        self._td.cleanup()

    def write_cfg(self, text):
        (self.tmp / "config").mkdir(exist_ok=True)
        p = self.tmp / "config" / "config.yaml"
        p.write_text(text)
        return p

    def app(self, command=None):
        a = S.Sentinel(str(self.cfg))
        if command is not None:
            a.config.token_refresh.command = command
        a.running = True
        self.apps.append(a)
        return a

    @staticmethod
    def cam(app, cid):
        return next(c for c in app.config.cameras if c.id == cid)

    @staticmethod
    def printf_cmd(text):  # shell command that prints `text` exactly
        return "printf '%s' " + shell_quote(text)


def shell_quote(s):
    return "'" + s.replace("'", "'\\''") + "'"


# ------------------------------------------------------------------ config
class TestConfig(Base):
    def test_cam5_uses_token_and_refresh_is_configured(self):
        a = self.app()
        self.assertEqual(a.url_templates["cam5"], "{token}")
        self.assertEqual(a.config.token_refresh.camera_ids, ["cam5"])
        self.assertEqual(a.config.token_refresh.interval_minutes, 30)

    def test_bad_refresh_config_fails_startup(self):
        for block, msg in [
            ('enabled: true\n  camera_ids: ["cam5"]', "requires token_refresh.command"),
            ('enabled: true\n  command: "x"\n  camera_ids: []', "requires token_refresh.camera_ids"),
            ('enabled: true\n  command: "x"\n  camera_ids: ["cam5"]\n  interval_minutes: 0', "interval_minutes"),
            ('enabled: true\n  command: "x"\n  camera_ids: ["nope"]', "unknown camera id"),
        ]:
            p = self.write_cfg(CONFIG[:CONFIG.index("token_refresh:")] + "token_refresh:\n  " + block + "\n")
            with self.assertRaisesRegex(ValueError, msg):
                S.Sentinel(str(p))


# ------------------------------------------------------------------ parsing
class TestParse(Base):
    def setUp(self):
        super().setUp()
        self.a = self.app()

    def test_real_qubopy_output_gives_the_bare_url(self):
        self.assertEqual(self.a.parse_refresh_output(qubopy_output(URL1), "{token}"), URL1)

    def test_bare_token_with_template(self):
        out = self.a.parse_refresh_output("newtok\n", "rtsps://h/live/x?token={token}")
        self.assertEqual(out, "rtsps://h/live/x?token=newtok")

    def test_rejects_garbage_and_empty(self):
        for text in ("", "\n \n", "Error: session expired, run qubopy login\n", "Traceback (most recent call last):\n"):
            with self.assertRaises(RuntimeError, msg=repr(text)):
                self.a.parse_refresh_output(text, "{token}")

    def test_no_placeholder_needs_a_url(self):
        with self.assertRaises(RuntimeError):
            self.a.parse_refresh_output("justatoken", "rtsps://old")


# ------------------------------------------------------------------ log masking
class TestRedact(unittest.TestCase):
    def test_wowza_url_secrets_are_masked(self):
        r = S.redact_url(URL1)
        for s in SECRETS:
            self.assertNotIn(s, r)
        self.assertIn("wowza.platform.quboworld.com:443/hero-iot-live/abc123", r)

    def test_plain_token_param_and_camera_credentials_still_masked(self):
        self.assertNotIn("SECRET", S.redact_url("rtsps://h/x?token=SECRET&a=1"))
        self.assertNotIn("hunter2", S.redact_url("rtsp://admin:hunter2@192.168.1.2/s"))

    def test_normal_camera_url_params_kept(self):
        r = S.redact_url("rtsp://192.168.1.2:554/cam/realmonitor?channel=1&subtype=0")
        self.assertIn("channel=1&subtype=0", r)


# ------------------------------------------------------------------ refresh -> memory
class TestRefresh(Base):
    def test_success_updates_memory_only(self):
        a = self.app(self.printf_cmd(qubopy_output(URL1)))
        c = self.cam(a, "cam5")
        self.assertEqual(c.rtsp_url, "{token}")
        asyncio.run(a.refresh_camera_url(c))
        self.assertEqual(c.rtsp_url, URL1)
        # config untouched, template untouched, nothing written to disk
        self.assertEqual(a.url_templates["cam5"], "{token}")
        self.assertNotIn("TOKEN_ONE", self.cfg.read_text())
        written = [p.name for p in (self.tmp / "data").rglob("*") if p.is_file()]
        self.assertEqual([n for n in written if "refreshed" in n or n.endswith(".json")], [])

    def test_second_refresh_replaces_first(self):
        a = self.app(self.printf_cmd(qubopy_output(URL1)))
        c = self.cam(a, "cam5")
        asyncio.run(a.refresh_camera_url(c))
        a.config.token_refresh.command = self.printf_cmd(qubopy_output(URL2))
        asyncio.run(a.refresh_camera_url(c))
        self.assertEqual(c.rtsp_url, URL2)

    def test_failures_keep_previous_url(self):
        a = self.app(self.printf_cmd(qubopy_output(URL1)))
        c = self.cam(a, "cam5")
        asyncio.run(a.refresh_camera_url(c))
        for cmd in ("exit 3", "true", "echo 'Error: login expired'",
                    f"printf %s {shell_quote(qubopy_output(URL2))}; exit 1", "/nonexistent/qubopy"):
            a.config.token_refresh.command = cmd
            with self.assertLogs("sentinel", "WARNING"):
                asyncio.run(a.refresh_camera_url(c))
            self.assertEqual(c.rtsp_url, URL1, cmd)

    def test_timeout_keeps_previous_url(self):
        a = self.app("exec sleep 30")
        c = self.cam(a, "cam5")
        real = asyncio.wait_for

        async def quick(aw, timeout):
            return await real(aw, timeout=0.5)

        with mock.patch.object(S.asyncio, "wait_for", quick), self.assertLogs("sentinel", "WARNING") as cm:
            asyncio.run(a.refresh_camera_url(c))
        self.assertEqual(c.rtsp_url, "{token}")
        self.assertTrue(any("timed out" in m for m in cm.output))

    def test_logs_never_contain_secrets(self):
        a = self.app(self.printf_cmd(qubopy_output(URL1)))
        with self.assertLogs("sentinel", "INFO") as cm:
            asyncio.run(a.refresh_camera_url(self.cam(a, "cam5")))
        self.assertTrue(any("Token refreshed" in m for m in cm.output))
        for m in cm.output:
            for s in SECRETS:
                self.assertNotIn(s, m)


# ------------------------------------------------------------------ worker (interval)
class TestWorker(Base):
    def test_runs_at_startup_for_listed_cameras_then_sleeps_interval(self):
        a = self.app(self.printf_cmd(qubopy_output(URL1)))
        cam1_before = self.cam(a, "cam1").rtsp_url
        slept = []

        async def fake_sleep(sec):
            slept.append(sec)
            a.running = False

        async def go():
            with mock.patch.object(S.asyncio, "sleep", fake_sleep):
                await a.token_refresh_worker()
        asyncio.run(go())
        self.assertEqual(self.cam(a, "cam5").rtsp_url, URL1)
        self.assertEqual(self.cam(a, "cam1").rtsp_url, cam1_before)  # not in camera_ids
        self.assertEqual(slept, [30 * 60])

    def test_repeats_every_interval_with_new_url(self):
        a = self.app()
        outputs = iter([URL1, URL2])
        calls = {"n": 0}

        async def fake_refresh(cam):
            cam.rtsp_url = next(outputs)

        async def fake_sleep(sec):
            calls["n"] += 1
            if calls["n"] == 2:
                a.running = False

        async def go():
            with mock.patch.object(S.asyncio, "sleep", fake_sleep), \
                 mock.patch.object(a, "refresh_camera_url", fake_refresh):
                await a.token_refresh_worker()
        asyncio.run(go())
        self.assertEqual(self.cam(a, "cam5").rtsp_url, URL2)


# ------------------------------------------------------------------ capture uses newest URL
class TestCapture(Base):
    """Fake `ffmpeg` on PATH records the URL of every start and exits immediately."""

    def setUp(self):
        super().setUp()
        bindir = self.tmp / "bin"
        bindir.mkdir()
        self.calls = self.tmp / "ffmpeg_calls.txt"
        fake = bindir / "ffmpeg"
        fake.write_text(f'#!/bin/sh\necho "$@" >> "{self.calls}"\nexit 1\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        p = mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"})
        p.start()
        self.addCleanup(p.stop)

    def ffmpeg_runs(self):
        return self.calls.read_text().strip().splitlines() if self.calls.exists() else []

    def test_waits_for_first_refresh_then_always_uses_latest_url(self):
        a = self.app()
        c = self.cam(a, "cam5")
        a.camera_states["cam5"] = S.CameraState(config=c)
        real_sleep = asyncio.sleep
        events = []

        async def fake_sleep(sec):
            events.append((sec, len(self.ffmpeg_runs())))
            n = len(events)
            if n == 1:      # still waiting for the first token: ffmpeg must NOT have started
                c.rtsp_url = URL1           # ...refresh worker delivers link #1
            elif n == 2:    # ffmpeg run #1 died (5s restart delay): link #2 arrives meanwhile
                c.rtsp_url = URL2
            elif n == 3:    # ffmpeg run #2 died: stop the test
                a.running = False
            await real_sleep(0)

        async def go():
            with mock.patch.object(S.asyncio, "sleep", fake_sleep):
                with self.assertLogs("sentinel", "INFO") as cm:
                    await a.capture_camera("cam5")
            return cm.output

        logs = asyncio.run(go())
        runs = self.ffmpeg_runs()
        self.assertEqual(events[0], (2, 0), "ffmpeg must not start on the {token} placeholder")
        self.assertIn(URL1, runs[0])
        self.assertIn(URL2, runs[1])
        self.assertTrue(all("{token}" not in r for r in runs))
        self.assertIn("-rtsp_transport tcp", runs[0])
        for m in logs:
            for s in SECRETS:
                self.assertNotIn(s, m)

    def test_normal_camera_unaffected(self):
        a = self.app()
        c = self.cam(a, "cam1")
        a.camera_states["cam1"] = S.CameraState(config=c)
        real_sleep = asyncio.sleep

        async def fake_sleep(sec):
            a.running = False
            await real_sleep(0)

        async def go():
            with mock.patch.object(S.asyncio, "sleep", fake_sleep):
                await a.capture_camera("cam1")
        asyncio.run(go())
        self.assertIn("rtsp://admin:pw@192.168.1.2:554/cam/realmonitor?channel=1&subtype=0", self.ffmpeg_runs()[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)