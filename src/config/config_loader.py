from pathlib import Path
import os
from typing import Dict, List
import yaml

from ..models import AccountConfig, CameraConfig
from .config_models import Config, GlobalConfig, HealthConfig, PluginConfig, TokenRefreshConfig

class ConfigLoaderMixin:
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

        for cam in cameras:
            if cam.video_timeout < 0:
                raise ValueError(f"[{cam.id}] video_timeout must be >= 0 (got {cam.video_timeout})")
            if cam.start_delay < 0:
                raise ValueError(f"[{cam.id}] start_delay must be >= 0 (got {cam.start_delay})")
            # Session rotation is only relevant for active cameras. Allow its
            # stale settings to remain in config when a camera is disabled.
            if not cam.enabled:
                continue
            if cam.session_max_seconds:
                if not 30 <= cam.session_max_seconds <= 3600:
                    raise ValueError(
                        f"[{cam.id}] session_max_seconds must be 0 (off) or between 30 and 3600 "
                        f"(got {cam.session_max_seconds})"
                    )
                if not (token_refresh_cfg.enabled and cam.id in token_refresh_cfg.camera_ids):
                    raise ValueError(
                        f"[{cam.id}] session_max_seconds needs token_refresh.enabled=true and "
                        f"the camera listed in token_refresh.camera_ids"
                    )

        # Plugins: user scripts/services that receive each camera's live stream on stdin
        plugins = []
        for p in raw.get("plugins", []) or []:
            p = dict(p)
            p.setdefault("name", f"plugin{len(plugins)}")
            plugins.append(PluginConfig(**p))
        for p in plugins:
            if p.streams not in ("video", "audio", "both"):
                raise ValueError(
                    f"plugins[{p.name}]: streams must be 'video', 'audio' or 'both' "
                    f"(got {p.streams!r})"
                )
            if p.enabled and not p.command:
                raise ValueError(f"plugins[{p.name}]: enabled=true requires a command")
            if p.restart_delay < 0:
                raise ValueError(
                    f"plugins[{p.name}]: restart_delay must be >= 0 (got {p.restart_delay})"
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
            token_refresh=token_refresh_cfg,
            plugins=plugins,
        )
