"""FFmpeg command construction and stream diagnostics for camera capture."""

import re


def has_missing_video_pixel_format(line: str) -> bool:
    """Detect cloud-relay placeholder video tracks that FFmpeg cannot decode."""
    return bool(re.search(r"\bVideo:\s*[^,]+,\s*none(?:,|\s)", line, re.IGNORECASE))


def build_capture_command(camera, rtsp_url, segment_pattern, segment_duration):
    """Build the capture argv using the application's established option order."""
    return [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel", "info",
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
