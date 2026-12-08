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

class BufferMonitorMixin:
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
