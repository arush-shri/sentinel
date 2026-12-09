from dataclasses import dataclass
import re
from typing import Optional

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
    # Cloud relays cut the live video after ~3 minutes (cam5: ~2,980 frames at 16.6 fps).
    # When > 0, a fresh stream session is requested (token refresh) and FFmpeg is switched
    # to it after this many seconds - BEFORE the relay cuts the video. Needs the camera in
    # token_refresh.camera_ids. 0 = disabled. Recommended for cloud cameras: 150.
    session_max_seconds: int = 0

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
