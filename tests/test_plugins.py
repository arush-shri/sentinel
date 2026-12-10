"""Offline tests for the plugin stream feeder (top-level `plugins:` in config).

No camera, network or rclone needed:

    PYTHONPATH=. python -m unittest tests.test_plugins -v      # from the repo root
"""
import asyncio
import os
import stat
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_token_refresh as T  # noqa: E402
from src.infrastructure.ffmpeg import build_plugin_stream_command  # noqa: E402
from src.services.plugin_service import pump_stream  # noqa: E402

S = T.S


def config_with_plugins(block: str) -> str:
    return T.CONFIG + "\nplugins:\n" + block


# ------------------------------------------------------------------ config
class TestPluginConfig(T.Base):
    def load(self, block):
        p = self.write_cfg(config_with_plugins(block))
        a = S.Sentinel(str(p))
        self.apps.append(a)
        return a

    def test_defaults(self):
        a = self.load('  - command: "cat"\n')
        (pl,) = a.config.plugins
        self.assertEqual(pl.name, "plugin0")
        self.assertEqual(pl.command, "cat")
        self.assertEqual(pl.streams, "both")
        self.assertTrue(pl.enabled)
        self.assertEqual(pl.restart_delay, 5)

    def test_explicit_values(self):
        a = self.load('  - name: "tester"\n    command: "cat > /tmp/x"\n'
                      '    streams: "video"\n    enabled: true\n    restart_delay: 3\n')
        pl = a.config.plugins[0]
        self.assertEqual((pl.name, pl.streams, pl.enabled, pl.restart_delay),
                         ("tester", "video", True, 3))

    def test_multiple_plugins_get_default_names(self):
        a = self.load('  - command: "cat"\n  - command: "tee /dev/null"\n')
        self.assertEqual([p.name for p in a.config.plugins], ["plugin0", "plugin1"])

    def test_invalid_streams_rejected(self):
        with self.assertRaisesRegex(ValueError, "streams must be"):
            self.load('  - name: "t"\n    command: "cat"\n    streams: "everything"\n')

    def test_enabled_requires_command(self):
        with self.assertRaisesRegex(ValueError, "requires a command"):
            self.load('  - name: "t"\n    enabled: true\n')

    def test_negative_restart_delay_rejected(self):
        with self.assertRaisesRegex(ValueError, "restart_delay must be >= 0"):
            self.load('  - name: "t"\n    command: "cat"\n    restart_delay: -1\n')

    def test_disabled_plugin_needs_no_command(self):
        a = self.load('  - name: "t"\n    enabled: false\n')
        self.assertFalse(a.config.plugins[0].enabled)

    def test_sentinel_has_feeder(self):
        a = self.load('  - command: "cat"\n')
        self.assertTrue(hasattr(a, "plugin_feeder"))


# ------------------------------------------------------------------ ffmpeg command
class TestBuildPluginStreamCommand(unittest.TestCase):
    def setUp(self):
        self.cam = mock.Mock(ffmpeg_input_opts="-rtsp_transport tcp -timeout 10000000")

    @staticmethod
    def pairs(cmd):
        return list(zip(cmd, cmd[1:]))

    def test_both_streams(self):
        cmd = build_plugin_stream_command(self.cam, "rtsp://example.com/s", "both")
        p = self.pairs(cmd)
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn(("-i", "rtsp://example.com/s"), p)
        self.assertIn(("-map", "0:v:0"), p)
        self.assertIn(("-map", "0:a:0?"), p)
        self.assertIn(("-c:v", "copy"), p)
        self.assertIn(("-c:a", "aac"), p)
        self.assertIn(("-flush_packets", "1"), p)
        self.assertEqual(cmd[-3:], ["-f", "mpegts", "pipe:1"])
        self.assertIn(("-rtsp_transport", "tcp"), p)

    def test_default_is_both(self):
        cmd = build_plugin_stream_command(self.cam, "rtsp://example.com/s")
        p = self.pairs(cmd)
        self.assertIn(("-map", "0:v:0"), p)
        self.assertIn(("-map", "0:a:0?"), p)

    def test_video_only(self):
        cmd = build_plugin_stream_command(self.cam, "rtsp://example.com/s", "video")
        p = self.pairs(cmd)
        self.assertIn(("-map", "0:v:0"), p)
        self.assertIn("-an", cmd)
        self.assertFalse(any(a.startswith("0:a") for a in cmd))
        self.assertIn(("-c:v", "copy"), p)
        self.assertNotIn("-c:a", cmd)
        self.assertEqual(cmd[-3:], ["-f", "mpegts", "pipe:1"])

    def test_audio_only(self):
        cmd = build_plugin_stream_command(self.cam, "rtsp://example.com/s", "audio")
        p = self.pairs(cmd)
        self.assertIn(("-map", "0:a:0"), p)
        self.assertIn("-vn", cmd)
        self.assertFalse(any(a.startswith("0:v") for a in cmd))
        self.assertIn(("-c:a", "aac"), p)
        self.assertNotIn("-c:v", cmd)
        self.assertEqual(cmd[-3:], ["-f", "mpegts", "pipe:1"])


# ------------------------------------------------------------------ pump
class FakeStdin:
    def __init__(self):
        self.chunks = []
        self.closed = False

    def write(self, b):
        self.chunks.append(b)

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class TestPumpStream(unittest.IsolatedAsyncioTestCase):
    async def test_copies_until_eof_then_closes(self):
        r = asyncio.StreamReader()
        r.feed_data(b"hello ")
        r.feed_data(b"world")
        r.feed_eof()
        dst = FakeStdin()
        await pump_stream(r, dst)
        self.assertEqual(b"".join(dst.chunks), b"hello world")
        self.assertTrue(dst.closed)

    async def test_empty_stream_just_closes(self):
        r = asyncio.StreamReader()
        r.feed_eof()
        dst = FakeStdin()
        await pump_stream(r, dst)
        self.assertEqual(dst.chunks, [])
        self.assertTrue(dst.closed)

    async def test_broken_pipe_ends_quietly(self):
        r = asyncio.StreamReader()
        r.feed_data(b"x")
        r.feed_eof()

        class Broken(FakeStdin):
            def write(self, b):
                raise BrokenPipeError()

        dst = Broken()
        await pump_stream(r, dst)  # must not raise
        self.assertTrue(dst.closed)


# ------------------------------------------------------------------ feeder: {token} wait (any OS, nothing is spawned)
class TestPluginFeederTokenWait(T.Base):
    def make_app(self, extra=""):
        cfg = config_with_plugins(extra or '  - name: "tester"\n    command: "cat"\n'
                                           '    streams: "both"\n    enabled: true\n    restart_delay: 1\n')
        p = self.write_cfg(cfg)
        a = S.Sentinel(str(p))
        a.running = True
        self.apps.append(a)
        return a

    def test_waits_for_first_token_refresh(self):
        # cam5's rtsp_url is "{token}": the feeder must not start anything until a real URL exists
        a = self.make_app()
        plugin = a.config.plugins[0]
        c = self.cam(a, "cam5")
        a.camera_states["cam5"] = S.CameraState(config=c)
        self.assertEqual(c.rtsp_url, "{token}")

        spawned = []
        real_exec = asyncio.create_subprocess_exec

        async def spy_exec(*args, **kw):
            spawned.append(args[0])
            return await real_exec(*args, **kw)

        real_sleep = asyncio.sleep
        events = []

        async def fake_sleep(sec):
            events.append(sec)
            a.running = False
            await real_sleep(0)

        async def go():
            with mock.patch.object(S.asyncio, "sleep", fake_sleep), \
                 mock.patch.object(S.asyncio, "create_subprocess_exec", spy_exec):
                await a.plugin_feeder(plugin, "cam5")

        asyncio.run(go())
        self.assertEqual(events, [2], "only the {token} wait happened")
        self.assertEqual(spawned, [], "no ffmpeg/plugin may start on the {token} placeholder")


# ------------------------------------------------------------------ feeder e2e (POSIX)
@unittest.skipUnless(os.name == "posix", "fake #!/bin/sh ffmpeg needs a POSIX shell")
class TestPluginFeederE2E(T.Base):
    def setUp(self):
        super().setUp()
        bindir = self.tmp / "bin"
        bindir.mkdir()
        self.calls = self.tmp / "ffmpeg_calls.txt"
        fake = bindir / "ffmpeg"
        # records its argv, emits one line of "stream" data, exits cleanly
        fake.write_text(
            f'#!/bin/sh\necho "$@" >> "{self.calls}"\necho FAKE_STREAM_DATA\nexit 0\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        p = mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"})
        p.start()
        self.addCleanup(p.stop)

    def make_app(self, extra=""):
        cfg = config_with_plugins(extra or '  - name: "tester"\n    command: "cat"\n'
                                           '    streams: "both"\n    enabled: true\n    restart_delay: 1\n')
        p = self.write_cfg(cfg)
        a = S.Sentinel(str(p))
        a.running = True
        self.apps.append(a)
        return a

    def test_feeds_stream_to_plugin_stdin(self):
        out = self.tmp / "plugin_out"
        cmd = (
            "echo {camera_id} > " + str(self.tmp / "cam.arg") + "; "
            'echo "$SENTINEL_CAMERA_ID" > ' + str(self.tmp / "cam.env") + "; "
            'echo "$SENTINEL_PLUGIN_NAME" > ' + str(self.tmp / "plugin.env") + "; "
            "cat > " + str(out)
        )
        a = self.make_app(
            '  - name: "tester"\n'
            f'    command: {T.shell_quote(cmd)}\n'
            '    streams: "both"\n    enabled: true\n    restart_delay: 1\n')
        plugin = a.config.plugins[0]
        c = self.cam(a, "cam1")
        a.camera_states["cam1"] = S.CameraState(config=c)

        real_sleep = asyncio.sleep

        async def fake_sleep(sec):  # stop the feeder loop after the first run
            a.running = False
            await real_sleep(0)

        async def go():
            with mock.patch.object(S.asyncio, "sleep", fake_sleep):
                await asyncio.wait_for(a.plugin_feeder(plugin, "cam1"), 15)

        asyncio.run(go())

        # the plugin received exactly what the fake ffmpeg "streamed"
        self.assertEqual(out.read_bytes(), b"FAKE_STREAM_DATA\n")
        # {camera_id} substitution + env vars
        self.assertEqual((self.tmp / "cam.arg").read_text().strip(), "cam1")
        self.assertEqual((self.tmp / "cam.env").read_text().strip(), "cam1")
        self.assertEqual((self.tmp / "plugin.env").read_text().strip(), "tester")
        # ffmpeg was started as a MPEG-TS pipe against the camera URL
        calls = self.calls.read_text()
        self.assertIn("-f mpegts pipe:1", calls.replace("\n", " "))
        self.assertIn("rtsp://admin:pw@example.com:554/cam/realmonitor?channel=1&subtype=0", calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
