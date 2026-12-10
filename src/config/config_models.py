from dataclasses import dataclass, field
from typing import Dict, List
from ..models.account import AccountConfig
from ..models.camera import CameraConfig

@dataclass
class GlobalConfig:
    segment_duration: int = 60  # seconds; allowed range 30-3600 (validated in load_config)
    buffer_dir: str = "./data/buffer"  # project-local, no root needed
    max_buffer_mb: int = 500  # local buffer alert threshold in MB; allowed range 100-1048576
    verify_uploads: bool = True
    log_level: str = "info"
    cloud_quota_percent: int = 90  # when a cloud account is >= this % full, ONE oldest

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
class PluginConfig:
    name: str = "plugin"
    # Command (run via /bin/sh -c) whose stdin receives the camera's live stream.
    # {camera_id} is replaced with the camera id.
    command: str = ""
    streams: str = "both"  # which tracks to feed the plugin: video | audio | both
    enabled: bool = True
    restart_delay: int = 5  # seconds to wait before restarting plugin+stream after it ends

@dataclass
class Config:
    global_cfg: GlobalConfig
    accounts: Dict[str, AccountConfig]
    cameras: List[CameraConfig]
    health: HealthConfig
    token_refresh: TokenRefreshConfig
    plugins: List[PluginConfig] = field(default_factory=list)
