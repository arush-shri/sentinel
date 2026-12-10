"""Sentinel application composition; executable startup is handled by ``src.main``."""
if __name__ == "__main__":
    raise SystemExit("This module is not an entry point. Run `python -m src.main` instead.")

import asyncio
import logging
import subprocess
import threading
from http.server import HTTPServer
from pathlib import Path
from typing import Dict, List, Optional

from ..config.config_loader import ConfigLoaderMixin
from ..config.config_models import Config
from ..database.segment_db import SegmentDB
from ..infrastructure.process_manager import terminate_process
from ..infrastructure.rclone import rclone_env
from ..models import CameraState
from ..monitoring.health_server import HealthHandler
from ..monitoring.metrics import BufferMonitorMixin
from ..services.capture_service import CaptureServiceMixin
from ..services.cleanup_service import CleanupServiceMixin
from ..services.plugin_service import PluginServiceMixin
from ..services.quota_service import QuotaServiceMixin
from ..services.recovery_service import RecoveryServiceMixin
from ..services.token_refresh_service import TokenRefreshServiceMixin
from ..services.upload_service import UploadServiceMixin
from ..utils.logging_config import configure_logging

class Sentinel(
    ConfigLoaderMixin,
    CaptureServiceMixin,
    RecoveryServiceMixin,
    UploadServiceMixin,
    CleanupServiceMixin,
    QuotaServiceMixin,
    PluginServiceMixin,
    TokenRefreshServiceMixin,
    BufferMonitorMixin,
):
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
    def setup_logging(self) -> logging.Logger:
        return configure_logging(self.config.global_cfg.log_level)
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

        # Feed each enabled plugin the live stream of every camera
        for plugin in self.config.plugins:
            if not plugin.enabled:
                continue
            for cam_id in self.camera_states:
                tasks.append(asyncio.create_task(self.plugin_feeder(plugin, cam_id)))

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
    async def shutdown(self):
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self.logger.info("Shutting down...")
        self.running = False

        # Stop ffmpeg processes (tolerate already-dead processes on double Ctrl+C)
        for state in self.camera_states.values():
            if state.process:
                await terminate_process(state.process)

        if self.health_server:
            self.health_server.shutdown()
        try:
            self.db.close()
        except Exception:
            pass

        self.logger.info("Shutdown complete")
