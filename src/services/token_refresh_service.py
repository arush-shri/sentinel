import asyncio
import json
import logging
import os
import re
import subprocess
import time
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

from ..models import AccountConfig, CameraConfig, CameraState, SegmentInfo, resolve_rtsp_url
from ..utils.url_utils import redact_url
import asyncio

class TokenRefreshServiceMixin:
    def parse_refresh_output(self, stdout: str, template: str) -> str:
        """Turn the refresh command's stdout into the new stream URL.

        The command may print banners and usage hints around the URL (a vendor CLI even
        repeats the URL inside player example lines), so the stream URL is the first line that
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
