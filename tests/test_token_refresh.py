#!/usr/bin/env python3
"""
Offline tests for Sentinel's token_refresh feature (rtsps_support branch).

No cameras, no network, no rclone, no real ffmpeg needed. Run from the repo root:

    python3 -m unittest tests.test_token_refresh -v
    # or just one test:
    python3 -m unittest tests.test_token_refresh.TestRedact -v

What is covered
  1. Config loading/validation of the `token_refresh` section (incl. your real config shape)
  2. parse_refresh_output()   - token vs full-URL output, blank lines, garbage
  3. redact_url()             - credentials / token masking (incl. passwords containing '@')
  4. refresh_camera_url()     - success, non-zero exit, empty output, garbage, timeout,
                                {camera_id} substitution, "keeps previous URL on failure"
  5. Persistence              - data/refreshed_urls.json written, reused after "restart",
                                config.yaml never modified
  6. token_refresh_worker()   - runs at startup, only enabled cameras in camera_ids
  7. capture_camera()         - a fake ffmpeg proves the NEW url is used on the next restart
  8. Logs                     - token never appears in log output
"""

import asyncio
import json
import logging
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import sentinel as S  # noqa: E402

SECRET_TOKEN = "SUPERSECRETTOKEN123"
QUBO_URL = f"rtsps://wowza.platform.quboworld.com:443/live/dev-uuid?token={SECRET_TOKEN}"

# Mirrors the structure of the real server config (5 cams, cam5 = {token}).
BASE_CONFIG = textwrap.dedent("""\
    global:
      segment_duration: 30
      buffer_dir: "./data/buffer"
      max_buffer_mb: 500
      verify_uploads: true
      log_level: "info"
    accounts:
      cam1_gdrive: {type: gdrive, remote_name: gdrive_cam1, path: cctv/cam1}
      cam5_gdrive: {type: gdrive, remote_name: gdrive_cam5, path: cctv/cam5}
    cameras:
      - id: "cam1"
        name: "Car Main Gate"
        rtsp_url: "rtsp://admin:admin@123@192.168.1.2:554/cam/realmonitor?channel=1&subtype=0"
        stream: "main"
        audio: true
        account: "cam1_gdrive"
        ffmpeg_input_opts: "-rtsp_transport tcp -timeout 10000000"
        ffmpeg_output_opts: "-c copy -f segment -reset_timestamps 1 -strftime 1"
        segment_pattern: "cam1_%Y%m%d_%H%M%S.mp4"
        enabled: true
      - id: "cam5"
        name: "WiFi Hall"
        rtsp_url: "{token}"
        stream: "main"
        audio: true
        account: "cam5_gdrive"
        ffmpeg_input_opts: "-rtsp_transport tcp -timeout 10000000"
        ffmpeg_output_opts: "-c copy -f segment -reset_timestamps 1 -strftime 1"
        segment_pattern: "cam5_%Y%m%d_%H%M%S.mp4"
        enabled: true
    health:
      port: 0
    token_refresh:
      enabled: true
      interval_minutes: 30
      camera_ids: ["cam5"]
      command: "echo placeholder"
""")


def write_cfg(tmp: Path, token_refresh_block: str = None, cam5_url: str = None) -> Path:
    """Write <tmp>/config/config.yaml (buffer_dir resolves to <tmp>/data/buffer)."""
    text = BASE_CONFIG
    if token_refresh_block is not None:
        text = text[: text.index("token_refresh:")] + token_refresh_block
    if cam5_url is not None:
        text = text.replace('rtsp_url: "{token}"', f'rtsp_url: "{cam5_url}"')
    cfg_dir = tmp / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    p = cfg_dir / "config.yaml"
    p.write_text(text)
    return p


def make_app(cfg_path: Path, command: str = None) -> "S.Sentinel":
    app = S.Sentinel(str(cfg_path))
    if command is not None:
        app.config.token_refresh.command = command
    app.running = True
    return app


def cam(app, cid):
    return next(c for c in app.config.cameras if c.id == cid)


class Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.cfg_path = write_cfg(self.tmp)
        self.apps = []
        # keep the sentinel logger quiet but capturable
        logging.getLogger("sentinel").handlers.clear()

    def tearDown(self):
        for a in self.apps:
            try:
                a.db.close()
            except Exception:
                pass
        self._td.cleanup()

    def app(self, command=None, cfg_path=None):
        a = make_app(cfg_path or self.cfg_path, command)
        self.apps.append(a)
        return a

    def run_async(self, coro):
        return asyncio.run(coro)


# ---------------------------------------------------------------- 1. config
class TestConfig(Base):
    def test_real_shape_config_loads(self):
        a = self.app()
        tr = a.config.token_refresh
        self.assertTrue(tr.enabled)
        self.assertEqual(tr.interval_minutes, 30)
        self.assertEqual(tr.camera_ids, ["cam5"])
        self.assertEqual(len(a.config.cameras), 2)

    def test_disabled_skips_validation(self):
        p = write_cfg(self.tmp, "token_refresh:\n  enabled: false\n  interval_minutes: 0\n")
        self.app(cfg_path=p)  # must not raise

    def test_missing_section_ok(self):
        p = write_cfg(self.tmp, "")
        a = self.app(cfg_path=p)
        self.assertFalse(a.config.token_refresh.enabled)

    def test_enabled_requires_command(self):
        p = write_cfg(self.tmp, 'token_refresh:\n  enabled: true\n  camera_ids: ["cam5"]\n')
        with self.assertRaisesRegex(ValueError, "requires token_refresh.command"):
            S.Sentinel(str(p))

    def test_enabled_requires_camera_ids(self):
        p = write_cfg(self.tmp, 'token_refresh:\n  enabled: true\n  command: "x"\n  camera_ids: []\n')
        with self.assertRaisesRegex(ValueError, "requires token_refresh.camera_ids"):
            S.Sentinel(str(p))

    def test_interval_must_be_ge_1(self):
        p = write_cfg(self.tmp, 'token_refresh:\n  enabled: true\n  interval_minutes: 0\n'
                                '  command: "x"\n  camera_ids: ["cam5"]\n')
        with self.assertRaisesRegex(ValueError, "interval_minutes must be >= 1"):
            S.Sentinel(str(p))

    def test_unknown_camera_id_rejected(self):
        p = write_cfg(self.tmp, 'token_refresh:\n  enabled: true\n  command: "x"\n  camera_ids: ["nope"]\n')
        with self.assertRaisesRegex(ValueError, "unknown camera id"):
            S.Sentinel(str(p))


# ---------------------------------------------------------------- 2. parse
class TestParse(Base):
    def setUp(self):
        super().setUp()
        self.a = self.app()

    def test_token_substituted_into_template(self):
        out = self.a.parse_refresh_output("abc123\n", "rtsps://h/live/x?token={token}")
        self.assertEqual(out, "rtsps://h/live/x?token=abc123")

    def test_template_is_only_token_uses_full_url(self):
        # YOUR cam5 case: rtsp_url == "{token}", command prints a full rtsps URL
        out = self.a.parse_refresh_output(QUBO_URL + "\n", "{token}")
        self.assertEqual(out, QUBO_URL)

    def test_last_nonempty_line_wins(self):
        out = self.a.parse_refresh_output("Logging in...\nWarning: foo\n" + QUBO_URL + "\n\n  \n", "{token}")
        self.assertEqual(out, QUBO_URL)

    def test_no_placeholder_needs_full_url(self):
        self.assertEqual(self.a.parse_refresh_output(QUBO_URL, "rtsps://old"), QUBO_URL)
        self.assertEqual(self.a.parse_refresh_output("rtsp://u:p@h/s", "rtsp://old"), "rtsp://u:p@h/s")

    def test_no_placeholder_rejects_bare_token(self):
        with self.assertRaisesRegex(RuntimeError, "neither a token"):
            self.a.parse_refresh_output("justatoken", "rtsps://old")

    def test_whitespace_token_rejected_with_template(self):
        with self.assertRaisesRegex(RuntimeError, "whitespace"):
            self.a.parse_refresh_output("Error: session expired", "rtsps://h/live/x?token={token}")

    def test_bare_template_garbage_rejected(self):
        with self.assertRaises(RuntimeError):
            self.a.parse_refresh_output("justatoken", "{token}")

    def test_empty_output_rejected(self):
        for s in ("", "\n\n", "   \n"):
            with self.assertRaisesRegex(RuntimeError, "printed nothing"):
                self.a.parse_refresh_output(s, "{token}")


# ---------------------------------------------------------------- 3. redact
class TestRedact(unittest.TestCase):
    def test_token_masked(self):
        r = S.redact_url(QUBO_URL)
        self.assertNotIn(SECRET_TOKEN, r)
        self.assertIn("token=***", r)

    def test_token_masked_mid_query(self):
        r = S.redact_url("rtsps://h/live/x?token=SECRET&foo=1")
        self.assertNotIn("SECRET", r)
        self.assertIn("foo=1", r)

    def test_simple_password_masked(self):
        r = S.redact_url("rtsp://admin:hunter2@192.168.1.2:554/s")
        self.assertNotIn("hunter2", r)

    def test_password_with_at_sign_exact_output(self):
        r = S.redact_url("rtsp://admin:admin@123@192.168.1.2:554/cam/realmonitor?channel=1&subtype=0")
        self.assertEqual(r, "rtsp://admin:***@192.168.1.2:554/cam/realmonitor?channel=1&subtype=0")

    def test_no_credentials_left_untouched(self):
        for u in ("rtsp://192.168.1.2:554/stream1", "rtsp://cam.local/s?email=a@b.com"):
            self.assertEqual(S.redact_url(u), u)

    def test_user_without_password_untouched(self):
        self.assertEqual(S.redact_url("rtsp://admin@192.168.1.2/s"), "rtsp://admin@192.168.1.2/s")

    def test_password_containing_at_sign_fully_masked(self):
        """Your cams 1-4 use password 'admin@123'. The '123' part must not reach the logs."""
        r = S.redact_url("rtsp://admin:admin@123@192.168.1.2:554/cam/realmonitor?channel=1&subtype=0")
        self.assertNotIn("admin@123", r)
        self.assertNotIn("***@123", r, f"password tail leaked in log line: {r}")


# ---------------------------------------------------------------- 4. refresh
class TestRefreshCamera(Base):
    def test_success_with_full_url(self):
        a = self.app(command=f"echo 'logging in'; echo '{QUBO_URL}'")
        c = cam(a, "cam5")
        self.run_async(a.refresh_camera_url(c))
        self.assertEqual(c.rtsp_url, QUBO_URL)

    def test_success_with_token_and_template(self):
        p = write_cfg(self.tmp, cam5_url="rtsps://h/live/x?token={token}",
                      token_refresh_block='token_refresh:\n  enabled: true\n  command: "x"\n  camera_ids: ["cam5"]\n')
        a = self.app(command="echo newtok", cfg_path=p)
        c = cam(a, "cam5")
        self.run_async(a.refresh_camera_url(c))
        self.assertEqual(c.rtsp_url, "rtsps://h/live/x?token=newtok")
        # the template must survive so the NEXT refresh substitutes correctly
        self.assertEqual(a.url_templates["cam5"], "rtsps://h/live/x?token={token}")
        self.run_async(a.refresh_camera_url(c))  # second refresh must still work
        self.assertEqual(c.rtsp_url, "rtsps://h/live/x?token=newtok")

    def test_camera_id_placeholder_replaced(self):
        a = self.app(command="echo rtsps://h/{camera_id}?token=t")
        c = cam(a, "cam5")
        self.run_async(a.refresh_camera_url(c))
        self.assertEqual(c.rtsp_url, "rtsps://h/cam5?token=t")

    def test_nonzero_exit_keeps_previous_url(self):
        a = self.app(command="echo boom >&2; exit 3")
        c = cam(a, "cam5")
        before = c.rtsp_url
        with self.assertLogs("sentinel", "WARNING") as cm:
            self.run_async(a.refresh_camera_url(c))
        self.assertEqual(c.rtsp_url, before)
        self.assertTrue(any("exited 3" in m and "boom" in m for m in cm.output), cm.output)

    def test_nonzero_exit_even_with_url_on_stdout_is_rejected(self):
        a = self.app(command=f"echo '{QUBO_URL}'; exit 1")
        c = cam(a, "cam5")
        before = c.rtsp_url
        self.run_async(a.refresh_camera_url(c))
        self.assertEqual(c.rtsp_url, before)

    def test_empty_output_keeps_previous_url(self):
        a = self.app(command="true")
        c = cam(a, "cam5")
        before = c.rtsp_url
        self.run_async(a.refresh_camera_url(c))
        self.assertEqual(c.rtsp_url, before)

    def test_garbage_output_keeps_previous_url(self):
        a = self.app(command="echo 'Traceback: session expired, please login'")
        c = cam(a, "cam5")
        c.rtsp_url = "rtsps://old/live/x?token=old"
        a.url_templates["cam5"] = "rtsps://old/live/x?token=old"  # no {token}: needs a full URL
        before = c.rtsp_url
        self.run_async(a.refresh_camera_url(c))
        self.assertEqual(c.rtsp_url, before)

    def test_bare_template_rejects_non_url_garbage(self):
        """YOUR cam5 has rtsp_url == "{token}". If qubopy exits 0 but prints an error/notice
        as its last line, that text must NOT become the stream URL (and get persisted)."""
        a = self.app(command="echo 'Error: session expired, run qubopy login'")
        c = cam(a, "cam5")
        before = c.rtsp_url
        self.run_async(a.refresh_camera_url(c))
        self.assertEqual(c.rtsp_url, before, f"garbage accepted as URL: {c.rtsp_url!r}")
        self.assertFalse(a.refreshed_urls_path.exists(), "garbage was persisted to refreshed_urls.json")

    def test_missing_command_binary_keeps_previous_url(self):
        a = self.app(command="/nonexistent/python -m qubopy stream")
        c = cam(a, "cam5")
        before = c.rtsp_url
        self.run_async(a.refresh_camera_url(c))
        self.assertEqual(c.rtsp_url, before)

    def test_timeout_kills_whole_process_tree_and_keeps_url(self):
        """A hung child of the shell (e.g. a stuck qubopy) must die too, not just /bin/sh."""
        marker = f"sentinel_hang_{os.getpid()}"
        # non-exec'd compound command => sh spawns a real child process
        a = self.app(command=f"sleep 31 # {marker}; echo done")
        a.config.token_refresh.command = f"/bin/sleep 31 && echo done # {marker}"
        c = cam(a, "cam5")
        before = c.rtsp_url
        real_wait_for = asyncio.wait_for

        async def fast_wait_for(aw, timeout):  # shrink the hard-coded 60s
            return await real_wait_for(aw, timeout=0.5)

        t0 = __import__("time").time()
        with mock.patch.object(S.asyncio, "wait_for", fast_wait_for):
            with self.assertLogs("sentinel", "WARNING") as cm:
                self.run_async(a.refresh_camera_url(c))
        elapsed = __import__("time").time() - t0
        self.assertEqual(c.rtsp_url, before)
        self.assertTrue(any("timed out" in m for m in cm.output), cm.output)
        self.assertLess(elapsed, 10, "returned only after the orphaned child exited")
        alive = __import__("subprocess").run(["pgrep", "-f", marker], capture_output=True, text=True).stdout.split()
        self.assertEqual(alive, [], f"orphaned child still running: {alive}")

    def test_token_not_in_logs(self):
        a = self.app(command=f"echo '{QUBO_URL}'")
        c = cam(a, "cam5")
        with self.assertLogs("sentinel", "INFO") as cm:
            self.run_async(a.refresh_camera_url(c))
        self.assertTrue(any("Token refreshed" in m for m in cm.output))
        for m in cm.output:
            self.assertNotIn(SECRET_TOKEN, m)


# ---------------------------------------------------------------- 5. persistence
class TestPersistence(Base):
    def test_persisted_and_reused_after_restart(self):
        a = self.app(command=f"echo '{QUBO_URL}'")
        self.run_async(a.refresh_camera_url(cam(a, "cam5")))

        f = self.tmp / "data" / "refreshed_urls.json"
        self.assertTrue(f.exists(), "refreshed_urls.json not written next to sentinel_db")
        data = json.loads(f.read_text())
        self.assertEqual(data["cam5"]["url"], QUBO_URL)
        self.assertIn("refreshed_at", data["cam5"])

        # "restart": brand-new Sentinel from the same config
        b = self.app()
        self.assertEqual(cam(b, "cam5").rtsp_url, QUBO_URL)
        # unrefreshed cams untouched
        self.assertIn("192.168.1.2", cam(b, "cam1").rtsp_url)
        # template remains the config value so a later refresh still works
        self.assertEqual(b.url_templates["cam5"], "{token}")

    def test_config_yaml_never_modified(self):
        before = self.cfg_path.read_bytes()
        a = self.app(command=f"echo '{QUBO_URL}'")
        self.run_async(a.refresh_camera_url(cam(a, "cam5")))
        self.assertEqual(self.cfg_path.read_bytes(), before)

    def test_multiple_cameras_persist_independently(self):
        a = self.app()
        a._save_refreshed_url("cam5", "rtsps://a?token=1")
        a._save_refreshed_url("cam1", "rtsps://b?token=2")
        data = json.loads(a.refreshed_urls_path.read_text())
        self.assertEqual(data["cam5"]["url"], "rtsps://a?token=1")
        self.assertEqual(data["cam1"]["url"], "rtsps://b?token=2")
        self.assertFalse(a.refreshed_urls_path.with_suffix(".json.tmp").exists())

    def test_corrupt_json_does_not_crash_startup(self):
        (self.tmp / "data").mkdir(exist_ok=True)
        (self.tmp / "data" / "refreshed_urls.json").write_text("{not json")
        a = self.app()  # must not raise
        self.assertEqual(cam(a, "cam5").rtsp_url, "{token}")

    def test_failed_refresh_does_not_overwrite_persisted_url(self):
        a = self.app(command=f"echo '{QUBO_URL}'")
        self.run_async(a.refresh_camera_url(cam(a, "cam5")))
        a.config.token_refresh.command = "exit 1"
        self.run_async(a.refresh_camera_url(cam(a, "cam5")))
        data = json.loads(a.refreshed_urls_path.read_text())
        self.assertEqual(data["cam5"]["url"], QUBO_URL)


# ---------------------------------------------------------------- 6. worker
class TestWorker(Base):
    def _run_one_pass(self, app):
        """Run token_refresh_worker for exactly one pass (sleep is patched to stop it)."""
        async def fake_sleep(seconds):
            self.slept = seconds
            app.running = False

        async def go():
            with mock.patch.object(S.asyncio, "sleep", fake_sleep):
                await app.token_refresh_worker()
        self.run_async(go())

    def test_refreshes_at_startup_then_sleeps_interval(self):
        a = self.app(command=f"echo '{QUBO_URL}'")
        self._run_one_pass(a)
        self.assertEqual(cam(a, "cam5").rtsp_url, QUBO_URL)
        self.assertEqual(self.slept, 30 * 60)

    def test_only_listed_cameras_refreshed(self):
        a = self.app(command=f"echo '{QUBO_URL}'")
        cam1_before = cam(a, "cam1").rtsp_url
        self._run_one_pass(a)
        self.assertEqual(cam(a, "cam1").rtsp_url, cam1_before)

    def test_disabled_camera_skipped(self):
        a = self.app(command=f"echo '{QUBO_URL}'")
        cam(a, "cam5").enabled = False
        self._run_one_pass(a)
        self.assertEqual(cam(a, "cam5").rtsp_url, "{token}")

    def test_one_failure_does_not_stop_other_cameras(self):
        p = write_cfg(self.tmp, 'token_refresh:\n  enabled: true\n  interval_minutes: 1\n'
                                '  camera_ids: ["cam1","cam5"]\n  command: "x"\n',
                      )
        # cam1 template has no {token}: command fails for it ("exit 1") but succeeds for cam5
        a = self.app(cfg_path=p,
                     command=f"if [ '{{camera_id}}' = cam1 ]; then exit 1; else echo '{QUBO_URL}'; fi")
        self._run_one_pass(a)
        self.assertEqual(cam(a, "cam5").rtsp_url, QUBO_URL)
        self.assertIn("192.168.1.2", cam(a, "cam1").rtsp_url)


# ---------------------------------------------------------------- 7. capture
class TestCaptureUsesNewUrl(Base):
    """Puts a fake `ffmpeg` first on PATH that just records its argv and exits,
    so we can see which URL each (re)start of the capture loop used."""

    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.argv_log = self.tmp / "ffmpeg_calls.txt"
        fake = self.bin / "ffmpeg"
        fake.write_text(f'#!/bin/sh\necho "$@" >> "{self.argv_log}"\nexit 1\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self._env = mock.patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ['PATH']}"})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        super().tearDown()

    def test_restart_after_refresh_uses_new_url(self):
        a = self.app(command=f"echo '{QUBO_URL}'")
        c = cam(a, "cam5")
        a.camera_states["cam5"] = S.CameraState(config=c)
        real_sleep = asyncio.sleep
        calls = {"n": 0}

        async def fake_sleep(sec):
            calls["n"] += 1
            if calls["n"] == 1:
                # between ffmpeg run #1 and #2 the refresh worker delivers a token
                await a.refresh_camera_url(c)
            else:
                a.running = False
            await real_sleep(0)

        async def go():
            with mock.patch.object(S.asyncio, "sleep", fake_sleep):
                with self.assertLogs("sentinel", "INFO") as cm:
                    await a.capture_camera("cam5")
            return cm.output

        logs = self.run_async(go())
        runs = self.argv_log.read_text().strip().splitlines()
        self.assertGreaterEqual(len(runs), 2, runs)
        self.assertIn("{token}", runs[0], "first start should still have the placeholder")
        self.assertIn(QUBO_URL, runs[1], "restart after refresh must use the refreshed URL")
        self.assertIn("-rtsp_transport tcp", runs[1])
        self.assertTrue(any("unrefreshed {token}" in m for m in logs), "expected placeholder warning")
        for m in logs:
            self.assertNotIn(SECRET_TOKEN, m, f"token leaked in log: {m}")


if __name__ == "__main__":
    unittest.main(verbosity=2)