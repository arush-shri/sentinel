"""FFmpeg command construction and stream diagnostics for camera capture."""

import re


def has_missing_video_pixel_format(line: str) -> bool:
    """Detect cloud-relay placeholder video tracks that FFmpeg cannot decode."""
    return bool(re.search(r"\bVideo:\s*[^,]+,\s*none(?:,|\s)", line, re.IGNORECASE))


# FFmpeg lines that repeat for every packet once source timestamps are broken. Logging each one
# produced thousands of lines per minute, so the capture loop rate-limits them.
NOISY_LINE_RE = re.compile(
    r"Non-monotonic DTS|invalid dropping|Application provided invalid", re.IGNORECASE
)
_DTS_JUMP_RE = re.compile(r"Non-monotonic DTS;\s*previous:\s*(\d+),\s*current:\s*(\d+)", re.IGNORECASE)
DTS_JUMP_TICKS = 450_000  # 5 s on a 90 kHz clock


def is_noisy_line(line: str) -> bool:
    return bool(NOISY_LINE_RE.search(line))


def large_dts_jump(line: str, min_ticks: int = DTS_JUMP_TICKS) -> bool:
    """True for a 'Non-monotonic DTS' warning whose timestamp went BACK by >= ~5 s.

    Small backward steps (a few ms) are harmless B-frame/AAC rounding seen on every camera.
    A multi-second jump means the source timeline was reset or wrapped (cloud relay session
    renewal) - FFmpeg then clamps every following packet to previous+1 and the recording is
    garbage until the process is restarted.
    """
    m = _DTS_JUMP_RE.search(line)
    return bool(m) and int(m.group(1)) - int(m.group(2)) >= min_ticks


def build_capture_command(camera, rtsp_url, segment_pattern, segment_duration):
    """Build the capture argv using the application's established option order."""
    return [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel", "info",
        "-nostats",
        "-progress", "pipe:1",
        "-stats_period", "5",
        *camera.ffmpeg_input_opts.split(),
        "-i", rtsp_url,
        "-map", "0:v:0",
        "-map", "0:a:0?",
        *camera.ffmpeg_output_opts.split(),
        "-c:v", "copy",
        *(["-c:a", "aac"] if camera.audio else ["-an"]),
        "-segment_time",
        str(segment_duration),
        str(segment_pattern),
    ]


def build_plugin_stream_command(camera, rtsp_url, streams="both"):
    """Build an ffmpeg argv that pipes the camera's live stream (MPEG-TS) to stdout.

    Used by plugin feeders: the plugin process receives this stream on its stdin.
    `streams` selects which tracks are fed: "video" | "audio" | "both".
    Video is stream-copied; audio is re-encoded to AAC (MPEG-TS friendly).
    """
    if streams == "video":
        maps = ["-map", "0:v:0", "-an"]
        codecs = ["-c:v", "copy"]
    elif streams == "audio":
        maps = ["-map", "0:a:0", "-vn"]
        codecs = ["-c:a", "aac"]
    else:  # both
        maps = ["-map", "0:v:0", "-map", "0:a:0?"]
        codecs = ["-c:v", "copy", "-c:a", "aac"]
    return [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel", "error",
        "-nostats",
        *camera.ffmpeg_input_opts.split(),
        "-i", rtsp_url,
        *maps,
        *codecs,
        "-flush_packets", "1",
        "-f", "mpegts",
        "pipe:1",
    ]
