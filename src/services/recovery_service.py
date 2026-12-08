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

class RecoveryServiceMixin:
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
                    if ".partial-" in f.name:
                        # Quarantined failed/stalled FFmpeg segments are never recoverable.
                        try:
                            f.unlink()
                        except OSError:
                            self.logger.warning(f"[{cam_id}] Could not remove quarantined partial: {f.name}")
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
