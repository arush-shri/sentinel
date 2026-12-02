#!/usr/bin/env python3
"""
Test script to verify RTSP capture and segment generation works.
Run before full install to validate camera connectivity.
"""

import subprocess
import sys
import time
from pathlib import Path

def test_rtsp(rtsp_url: str, duration: int = 10):
    """Test RTSP stream with ffmpeg for N seconds"""
    print(f"Testing RTSP: {rtsp_url}")
    print(f"Duration: {duration}s")

    cmd = [
        "ffmpeg",
        "-rtsp_transport", "tcp",
        "-timeout", "10000000",  # microseconds
        "-i", rtsp_url,
        "-t", str(duration),
        "-c", "copy",
        "-f", "null",
        "-"
    ]

    print(f"Command: {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=duration + 10)

    if result.returncode == 0:
        print("✓ RTSP stream works")
        return True
    else:
        print(f"✗ RTSP test failed (code {result.returncode})")
        print(f"stderr: {result.stderr[-2000:]}")
        return False

def test_segment(rtsp_url: str, output_dir: str, segment_time: int = 10):
    """Test segment generation"""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    pattern = output_dir / "test_%Y%m%d_%H%M%S.mp4"

    cmd = [
        "ffmpeg",
        "-rtsp_transport", "tcp",
        "-timeout", "10000000",  # microseconds
        "-i", rtsp_url,
        "-c", "copy",
        "-f", "segment",
        "-segment_time", str(segment_time),
        "-reset_timestamps", "1",
        "-strftime", "1",
        str(pattern),
    ]

    print(f"Generating test segments in {output_dir} for {segment_time*2}s...")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    time.sleep(segment_time * 2 + 2)
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()

    segments = list(output_dir.glob("test_*.mp4"))
    print(f"Generated {len(segments)} segments:")
    for s in segments:
        size_mb = s.stat().st_size / (1024*1024)
        print(f"  {s.name} ({size_mb:.1f} MB)")

    # Cleanup
    for s in segments:
        s.unlink()
    output_dir.rmdir()

    return len(segments) > 0

def test_rclone(remote: str, path: str):
    """Test rclone connectivity"""
    print(f"Testing rclone: {remote}:{path}")
    result = subprocess.run(
        ["rclone", "lsf", f"{remote}:{path}"],
        capture_output=True, text=True, timeout=30
    )
    if result.returncode == 0:
        count = len(result.stdout.strip().split()) if result.stdout.strip() else 0
        print(f"✓ rclone works ({count} items in {path})")
        return True
    else:
        print(f"✗ rclone failed: {result.stderr}")
        return False

def main():
    if len(sys.argv) < 2:
        print("Usage:")
        print("  python test_capture.py rtsp <rtsp_url> [duration]")
        print("  python test_capture.py segment <rtsp_url> <output_dir> [segment_time]")
        print("  python test_capture.py rclone <remote_name> <path>")
        sys.exit(1)

    cmd = sys.argv[1]

    if cmd == "rtsp":
        url = sys.argv[2]
        duration = int(sys.argv[3]) if len(sys.argv) > 3 else 10
        test_rtsp(url, duration)

    elif cmd == "segment":
        url = sys.argv[2]
        out_dir = sys.argv[3]
        seg_time = int(sys.argv[4]) if len(sys.argv) > 4 else 10
        test_segment(url, out_dir, seg_time)

    elif cmd == "rclone":
        remote = sys.argv[2]
        path = sys.argv[3]
        test_rclone(remote, path)

    else:
        print(f"Unknown command: {cmd}")
        sys.exit(1)


if __name__ == "__main__":
    main()