"""Offline tests: cloud-session rotation, timestamp-jump detection, graceful stop, log limiting."""
import asyncio
import os
import stat
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_token_refresh as T  # noqa: E402
from src.infrastructure.ffmpeg import build_capture_command, is_noisy_line, large_dts_jump  # noqa: E402
from src.infrastructure.process_manager import stop_process_gracefully, terminate_process  # noqa: E402

S = T.S


class TestFfmpegHelpers(unittest.TestCase):
    def test_real_world_lines_from_the_logs(self):
        # 09:44 log: timeline reset (video was at ~47,710 s, source restarted near 51 s)
        self.assertTrue(large_dts_jump(
            "Non-monotonic DTS; previous: 4293968601, current: 4637340; changing to 4293968602."))
        # a 100 s audio reset
        self.assertTrue(large_dts_jump(
            "[aost#0:1/aac] Non-monotonic DTS; previous: 2417555, current: 824896; changing to 2417556."))
        # harmless B-frame style steps seen on cams 1-4 and cam5 (a few ms)
        self.assertFalse(large_dts_jump(
            "Non-monotonic DTS; previous: 65581650, current: 65578230; changing to 65581651."))
        self.assertFalse(large_dts_jump(
            "Non-monotonic DTS; previous: 22401720, current: 22401540; changing to 22401721."))

    def test_noisy_lines(self):
        self.assertTrue(is_noisy_line("DTS 4226294592, next:2875000 st:0 invalid dropping"))
        self.assertTrue(is_noisy_line("Non-monotonic DTS; previous: 1, current: 0"))
        self.assertFalse(is_noisy_line("Stream #0:1: Video: hevc (Main), yuv420p(tv), 2304x1296"))

    def test_command_has_nostats(self):
        cam = mock.Mock(ffmpeg_input_opts="-rtsp_transport tcp", ffmpeg_output_opts="-c copy -f segment",
                        audio=True)
        self.assertIn("-nostats", build_capture_command(cam, "rtsp://example.com/x", "/tmp/a_%S.mp4", 30))


class TestStopGracefully(unittest.IsolatedAsyncioTestCase):
    async def test_sigint_is_enough_for_a_cooperative_process(self):
        p = await asyncio.create_subprocess_exec("sleep", "30")
        t = time.monotonic()
        await stop_process_gracefully(p, grace=5, term=2)
        self.assertLess(time.monotonic() - t, 2)
        self.assertIsNotNone(p.returncode)

    async def test_escalates_when_sigint_is_ignored(self):
        p = await asyncio.create_subprocess_exec(
            "sh", "-c", "trap '' INT; while true; do sleep 0.2; done")
        await asyncio.sleep(0.3)
        await stop_process_gracefully(p, grace=0.5, term=2)
        self.assertIsNotNone(p.returncode)


class TestRotation(T.Base):
    def setUp(self):
        super().setUp()
        bindir = self.tmp / "bin"
        bindir.mkdir()
        self.calls = self.tmp / "ffmpeg_calls.txt"
        fake = bindir / "ffmpeg"
        # emits progress frames forever; exits cleanly on SIGINT like the real ffmpeg
        fake.write_text(
            f'#!/bin/sh\necho "$@" >> "{self.calls}"\ntrap "exit 0" INT TERM\n'
            'n=0; while true; do n=$((n+1)); echo frame=$n; sleep 0.2; done\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        p = mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"})
        p.start()
        self.addCleanup(p.stop)

    def runs(self):
        return self.calls.read_text().strip().splitlines() if self.calls.exists() else []

    def test_rotates_before_video_stops_without_gap(self):
        a = self.app()
        c = self.cam(a, "cam5")
        c.rtsp_url = T.URL1
        c.session_max_seconds = 1
        c.start_delay = 1
        c.video_timeout = 0
        a.camera_states["cam5"] = S.CameraState(config=c)
        a.on_segment_created = mock.AsyncMock()
        refreshed = []

        async def fake_refresh(cam):
            refreshed.append(time.monotonic())
            cam.rtsp_url = T.URL2

        async def watcher():
            while len(self.runs()) < 2:
                await asyncio.sleep(0.1)
            a.running = False
            await terminate_process(a.camera_states["cam5"].process)

        async def go():
            with mock.patch.object(a, "refresh_camera_url", fake_refresh):
                w = asyncio.create_task(watcher())
                t0 = time.monotonic()
                await asyncio.wait_for(a.capture_camera("cam5"), 15)
                await w
                return time.monotonic() - t0

        elapsed = asyncio.run(go())
        runs = self.runs()
        self.assertEqual(len(refreshed), 1, "exactly one planned refresh")
        self.assertIn(T.URL1, runs[0])
        self.assertIn(T.URL2, runs[1])
        # 1 s session + 1 s start_delay + clean stop; NO extra 5 s restart sleep, NO second delay
        self.assertLess(elapsed, 4.5)

    def test_failed_refresh_does_not_switch_session(self):
        a = self.app()
        c = self.cam(a, "cam5")
        c.rtsp_url = T.URL1
        c.session_max_seconds = 1
        c.video_timeout = 0
        a.camera_states["cam5"] = S.CameraState(config=c)
        attempts = []

        async def failing_refresh(cam):
            attempts.append(1)  # URL stays the same -> must not rotate onto a dead URL

        async def go():
            a.SESSION_REFRESH_RETRY_SECONDS = 0.3
            with mock.patch.object(a, "refresh_camera_url", failing_refresh):
                task = asyncio.create_task(a.capture_camera("cam5"))
                for _ in range(100):
                    if len(attempts) >= 3:
                        break
                    await asyncio.sleep(0.1)
                a.running = False
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                await terminate_process(a.camera_states["cam5"].process)

        asyncio.run(go())
        self.assertGreaterEqual(len(attempts), 3, "keeps retrying the refresh")
        self.assertEqual(len(self.runs()), 1, "ffmpeg must keep running on the old URL")


class TestConfigValidation(unittest.TestCase):
    def _load(self, extra_cam, tr_enabled=True):
        import tempfile, textwrap
        with tempfile.TemporaryDirectory() as d:
            cfg = T.CONFIG.replace('segment_pattern: "cam5_%Y%m%d_%H%M%S.mp4"',
                                   'segment_pattern: "cam5_%Y%m%d_%H%M%S.mp4"\n    ' + extra_cam)
            if not tr_enabled:
                cfg = cfg.replace("enabled: true", "enabled: false")
            p = Path(d) / "config.yaml"
            p.write_text(cfg)
            return S.Sentinel(str(p))

    def test_valid(self):
        app = self._load("session_max_seconds: 150")
        self.assertEqual(app.config.cameras[1].session_max_seconds, 150)

    def test_too_small(self):
        with self.assertRaises(ValueError):
            self._load("session_max_seconds: 5")

    def test_requires_token_refresh(self):
        with self.assertRaises(ValueError):
            self._load("session_max_seconds: 150", tr_enabled=False)

    def test_disabled_camera_ignores_session_rotation_settings(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            cfg = T.CONFIG.replace(
                'segment_pattern: "cam5_%Y%m%d_%H%M%S.mp4"',
                'segment_pattern: "cam5_%Y%m%d_%H%M%S.mp4"\n'
                '    enabled: false\n    session_max_seconds: 150',
            ).replace("enabled: true", "enabled: false")
            p = Path(d) / "config.yaml"
            p.write_text(cfg)
            app = S.Sentinel(str(p))
            try:
                cam5 = next(cam for cam in app.config.cameras if cam.id == "cam5")
                self.assertFalse(cam5.enabled)
                self.assertEqual(cam5.session_max_seconds, 150)
            finally:
                app.db.close()


if __name__ == "__main__":
    unittest.main()
