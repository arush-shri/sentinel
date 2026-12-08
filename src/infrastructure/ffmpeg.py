"""FFmpeg command construction for camera capture."""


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
        *( ["-c:a", "aac"] if camera.audio else ["-an"] ),
        "-segment_time",
        str(segment_duration),
        str(segment_pattern),
    ]
