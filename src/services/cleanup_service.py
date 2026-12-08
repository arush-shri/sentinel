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

class CleanupServiceMixin:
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
