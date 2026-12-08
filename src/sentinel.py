#!/usr/bin/env python3
"""Compatibility imports for legacy callers; the CLI entry point is ``src.main``."""
if __name__ == "__main__":
    raise SystemExit("This module is not an entry point. Run `python -m src.main` instead.")

import asyncio
import json
import logging
import os
import re
import shutil
import signal
try:
    import sqlite3
except ImportError:  # handled with install instructions by check_requirements()
    sqlite3 = None
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse
import yaml

if __package__:
    from .application.sentinel import Sentinel
    from .config.config_models import Config, GlobalConfig, HealthConfig, TokenRefreshConfig
    from .database.segment_db import SegmentDB
    from .infrastructure.rclone import rclone_env, ensure_remote_dir, test_rclone
    from .models import AccountConfig, CameraConfig, CameraState, SegmentInfo, resolve_rtsp_url
    from .monitoring.health_server import HealthHandler
    from .utils.url_utils import redact_url
else:  # Support `python src/sentinel.py` from the repository root.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from src.application.sentinel import Sentinel
    from src.config.config_models import Config, GlobalConfig, HealthConfig, TokenRefreshConfig
    from src.database.segment_db import SegmentDB
    from src.infrastructure.rclone import rclone_env, ensure_remote_dir, test_rclone
    from src.models import AccountConfig, CameraConfig, CameraState, SegmentInfo, resolve_rtsp_url
    from src.monitoring.health_server import HealthHandler
    from src.utils.url_utils import redact_url
