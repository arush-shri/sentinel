#!/usr/bin/env python3
"""
Sentinel - Continuous RTSP capture with cloud upload
Supports multiple cameras, accounts, automatic cleanup
"""

import asyncio
import json
import logging
import os
import pwd  # Linux-only app (systemd/rclone)
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import yaml

try:
    import sqlite3
except ImportError:  # reported with install instructions by check_requirements()
    sqlite3 = None
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

# ---------- Configuration ----------

@dataclass
class AccountConfig:
    key: str
    type: str
    remote_name: str
    path: str
    bwlimit: Optional[str] = None

@dataclass
class CameraConfig:
    id: str
    name: str
    rtsp_url: str
    account: str
    ffmpeg_input_opts: str
    ffmpeg_output_opts: str
    segment_pattern: str
    enabled: bool = True
    # Which stream to record: "main" (default) or "sub"
    stream: str = "main"
    # Keep audio? Default True — re-encoded to AAC since many cameras send
    # pcm_alaw/g711 which MP4 cannot mux with -c copy. Set false for video-only.
    audio: bool = True
    # Seconds to wait after a NEW stream URL arrives before starting FFmpeg. Cloud relays
    # (Qubo/Wowza) advertise a placeholder h264 640x368 track in the SDP until the camera
    # really publishes (HEVC 2304x1296); connecting too early gives audio-only recordings.
    start_delay: int = 0
    # Restart FFmpeg if no video frame is written for this many seconds (0 = disabled).
    video_timeout: int = 45


def resolve_rtsp_url(cam: "CameraConfig") -> str:
    """Return the RTSP URL for the camera's configured stream (main/sub).

    Supports:
      - "{stream}" placeholder in rtsp_url -> replaced with 0 (main) / 1 (sub)
      - Dahua-style "subtype=N" -> swapped to 0 (main) / 1 (sub)
      - Hikvision-style "Channels/10N" -> swapped to 101 (main) / 102 (sub)
    """
    url = cam.rtsp_url

    if cam.stream not in ("main", "sub"):
        raise ValueError(f"[{cam.id}] stream must be 'main' or 'sub', got {cam.stream!r}")

    if "{stream}" in url:
        # Generic placeholder: 0 = main, 1 = sub (matches Dahua subtype convention)
        return url.replace("{stream}", "1" if cam.stream == "sub" else "0")
    if "subtype=" in url:  # Dahua: subtype=0 main, subtype=1 sub
        import re
        return re.sub(r"subtype=\d", "subtype=1" if cam.stream == "sub" else "subtype=0", url)
    if "Channels/10" in url:  # Hikvision: Channels/101 main, Channels/102 sub
        import re
        return re.sub(r"Channels/10\d", "Channels/102" if cam.stream == "sub" else "Channels/101", url)
    return url  # unknown scheme — use as-is


def redact_url(url: str) -> str:
    """Mask credentials and tokens in a stream URL before logging it."""
    url = re.sub(r"(://[^:/@]+):([^@]+)@", r"\1:***@", url)  # user:pass@ -> user:***@
    # mask secret-looking query params: token=, wowzatoken=, sessionId=, userUUID=, ...
    url = re.sub(r"(?i)([?&][^=&#\s]*(?:token|session|uuid)[^=&#\s]*=)[^&#\s]+", r"\1***", url)
    return url

@dataclass
class GlobalConfig:
    segment_duration: int = 60  # seconds; allowed range 30-3600 (validated in load_config)
    buffer_dir: str = "./data/buffer"  # project-local, no root needed
    max_buffer_mb: int = 500  # local buffer alert threshold in MB; allowed range 100-1048576
    verify_uploads: bool = True
    log_level: str = "info"
    cloud_quota_percent: int = 90  # when a cloud account is >= this % full, ONE oldest
    # uploaded file is deleted from the cloud (and its DB row removed) before each new
    # upload — 1 delete per 1 upload keeps usage pinned at the threshold

@dataclass
class HealthConfig:
    port: int = 9871
    path: str = "/health"
    metrics_path: str = "/metrics"

@dataclass
class TokenRefreshConfig:
    enabled: bool = False  # master switch: does any camera need its stream token refreshed?
    interval_minutes: int = 30  # re-run `command` this often (minutes, >= 1 when enabled)
    camera_ids: List[str] = field(default_factory=list)  # cameras whose rtsp_url needs a fresh token
    # Command (run via /bin/sh -c) that prints the new token — or a full rtsp(s):// URL when
    # the camera's rtsp_url has no {token} placeholder. {camera_id} is replaced with the
    # camera id. The last non-empty stdout line is used; exit code must be 0.
    command: str = ""

@dataclass
class Config:
    global_cfg: GlobalConfig
    accounts: Dict[str, AccountConfig]
    cameras: List[CameraConfig]
    health: HealthConfig
    token_refresh: TokenRefreshConfig

# ---------- State Tracking ----------

@dataclass
class SegmentInfo:
    path: Path
    camera_id: str
    account_key: str
    start_time: float
    size_bytes: int
    uploaded: bool = False
    upload_time: Optional[float] = None

@dataclass
class CameraState:
    config: CameraConfig
    process: Optional[asyncio.subprocess.Process] = None
    current_segment: Optional[SegmentInfo] = None
    segments_pending: List[SegmentInfo] = field(default_factory=list)
    # Uploaded successfully but local unlink failed — cleanup_local retries these
    segments_to_delete: List[SegmentInfo] = field(default_factory=list)
    segments_uploaded: int = 0
    segments_failed: int = 0
    last_heartbeat: float = 0
    total_bytes_uploaded: int = 0

# ---------- Persistent Segment Tracking (SQLite: sentinel_db) ----------

class SegmentDB:
    """Single SQLite database file `sentinel_db` with one table per enabled camera.

    Every buffer file gets exactly one row. `status` is LOCAL when the file is
    created on disk and flips to CLOUD once the upload is verified. The row is
    deleted only when the file is deleted from cloud storage (quota cleanup).
    """

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the startup recovery scan runs in a worker thread
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.Lock()

    def _exec(self, sql: str, params=()):
        with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    @staticmethod
    def _table(cam_id: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", cam_id):
            raise ValueError(f"camera id {cam_id!r} cannot be used as a table name")
        return f'"{cam_id}"'

    def init_tables(self, camera_ids: List[str]):
        for cid in camera_ids:
            self._exec(f"""
                CREATE TABLE IF NOT EXISTS {self._table(cid)} (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT NOT NULL UNIQUE,
                    path TEXT NOT NULL,
                    account_key TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'LOCAL',  -- LOCAL | CLOUD
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at REAL NOT NULL,
                    uploaded_at REAL
                )
            """)

    def insert_local(self, cam_id: str, seg: SegmentInfo):
        self._exec(
            f"INSERT OR IGNORE INTO {self._table(cam_id)} "
            "(filename, path, account_key, size_bytes, status, created_at) VALUES (?,?,?,?, 'LOCAL', ?)",
            (seg.path.name, str(seg.path), seg.account_key, seg.size_bytes, seg.start_time),
        )

    def mark_uploaded(self, cam_id: str, seg: SegmentInfo):
        self._exec(
            f"UPDATE {self._table(cam_id)} SET status='CLOUD', uploaded_at=? WHERE filename=?",
            (time.time(), seg.path.name),
        )

    def mark_failed(self, cam_id: str, seg: SegmentInfo, error: str):
        self._exec(
            f"UPDATE {self._table(cam_id)} SET attempts=attempts+1, last_error=? WHERE filename=?",
            (error[:500], seg.path.name),
        )

    def status_of(self, cam_id: str, filename: str) -> Optional[str]:
        with self.lock:
            row = self.conn.execute(
                f"SELECT status FROM {self._table(cam_id)} WHERE filename=?", (filename,)
            ).fetchone()
        return row[0] if row else None

    def delete_row(self, cam_id: str, filename: str):
        self._exec(f"DELETE FROM {self._table(cam_id)} WHERE filename=?", (filename,))

    def oldest_cloud(self, cam_id: str) -> Optional[tuple]:
        """Oldest CLOUD row (by uploaded_at) in this camera's table -> (filename, uploaded_at)."""
        with self.lock:
            row = self.conn.execute(
                f"SELECT filename, uploaded_at FROM {self._table(cam_id)} "
                "WHERE status='CLOUD' ORDER BY uploaded_at ASC, id ASC LIMIT 1"
            ).fetchone()
        return (row[0], row[1]) if row else None

    def close(self):
        with self.lock:
            self.conn.close()

# ---------- Health/Metrics Server ----------

class HealthHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, app_state=None, **kwargs):
        self.app_state = app_state
        super().__init__(*args, **kwargs)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == self.app_state.config.health.path:
            self.send_health()
        elif parsed.path == self.app_state.config.health.metrics_path:
            self.send_metrics()
        else:
            self.send_response(404)
            self.end_headers()

    def send_health(self):
        cameras_healthy = all(
            s.last_heartbeat > time.time() - 60
            for s in self.app_state.camera_states.values()
            if s.config.enabled
        )
        status = "healthy" if cameras_healthy else "degraded"
        self.send_response(200 if cameras_healthy else 503)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({
            "status": status,
            "timestamp": time.time(),
            "cameras": {
                cid: {
                    "enabled": s.config.enabled,
                    "last_heartbeat": s.last_heartbeat,
                    "segments_uploaded": s.segments_uploaded,
                    "segments_failed": s.segments_failed,
                    "pending_uploads": len(s.segments_pending),
                }
                for cid, s in self.app_state.camera_states.items()
            }
        }).encode())

    def send_metrics(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        lines = [
            "# HELP sentinel_segments_uploaded_total Total segments uploaded",
            "# TYPE sentinel_segments_uploaded_total counter",
        ]
        for cid, s in self.app_state.camera_states.items():
            lines.append(f'sentinel_segments_uploaded_total{{camera="{cid}"}} {s.segments_uploaded}')
            lines.append(f'sentinel_segments_failed_total{{camera="{cid}"}} {s.segments_failed}')
            lines.append(f'sentinel_pending_uploads{{camera="{cid}"}} {len(s.segments_pending)}')
            lines.append(f'sentinel_bytes_uploaded_total{{camera="{cid}"}} {s.total_bytes_uploaded}')
            if s.last_heartbeat:
                lines.append(f'sentinel_last_heartbeat{{camera="{cid}"}} {s.last_heartbeat}')
        self.wfile.write("\n".join(lines).encode())

    def log_message(self, format, *args):
        pass  # Suppress default log

# ---------- Core Application ----------

def rclone_env(writable_dir: Optional[str] = None) -> dict:
    """Return environment for rclone subprocesses with RCLONE_CONFIG resolved.

    Candidate configs (in order): preset RCLONE_CONFIG, passwd home of the
    running uid (not $HOME, which sudo/systemd may leave pointing at /root),
    SUDO_USER's home, then $HOME. A candidate must exist and be readable by
    the current uid — otherwise rclone fails with "permission denied".

    rclone also needs WRITE access to rclone.conf: it saves refreshed OAuth
    tokens there and fails with "Failed to save config ... read-only file
    system" when the file is read-only (e.g. systemd ProtectSystem=strict with
    an old unit lacking ReadWritePaths for the rclone config dir). So a
    candidate is used in place only when writable; a readable-but-not-writable
    config is copied (mode 600) to the first writable location among
    [writable_dir, system temp dir] and RCLONE_CONFIG points at the copy.
    """
    env = os.environ.copy()
    preset = env.get("RCLONE_CONFIG")
    candidates = []
    if preset:
        candidates.append(preset)
    candidates.append(os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".config", "rclone", "rclone.conf"))
    sudo_user = env.get("SUDO_USER")
    if sudo_user:
        candidates.append(f"/home/{sudo_user}/.config/rclone/rclone.conf")
    candidates.append(os.path.expanduser("~/.config/rclone/rclone.conf"))

    readable = None
    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.R_OK):
            if os.access(c, os.W_OK):
                env["RCLONE_CONFIG"] = c
                return env  # readable AND writable — use in place
            if readable is None:
                readable = c  # remember for the copy fallback below
    if readable is None:
        if preset:
            print(f"WARNING: RCLONE_CONFIG={preset} is not readable by uid {os.getuid()} — resolving rclone.conf instead",
                  file=sys.stderr)
            env.pop("RCLONE_CONFIG")  # don't let rclone chase an unreadable path
        return env

    if preset and readable != preset:
        print(f"WARNING: RCLONE_CONFIG={preset} is not readable by uid {os.getuid()} — using {readable} instead",
              file=sys.stderr)
    # Readable but not writable: copy to a writable location so rclone can
    # persist refreshed OAuth tokens (otherwise every call fails, read-only fs)
    targets = [Path(writable_dir)] if writable_dir else []
    targets.append(Path(tempfile.gettempdir()))  # PrivateTmp=yes keeps /tmp writable
    for target_dir in targets:
        copy_path = target_dir / "rclone.conf"
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(readable, copy_path)
            os.chmod(copy_path, 0o600)
            env["RCLONE_CONFIG"] = str(copy_path)
            print(f"NOTE: {readable} is not writable by uid {os.getuid()} — using writable copy "
                  f"{copy_path} so rclone can save refreshed tokens", file=sys.stderr)
            return env
        except OSError:
            continue
    print(f"WARNING: no writable location for a rclone.conf copy — using {readable} as-is", file=sys.stderr)
    env["RCLONE_CONFIG"] = readable
    return env


class Sentinel:
    # Seconds to cache `rclone about` quota results per account, so a burst of
    # queued segments doesn't spam the remote on every upload
    QUOTA_CACHE_TTL = 60

    def __init__(self, config_path: str):
        self.config = self.load_config(config_path)
        self.camera_states: Dict[str, CameraState] = {}
        self.running = False
        self._shutdown_done = False
        self._tasks: List[asyncio.Task] = []
        self.upload_queue: asyncio.Queue = asyncio.Queue()
        self.logger = self.setup_logging()
        self.health_server: Optional[HTTPServer] = None
        # App data dir (next to sentinel_db) is a writable fallback target for a
        # copy of rclone.conf when the original is read-only under systemd
        self.rclone_env = rclone_env(writable_dir=str(Path(self.config.global_cfg.buffer_dir).parent))
        # One DB file next to the buffer dir: <buffer_dir>/../sentinel_db
        self.db = SegmentDB(Path(self.config.global_cfg.buffer_dir).parent / "sentinel_db")
        self._quota_cache: Dict[str, tuple] = {}  # account_key -> (timestamp, usage_percent)
        self._quota_locks: Dict[str, asyncio.Lock] = {}  # per-account lock serializing enforce_quota
        # rtsp_url templates as written in config (a {token} placeholder stays intact).
        # Refreshed stream URLs live only in memory (cam.rtsp_url) and are re-generated
        # by token_refresh_worker at startup and then every interval.
        self.url_templates: Dict[str, str] = {c.id: c.rtsp_url for c in self.config.cameras}

    def load_config(self, path: str) -> Config:
        with open(path) as f:
            raw = yaml.safe_load(f)

        global_cfg = GlobalConfig(**raw.get("global", {}))
        if not 30 <= global_cfg.segment_duration <= 3600:
            raise ValueError(
                f"global.segment_duration must be between 30 and 3600 seconds "
                f"(got {global_cfg.segment_duration})"
            )
        if not 100 <= global_cfg.max_buffer_mb <= 1048576:
            raise ValueError(
                f"global.max_buffer_mb must be between 100 and 1048576 MB "
                f"(got {global_cfg.max_buffer_mb})"
            )
        if not 1 <= global_cfg.cloud_quota_percent <= 100:
            raise ValueError(
                f"global.cloud_quota_percent must be between 1 and 100 "
                f"(got {global_cfg.cloud_quota_percent})"
            )
        health_cfg = HealthConfig(**raw.get("health", {}))

        accounts = {}
        for key, acc in raw.get("accounts", {}).items():
            accounts[key] = AccountConfig(key=key, **acc)

        cameras = []
        for cam in raw.get("cameras", []):
            cam = dict(cam)
            cam.pop("retention_hours", None)  # deprecated: cloud cleanup is quota-based now
            cameras.append(CameraConfig(**cam))

        # Token refresh for auth/token-based stream URLs (e.g. vendor-cloud RTSPS links)
        token_refresh_cfg = TokenRefreshConfig(**(raw.get("token_refresh", {}) or {}))
        if token_refresh_cfg.enabled:
            if token_refresh_cfg.interval_minutes < 1:
                raise ValueError(
                    f"token_refresh.interval_minutes must be >= 1 "
                    f"(got {token_refresh_cfg.interval_minutes})"
                )
            if not token_refresh_cfg.command:
                raise ValueError("token_refresh.enabled=true requires token_refresh.command")
            if not token_refresh_cfg.camera_ids:
                raise ValueError("token_refresh.enabled=true requires token_refresh.camera_ids")
            known_ids = {c.id for c in cameras}
            unknown = [c for c in token_refresh_cfg.camera_ids if c not in known_ids]
            if unknown:
                raise ValueError(
                    f"token_refresh.camera_ids lists unknown camera id(s): {', '.join(unknown)} "
                    f"(known: {', '.join(sorted(known_ids)) or 'none'})"
                )

        # Resolve relative buffer_dir against the project root
        # (config file's dir, or its parent when config lives in a "config/" subdir).
        # Use absolute(), NOT resolve(): the installed service passes a symlinked
        # config path and resolve() would follow it into /etc, breaking the
        # systemd ReadWritePaths sandbox.
        if not os.path.isabs(global_cfg.buffer_dir):
            base = Path(path).absolute().parent
            if base.name == "config":
                base = base.parent
            global_cfg.buffer_dir = str(base / global_cfg.buffer_dir)

        return Config(
            global_cfg=global_cfg,
            accounts=accounts,
            cameras=cameras,
            health=health_cfg,
            token_refresh=token_refresh_cfg
        )

    def setup_logging(self) -> logging.Logger:
        logger = logging.getLogger("sentinel")
        logger.setLevel(getattr(logging, self.config.global_cfg.log_level.upper()))
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
        ))
        logger.addHandler(handler)
        return logger

    async def start(self):
        self.running = True
        self.logger.info("Starting Sentinel")
        self.logger.info(f"Using rclone config: {self.rclone_env.get('RCLONE_CONFIG') or '(rclone default resolution)'}")

        # Create buffer directory
        buffer_dir = Path(self.config.global_cfg.buffer_dir)
        buffer_dir.mkdir(parents=True, exist_ok=True)

        # Initialize camera states
        for cam_config in self.config.cameras:
            if not cam_config.enabled:
                self.logger.info(f"Camera {cam_config.id} disabled, skipping")
                continue
            state = CameraState(config=cam_config)
            self.camera_states[cam_config.id] = state
            self.logger.info(f"Initialized camera: {cam_config.id} ({cam_config.name})")

        # One DB table per enabled camera, tracking every buffer segment
        self.db.init_tables(list(self.camera_states.keys()))
        self.logger.info(f"Segment DB: {self.db.db_path} (tables: {', '.join(self.camera_states.keys()) or 'none'})")

        # Ensure all remote directories exist (create if missing)
        for acc_key, account in self.config.accounts.items():
            target = f"{account.remote_name}:{account.path}" if account.path else f"{account.remote_name}:"
            try:
                result = subprocess.run(
                    ["rclone", "lsf", target],
                    capture_output=True, text=True, timeout=30, env=self.rclone_env
                )
                if result.returncode != 0 and ("not found" in result.stderr.lower()):
                    self.logger.info(f"Creating remote directory: {target}")
                    subprocess.run(
                        ["rclone", "mkdir", target],
                        capture_output=True, text=True, timeout=30, env=self.rclone_env
                    )
            except Exception as e:
                self.logger.warning(f"Could not verify remote {target}: {e}")

        # Start health server
        if self.config.health.port > 0:
            self.start_health_server()

        # Start tasks
        tasks = [
            asyncio.create_task(self.recover_unuploaded()),
            asyncio.create_task(self.upload_worker()),
            asyncio.create_task(self.cleanup_worker()),
            asyncio.create_task(self.buffer_monitor()),
        ]
        # Warn about {token} placeholders not covered by token_refresh.camera_ids
        for cam in self.config.cameras:
            if "{token}" in self.url_templates.get(cam.id, "") and cam.id not in self.config.token_refresh.camera_ids:
                self.logger.warning(f"[{cam.id}] rtsp_url contains {{token}} but the camera is not in "
                                    f"token_refresh.camera_ids — its stream will not work")
        if self.config.token_refresh.enabled:
            tasks.append(asyncio.create_task(self.token_refresh_worker()))

        # Start capture for each camera
        for cam_id, state in self.camera_states.items():
            tasks.append(asyncio.create_task(self.capture_camera(cam_id)))

        # Wait for all (runs until signal)
        self._tasks = tasks
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            pass
        finally:
            await self.shutdown()

    def start_health_server(self):
        def handler(*args, **kwargs):
            return HealthHandler(*args, app_state=self, **kwargs)

        try:
            # SO_REUSEADDR avoids TIME_WAIT bind failures on quick restarts
            HTTPServer.allow_reuse_address = True
            self.health_server = HTTPServer(("", self.config.health.port), handler)
            thread = threading.Thread(target=self.health_server.serve_forever, daemon=True)
            thread.start()
            self.logger.info(f"Health server on port {self.config.health.port}")
        except OSError as e:
            self.logger.warning(f"Health server failed to start on port {self.config.health.port}: {e}. Continuing without it.")
            self.health_server = None

    
    async def capture_camera(self, cam_id: str):
        state = self.camera_states[cam_id]
        cam = state.config
        account = self.config.accounts[cam.account]

        buffer_dir = Path(self.config.global_cfg.buffer_dir) / cam_id
        buffer_dir.mkdir(parents=True, exist_ok=True)

        segment_pattern = buffer_dir / cam.segment_pattern

        waiting_logged = False
        last_started_url: Optional[str] = None

        while self.running:
            rtsp_url = resolve_rtsp_url(cam)

            # Wait until the first token refresh provides a real URL.
            if "{token}" in rtsp_url:
                if not waiting_logged:
                    self.logger.warning(
                        f"[{cam_id}] Waiting for the first token refresh"
                    )
                    waiting_logged = True

                await asyncio.sleep(2)
                continue

            waiting_logged = False

            # Fresh cloud session: give the camera time to start publishing video.
            if cam.start_delay > 0 and rtsp_url != last_started_url:
                self.logger.info(
                    f"[{cam_id}] New stream URL - waiting {cam.start_delay}s "
                    "for the camera to start publishing video"
                )
                await asyncio.sleep(cam.start_delay)
                if not self.running:
                    break
                rtsp_url = resolve_rtsp_url(cam)  # a refresh may have landed meanwhile
            last_started_url = rtsp_url

            self.logger.info(
                f"[{cam_id}] Recording {cam.stream} stream: "
                f"{redact_url(rtsp_url)}"
            )

            # Explicitly select video and optional audio.
            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-nostdin",
                "-loglevel", "info",
                "-progress", "pipe:1",
                "-stats_period", "5",
                *cam.ffmpeg_input_opts.split(),
                "-i", rtsp_url,

                "-map", "0:v:0",
                "-map", "0:a:0?",

                *cam.ffmpeg_output_opts.split(),

                # Keep video unchanged; encode audio to AAC if enabled.
                "-c:v", "copy",
                *(["-c:a", "aac"] if cam.audio else ["-an"]),

                "-segment_time",
                str(self.config.global_cfg.segment_duration),

                str(segment_pattern),
            ]

            self.logger.info(
                f"[{cam_id}] Starting FFmpeg capture"
            )

            open_segment: Optional[Path] = None
            stderr_tail: List[str] = []

            process = None
            progress = {"frames": 0, "changed": time.monotonic(), "stalled": False}
            helper_tasks: List[asyncio.Task] = []

            try:
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,  # -progress pipe:1
                    stderr=asyncio.subprocess.PIPE,
                )

                state.process = process

                async def read_progress():
                    async for raw in process.stdout:
                        m = re.match(r"frame=(\d+)", raw.decode(errors="replace").strip())
                        if m and int(m.group(1)) != progress["frames"]:
                            progress["frames"] = int(m.group(1))
                            progress["changed"] = time.monotonic()

                async def video_watchdog():
                    while process.returncode is None:
                        try:  # wakes immediately when FFmpeg exits, else checks every 5s
                            await asyncio.wait_for(asyncio.shield(process.wait()), 5)
                            return
                        except asyncio.TimeoutError:
                            pass
                        idle = time.monotonic() - progress["changed"]
                        if cam.video_timeout > 0 and idle > cam.video_timeout:
                            self.logger.error(
                                f"[{cam_id}] No video frames for {int(idle)}s "
                                f"(frames written so far: {progress['frames']}) - "
                                "restarting FFmpeg"
                            )
                            progress["stalled"] = True
                            process.terminate()
                            return

                helper_tasks = [
                    asyncio.create_task(read_progress()),
                    asyncio.create_task(video_watchdog()),
                ]

                async for raw_line in process.stderr:
                    line = raw_line.decode(
                        errors="replace"
                    ).strip()

                    if not line:
                        continue

                    stderr_tail.append(line)

                    if len(stderr_tail) > 50:
                        stderr_tail.pop(0)

                    # FFmpeg opens a new segment after closing the previous one.
                    match = re.search(
                        r"Opening '(.+?)' for writing",
                        line
                    )

                    if match:
                        seg_path = Path(match.group(1))

                        if (
                            open_segment is not None
                            and open_segment != seg_path
                        ):
                            await self.on_segment_created(
                                cam_id,
                                open_segment,
                                account,
                            )

                        open_segment = seg_path

                    # Log stream detection and FFmpeg errors.
                    if (
                        "Input #0" in line
                        or "Stream #" in line
                        or "Error" in line
                        or "error" in line
                        or "Output #" in line
                        or re.search(
                            r"(?i)warn|missed|non-monoton|unspecified|max delay"
                            r"|keyframe|corrupt|invalid|no frame|decode",
                            line,
                        )
                    ):
                        self.logger.info(
                            f"[{cam_id}] FFmpeg: {redact_url(line)}"
                        )

                return_code = await process.wait()
                for t in helper_tasks:
                    t.cancel()

                if progress["stalled"]:
                    # Audio-only / frozen session: get a brand-new cloud session
                    # (new URL -> start_delay applies again) and try again.
                    if open_segment is not None:
                        await self.on_segment_created(cam_id, open_segment, account)
                    if cam_id in self.config.token_refresh.camera_ids:
                        await self.refresh_camera_url(cam)
                elif return_code == 0:
                    # FFmpeg exited cleanly, so the final segment can be queued.
                    if open_segment is not None:
                        await self.on_segment_created(
                            cam_id,
                            open_segment,
                            account,
                        )

                    if self.running:
                        self.logger.warning(
                            f"[{cam_id}] FFmpeg exited normally. "
                            "Restarting in 5 seconds."
                        )

                else:
                    # Do not upload the final segment after an abnormal exit.
                    self.logger.error(
                        f"[{cam_id}] FFmpeg exited with code "
                        f"{return_code}. Final segment was not queued."
                    )

                    if stderr_tail:
                        self.logger.error(
                            f"[{cam_id}] FFmpeg diagnostics:\n"
                            + "\n".join(stderr_tail[-20:])
                        )

                if self.running:
                    await asyncio.sleep(5)

            except asyncio.CancelledError:
                # Shutdown handles termination of the active FFmpeg process.
                raise

            except Exception as exc:
                self.logger.exception(
                    f"[{cam_id}] Capture error: {exc}"
                )

                # Stop an FFmpeg process if an exception occurred while it
                # was still running.
                if process is not None and process.returncode is None:
                    try:
                        process.terminate()
                        await asyncio.wait_for(
                            process.wait(),
                            timeout=5,
                        )
                    except asyncio.TimeoutError:
                        process.kill()
                        await process.wait()
                    except ProcessLookupError:
                        pass

                if self.running:
                    await asyncio.sleep(10)

            finally:
                for t in helper_tasks:
                    t.cancel()
                if state.process is process and (
                    process is None or process.returncode is not None
                ):
                    state.process = None


    async def on_segment_created(self, cam_id: str, seg_path: Path, account: AccountConfig):
        state = self.camera_states[cam_id]
        if not seg_path.exists():
            return

        # Wait a moment for file to be fully written
        await asyncio.sleep(0.5)

        size = seg_path.stat().st_size
        # A failed mp4 header write leaves a near-empty corrupt file — never upload those
        if size < 1024:
            self.logger.warning(f"[{cam_id}] Segment too small ({size} B), likely corrupt — skipping: {seg_path.name}")
            try:
                seg_path.unlink()
            except OSError:
                pass
            return
        seg_info = SegmentInfo(
            path=seg_path,
            camera_id=cam_id,
            account_key=account.key,
            start_time=time.time(),
            size_bytes=size,
        )
        state.segments_pending.append(seg_info)
        self.db.insert_local(cam_id, seg_info)  # status = LOCAL
        state.last_heartbeat = time.time()
        self.logger.debug(f"[{cam_id}] Segment ready: {seg_path.name} ({size/1024:.1f} KB)")

    async def wait_file_stable(self, path: Path, interval: float = 1.0, max_checks: int = 5) -> bool:
        """Return True once file size stops changing (or after max_checks). False if file gone."""
        prev = None
        for _ in range(max_checks):
            try:
                cur = path.stat().st_size
            except FileNotFoundError:
                return False
            if cur == prev:
                return True
            prev = cur
            await asyncio.sleep(interval)
        return True

    async def recover_unuploaded(self):
        """Startup recovery (filesystem scan runs in a worker thread): reconcile each
        camera's buffer dir with sentinel_db and re-queue every LOCAL segment so the
        normal upload pipeline picks it up. Files already CLOUD get their leftover
        local copy deleted. DB rows are NEVER removed for missing local files — a row
        lives as long as the clip exists locally OR in the cloud, and is deleted only
        when the cloud file is deleted."""
        def scan() -> List[SegmentInfo]:
            recovered: List[SegmentInfo] = []
            buffer_root = Path(self.config.global_cfg.buffer_dir)
            min_age = self.config.global_cfg.segment_duration * 2  # skip file ffmpeg may still be writing
            for cam_id, state in self.camera_states.items():
                cam_dir = buffer_root / cam_id
                if not cam_dir.is_dir():
                    continue
                for f in sorted(cam_dir.iterdir()):
                    if not f.is_file():
                        continue
                    try:
                        st = f.stat()
                    except FileNotFoundError:
                        continue
                    if time.time() - st.st_mtime < min_age:
                        continue
                    status = self.db.status_of(cam_id, f.name)
                    if status == "CLOUD":
                        # Uploaded before a crash but local delete never happened
                        self.logger.info(f"[{cam_id}] Startup: {f.name} already CLOUD — deleting local copy")
                        try:
                            f.unlink()
                        except OSError:
                            pass
                        continue
                    if status is None:
                        # File on disk with no DB row (e.g. db was deleted) — track it
                        seg = SegmentInfo(path=f, camera_id=cam_id, account_key=state.config.account,
                                          start_time=st.st_mtime, size_bytes=st.st_size)
                        self.db.insert_local(cam_id, seg)
                    if st.st_size < 1024:
                        self.logger.warning(f"[{cam_id}] Startup: {f.name} too small — deleting corrupt stub")
                        try:
                            f.unlink()
                        except OSError:
                            pass
                        self.db.delete_row(cam_id, f.name)
                        continue
                    recovered.append(SegmentInfo(path=f, camera_id=cam_id, account_key=state.config.account,
                                                 start_time=st.st_mtime, size_bytes=st.st_size))
            return recovered

        recovered = await asyncio.to_thread(scan)
        for seg in recovered:
            self.camera_states[seg.camera_id].segments_pending.append(seg)
        if recovered:
            self.logger.info(f"Recovered {len(recovered)} unuploaded segment(s) from local buffer")

    async def upload_worker(self):
        """Single upload worker processes queue sequentially per account to avoid rate limits"""
        account_queues: Dict[str, asyncio.Queue] = defaultdict(asyncio.Queue)
        account_workers = {}

        # Route segments to per-account queues
        async def route_segments():
            while self.running:
                for cam_id, state in self.camera_states.items():
                    while state.segments_pending:
                        seg = state.segments_pending.pop(0)
                        await account_queues[seg.account_key].put(seg)
                await asyncio.sleep(1)

        # Start per-account upload workers
        for acc_key in self.config.accounts:
            account_workers[acc_key] = asyncio.create_task(
                self.upload_worker_for_account(acc_key, account_queues[acc_key])
            )

        await asyncio.gather(route_segments(), *account_workers.values())

    async def upload_worker_for_account(self, account_key: str, queue: asyncio.Queue):
        account = self.config.accounts[account_key]
        self.logger.info(f"[upload:{account_key}] Worker started")

        while self.running:
            try:
                seg = await asyncio.wait_for(queue.get(), timeout=5)
            except asyncio.TimeoutError:
                continue  # re-check self.running so shutdown isn't blocked
            # Quota management: if the account is at/over its usage threshold, delete
            # ONE oldest uploaded cloud file (from the DB) first — 1 delete per 1 upload
            await self.enforce_quota(account_key)
            # Safety net: never upload a file whose size is still changing
            if not await self.wait_file_stable(seg.path):
                self.logger.warning(f"[{seg.camera_id}] Segment vanished before upload: {seg.path.name}")
                queue.task_done()
                continue
            try:
                await self.upload_segment(seg, account)
                seg.uploaded = True
                seg.upload_time = time.time()
                self.db.mark_uploaded(seg.camera_id, seg)  # status = CLOUD
                state = self.camera_states[seg.camera_id]
                state.segments_uploaded += 1
                state.total_bytes_uploaded += seg.size_bytes
                self.logger.info(f"[{seg.camera_id}] Uploaded: {seg.path.name} -> {account.remote_name}:{account.path}")
                # Cloud copy is verified — delete the local segment immediately
                try:
                    seg.path.unlink()
                    self.logger.debug(f"[{seg.camera_id}] Deleted local segment after upload: {seg.path.name}")
                except OSError as e:
                    self.logger.warning(f"[{seg.camera_id}] Uploaded but local delete failed for {seg.path.name}: {e} — cleanup will retry")
                    state.segments_to_delete.append(seg)
            except Exception as e:
                self.logger.error(f"[{seg.camera_id}] Upload failed: {seg.path.name}: {e}")
                state = self.camera_states[seg.camera_id]
                state.segments_failed += 1
                self.db.mark_failed(seg.camera_id, seg, str(e))
                # Re-queue with backoff
                await asyncio.sleep(30)
                await queue.put(seg)
            finally:
                queue.task_done()

    async def upload_segment(self, seg: SegmentInfo, account: AccountConfig):
        remote_path = f"{account.remote_name}:{account.path}/{seg.path.name}"

        cmd = ["rclone", "copyto", "--progress"]
        if account.bwlimit:
            cmd.extend(["--bwlimit", account.bwlimit])
        if self.config.global_cfg.verify_uploads:
            cmd.append("--checksum")
        cmd.extend([str(seg.path), remote_path])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.rclone_env,
        )
        stdout, stderr = await proc.communicate()

        if proc.returncode != 0:
            err = stderr.decode()
            # Self-heal: if remote directory was deleted, recreate and retry once
            if "directory not found" in err.lower() or "not found" in err.lower():
                self.logger.warning(f"Remote dir missing for {account.remote_name}:{account.path}, recreating...")
                subprocess.run(
                    ["rclone", "mkdir", f"{account.remote_name}:{account.path}"],
                    capture_output=True, text=True, timeout=30, env=self.rclone_env
                )
                retry = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=self.rclone_env,
                )
                stdout, stderr = await retry.communicate()
                if retry.returncode != 0:
                    raise RuntimeError(f"rclone retry failed: {stderr.decode()}")
            else:
                raise RuntimeError(f"rclone failed: {err}")

        # Verify file exists on remote
        if self.config.global_cfg.verify_uploads:
            await self.verify_remote(seg.path.name, account)

    async def verify_remote(self, filename: str, account: AccountConfig):
        cmd = ["rclone", "lsf", f"{account.remote_name}:{account.path}", "--include", filename]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.rclone_env,
        )
        stdout, _ = await proc.communicate()
        if filename not in stdout.decode():
            raise RuntimeError(f"Verification failed: {filename} not found on remote")

    async def cleanup_worker(self):
        """Retry local deletes + enforce the cloud quota threshold on every account"""
        while self.running:
            try:
                await self.cleanup_local()
                for acc_key in self.config.accounts:
                    await self.enforce_quota(acc_key)
            except Exception as e:
                self.logger.error(f"Cleanup error: {e}")
            await asyncio.sleep(300)  # Every 5 minutes

    async def cleanup_local(self):
        """Safety net for immediate delete: retry unlinking local segments whose
        upload succeeded but whose immediate delete failed in upload_worker_for_account.
        Normal path: segments are deleted the moment they are uploaded, nothing is kept."""
        for cam_id, state in self.camera_states.items():
            remaining = []
            for seg in state.segments_to_delete:
                try:
                    seg.path.unlink()
                    self.logger.debug(f"[{cam_id}] Deleted local: {seg.path.name}")
                except FileNotFoundError:
                    pass  # already gone
                except Exception as e:
                    self.logger.warning(f"[{cam_id}] Failed to delete {seg.path.name}: {e}")
                    remaining.append(seg)
            state.segments_to_delete = remaining

    async def account_usage_percent(self, account: AccountConfig) -> Optional[float]:
        """Cloud account usage in percent via `rclone about --json` on the remote root.
        Returns None when the backend doesn't report a finite quota (quota enforcement
        is then skipped for that account)."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "rclone", "about", "--json", f"{account.remote_name}:",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=self.rclone_env,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                self.logger.debug(
                    f"[{account.key}] rclone about failed (quota enforcement off): "
                    f"{stderr.decode(errors='replace').strip()[:200]}"
                )
                return None
            info = json.loads(stdout.decode(errors="replace"))
            total = info.get("total") or 0
            used = info.get("used") or 0
            if total <= 0:
                return None  # unlimited or unknown quota
            return used * 100.0 / total
        except Exception as e:
            self.logger.debug(f"[{account.key}] could not read cloud quota: {e}")
            return None

    async def enforce_quota(self, account_key: str):
        """Serialize per account: the upload worker and the cleanup worker can
        trigger this concurrently; without a lock both pick the same oldest DB
        row and one of the two deletes fails with 'doesn't exist'."""
        lock = self._quota_locks.get(account_key)
        if lock is None:
            lock = self._quota_locks[account_key] = asyncio.Lock()  # created in-loop: binds to the running loop
        async with lock:
            await self._enforce_quota_locked(account_key)

    async def _enforce_quota_locked(self, account_key: str):
        """Delete-before-upload balance: when the account is at/over
        global.cloud_quota_percent full, delete exactly ONE oldest uploaded
        (CLOUD) segment — chosen from the DB, oldest first across all cameras
        on this account — before the pending upload goes out. Clips are
        ~equal size, so 1 delete per 1 upload keeps usage pinned at the
        threshold instead of growing. The deleted cloud file's DB row is
        removed too. Quota reads are cached for QUOTA_CACHE_TTL seconds so a
        burst of queued segments doesn't spam `rclone about`."""
        account = self.config.accounts[account_key]
        threshold = self.config.global_cfg.cloud_quota_percent

        now = time.time()
        cached = self._quota_cache.get(account_key)
        usage = cached[1] if cached and now - cached[0] < self.QUOTA_CACHE_TTL else None
        if usage is None:
            usage = await self.account_usage_percent(account)
            if usage is not None:
                self._quota_cache[account_key] = (now, usage)
        if usage is None or usage < threshold:
            return

        # Over threshold: delete the single oldest CLOUD row's file (1:1 balance)
        oldest = None  # (uploaded_at, cam_id, filename)
        for cam in self.config.cameras:
            if not cam.enabled or cam.account != account_key:
                continue
            row = self.db.oldest_cloud(cam.id)
            if row and (oldest is None or row[1] < oldest[0]):
                oldest = (row[1], cam.id, row[0])
        if oldest is None:
            self.logger.warning(
                f"[{account_key}] Usage {usage:.1f}% >= {threshold}% but the DB has no "
                f"CLOUD rows to delete — the next upload will likely hit storageQuotaExceeded"
            )
            return
        _, cam_id, filename = oldest
        proc = await asyncio.create_subprocess_exec(
            # --drive-use-trash=false: permanently delete on gdrive (a trashed file
            # still counts against Drive quota); harmless no-op on other backends
            "rclone", "deletefile", "--drive-use-trash=false",
            f"{account.remote_name}:{account.path}/{filename}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=self.rclone_env,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            err = stderr.decode(errors="replace").lower()
            if "doesn't exist" in err or "not found" in err or "is a directory" in err or "no such file" in err:
                # Cloud file is already gone — drop the stale DB row so it can't
                # block quota deletes forever (it would always be the oldest)
                self.db.delete_row(cam_id, filename)
                self.logger.info(f"[{cam_id}] Quota: cloud file {filename} already gone — removed stale DB row")
            else:
                self.logger.warning(
                    f"[{cam_id}] Quota: failed to delete cloud file {filename}: "
                    f"{stderr.decode(errors='replace').strip()[:200]}"
                )
            return
        self.db.delete_row(cam_id, filename)  # cloud file gone -> DB row gone
        self.logger.info(
            f"[{cam_id}] Quota: deleted oldest cloud file {filename} "
            f"(usage {usage:.1f}% >= {threshold}%) — 1 delete before this upload"
        )
        # Refresh the cache so the next check sees post-delete usage
        fresh = await self.account_usage_percent(account)
        if fresh is not None:
            self._quota_cache[account_key] = (time.time(), fresh)

    async def buffer_monitor(self):
        """Monitor buffer directory size, alert if too large"""
        while self.running:
            try:
                buffer_dir = Path(self.config.global_cfg.buffer_dir)
                if buffer_dir.exists():
                    total_mb = sum(f.stat().st_size for f in buffer_dir.rglob("*") if f.is_file()) / (1024*1024)
                    if total_mb > self.config.global_cfg.max_buffer_mb:
                        self.logger.warning(f"Buffer size {total_mb:.1f} MB exceeds limit {self.config.global_cfg.max_buffer_mb} MB")
            except Exception as e:
                self.logger.error(f"Buffer monitor error: {e}")
            await asyncio.sleep(60)

    # ---------- Token refresh for auth/token-based RTSP links ----------

    def parse_refresh_output(self, stdout: str, template: str) -> str:
        """Turn the refresh command's stdout into the new stream URL.

        The command may print banners and usage hints around the URL (qubopy even repeats
        the URL inside vlc/ffplay example lines), so the stream URL is the first line that
        IS an rtsp(s):// URL on its own. If there is none and the camera's rtsp_url has a
        {token} placeholder, the last line is taken as a bare token for that placeholder.
        The result must be a valid rtsp(s):// URL, otherwise the output is rejected.
        """
        lines = [l.strip() for l in stdout.splitlines() if l.strip()]
        if not lines:
            raise RuntimeError("refresh command printed nothing on stdout")
        url_re = r"rtsps?://\S+"
        url = next((l for l in lines if re.fullmatch(url_re, l)), None)
        if url is None and "{token}" in template:
            url = template.replace("{token}", lines[-1])
        if url is None or not re.fullmatch(url_re, url):
            raise RuntimeError("no rtsp(s):// stream URL found in the refresh command output")
        return url

    async def refresh_camera_url(self, cam: CameraConfig):
        """Run token_refresh.command for one camera and swap in the new stream URL."""
        cfg = self.config.token_refresh
        cmd = cfg.command.replace("{camera_id}", cam.id)
        template = self.url_templates.get(cam.id, cam.rtsp_url)
        try:
            proc = await asyncio.create_subprocess_exec(
                "/bin/sh", "-c", cmd,  # Linux-only project
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise RuntimeError(f"refresh command timed out after 60s: {cmd}")
            if proc.returncode != 0:
                raise RuntimeError(
                    f"refresh command exited {proc.returncode}: "
                    f"{stderr.decode(errors='replace').strip()[:200]}"
                )
            new_url = self.parse_refresh_output(stdout.decode(errors="replace"), template)
            cam.rtsp_url = new_url  # in memory only; capture_camera uses it on its next ffmpeg start
            self.logger.info(f"[{cam.id}] Token refreshed — stream URL updated ({redact_url(new_url)})")
        except Exception as e:
            self.logger.warning(f"[{cam.id}] Token refresh failed: {e} — keeping previous URL")

    async def token_refresh_worker(self):
        """Re-run the token command for every camera in token_refresh.camera_ids.
        Runs once at startup, then every interval_minutes."""
        cfg = self.config.token_refresh
        while self.running:
            for cam_id in cfg.camera_ids:
                cam = next((c for c in self.config.cameras if c.id == cam_id), None)
                if cam is None or not cam.enabled:
                    continue
                await self.refresh_camera_url(cam)
            await asyncio.sleep(cfg.interval_minutes * 60)

    async def shutdown(self):
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self.logger.info("Shutting down...")
        self.running = False

        # Stop ffmpeg processes (tolerate already-dead processes on double Ctrl+C)
        for state in self.camera_states.values():
            if state.process:
                try:
                    state.process.terminate()
                    await asyncio.wait_for(state.process.wait(), timeout=5)
                except (ProcessLookupError, asyncio.TimeoutError):
                    try:
                        state.process.kill()
                    except ProcessLookupError:
                        pass
                except Exception:
                    pass

        if self.health_server:
            self.health_server.shutdown()
        try:
            self.db.close()
        except Exception:
            pass

        self.logger.info("Shutdown complete")


# ---------- Entry Point ----------

def check_requirements():
    """Fail fast with clear install instructions if python3/sqlite are missing."""
    if sys.version_info < (3, 9):
        print(f"ERROR: Python 3.9+ is required (found {sys.version.split()[0]}). Install python3:")
        print("  Debian/Ubuntu: sudo apt-get install -y python3")
        print("  Fedora/RHEL:   sudo dnf install -y python3")
        print("  Arch:          sudo pacman -S python")
        sys.exit(1)
    if sqlite3 is None:
        print("ERROR: Python's sqlite3 module is missing — the app keeps its segment")
        print("ledger in a SQLite database (sentinel_db). Install it, e.g.:")
        print("  Debian/Ubuntu: sudo apt-get install -y python3 libsqlite3-0   (add python3-full when using a venv)")
        print("  Fedora/RHEL:   sudo dnf install -y python3 sqlite")
        print("  Arch:          sudo pacman -S python sqlite")
        sys.exit(1)
    if shutil.which("sqlite3") is None:
        print("NOTE: sqlite3 CLI not found — only needed to manually inspect sentinel_db, not required to run.")


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Sentinel")
    parser.add_argument("-c", "--config", default="config/config.yaml", help="Config file path")
    parser.add_argument("--test-rclone", action="store_true", help="Test rclone remotes and exit")
    args = parser.parse_args()

    config_path = Path(args.config)
    # os.stat (not Path.exists): exists() swallows PermissionError and would
    # misleadingly report an unreadable config as "not found".
    try:
        os.stat(config_path)
    except FileNotFoundError:
        print(f"Config not found: {config_path}")
        print("Copy config/config.example.yaml to config/config.yaml and customize")
        sys.exit(1)
    if not os.access(config_path, os.R_OK):
        print(f"Permission denied reading config: {config_path}")
        print("Re-run scripts/install.sh — it chowns /etc/sentinel to the service user (dir 750, config 640)")
        sys.exit(1)

    check_requirements()

    if args.test_rclone:
        test_rclone(config_path)
        return

    try:
        app = Sentinel(str(config_path))
    except ValueError as e:
        print(f"Invalid config: {e}")
        sys.exit(1)

    # Signal handling: set running=False AND cancel worker tasks — capture_camera
    # blocks reading ffmpeg stderr and would otherwise never notice the stop.
    # start()'s finally block then performs the idempotent shutdown.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def signal_handler():
        app.running = False
        for t in app._tasks:
            t.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, signal_handler)
        except NotImplementedError:
            pass  # Windows

    try:
        loop.run_until_complete(app.start())
    except KeyboardInterrupt:
        app.running = False
        for t in app._tasks:
            t.cancel()
        loop.run_until_complete(app.shutdown())
    finally:
        loop.close()


def ensure_remote_dir(remote: str, path: str) -> bool:
    """Ensure remote directory exists; create it if missing. Returns True if accessible."""
    env = rclone_env()
    target = f"{remote}:{path}" if path else f"{remote}:"
    result = subprocess.run(
        ["rclone", "lsf", target],
        capture_output=True, text=True, timeout=30, env=env
    )
    if result.returncode == 0:
        return True
    # Directory may not exist yet — try to create it
    if "directory not found" in result.stderr.lower() or "not found" in result.stderr.lower():
        mkdir_result = subprocess.run(
            ["rclone", "mkdir", target],
            capture_output=True, text=True, timeout=30, env=env
        )
        if mkdir_result.returncode == 0:
            # Verify it's now listable
            verify = subprocess.run(
                ["rclone", "lsf", target],
                capture_output=True, text=True, timeout=30, env=env
            )
            return verify.returncode == 0
    return False


def test_rclone(config_path: Path):
    """Test all configured rclone remotes, auto-creating missing directories"""
    with open(config_path) as f:
        raw = yaml.safe_load(f)

    env = rclone_env()
    print("Testing rclone remotes...")
    all_ok = True
    for key, acc in raw.get("accounts", {}).items():
        remote = acc.get("remote_name")
        path = acc.get("path", "")
        print(f"\n  Testing {key} -> {remote}:{path}")
        try:
            result = subprocess.run(
                ["rclone", "lsf", f"{remote}:{path}"],
                capture_output=True, text=True, timeout=30, env=env
            )
            if result.returncode == 0:
                count = len(result.stdout.strip().split()) if result.stdout.strip() else 0
                print(f"    OK - {count} items")
            elif "directory not found" in result.stderr.lower() or "not found" in result.stderr.lower():
                print(f"    Directory missing, creating: {remote}:{path}")
                if ensure_remote_dir(remote, path):
                    print(f"    OK - created and verified")
                else:
                    print(f"    FAILED - could not create directory")
                    all_ok = False
            else:
                print(f"    FAILED: {result.stderr.strip()[-500:]}")
                all_ok = False
        except subprocess.TimeoutExpired:
            print("    TIMEOUT")
            all_ok = False
        except Exception as e:
            print(f"    ERROR: {e}")
            all_ok = False

    print(f"\n{'All remotes OK' if all_ok else 'Some remotes FAILED'}")
    return all_ok


if __name__ == "__main__":
    main()