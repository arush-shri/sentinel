#!/usr/bin/env python3
"""
LIVE end-to-end check of token_refresh on the real server (real command, real stream).

  sudo systemctl stop sentinel          # RTSPS cloud sessions are single-consumer!
  /home/home/qubo-env/bin/python scripts/test_token_refresh_live.py -c /etc/sentinel/config.yaml
  sudo systemctl start sentinel

Per camera in token_refresh.camera_ids:
  1. run the configured token_refresh.command like Sentinel does (/bin/sh -c, 60s timeout)
  2. parse its output with Sentinel's own parse_refresh_output()
  3. check the result is a usable rtsp(s):// URL (printed redacted)
  4. ffmpeg-record N seconds (-c copy -> mp4) and verify a non-empty file
  5. run a second refresh and report whether the URL changed (informational)

Nothing is written to config.yaml or data/refreshed_urls.json.
Exit code 0 = all cameras OK, 1 = something failed.
"""
import argparse
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import sentinel as S  # noqa: E402


def run_command(cmd: str):
    t = time.time()
    p = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, timeout=60)
    return p, time.time() - t


def record(url: str, cam, seconds: int):
    import json

    temp_dir = Path(tempfile.mkdtemp(prefix="sentinel_live_"))
    out = temp_dir / "probe.mkv"

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "info",
        "-nostdin",
        "-y",
        *cam.ffmpeg_input_opts.split(),
        "-i", url,
        "-t", str(seconds),
        "-map", "0:v:0?",
        "-map", "0:a:0?",
        "-c", "copy",
        "-f", "matroska",
        str(out),
    ]

    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=seconds + 40,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        return False, 0, "", S.redact_url(stderr[-12000:])

    size = out.stat().st_size if out.exists() else 0
    probe = ""
    has_video = False

    if size > 0 and shutil.which("ffprobe"):
        q = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-count_packets",
                "-show_entries",
                "stream=index,codec_name,codec_type,width,height,nb_read_packets",
                "-of", "json",
                str(out),
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )

        try:
            data = json.loads(q.stdout or "{}")
            streams = data.get("streams", [])
            # A video *track* is not enough: the cloud relay advertises one even
            # when it delivers no frames. Require real video packets.
            has_video = any(
                stream.get("codec_type") == "video"
                and int(stream.get("nb_read_packets") or 0) > 0
                for stream in streams
            )
            probe = json.dumps(streams, indent=2)
        except json.JSONDecodeError:
            probe = q.stdout or q.stderr

    ok = p.returncode == 0 and size > 0 and has_video

    # Keep the complete diagnostic output, but redact any stream credentials.
    diagnostics = S.redact_url(p.stderr[-12000:])

    print(f"  Diagnostic recording: {out}")
    print(f"  FFmpeg exit code: {p.returncode}")
    print(f"  Video packets detected: {has_video}")

    return ok, size, probe, diagnostics


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default="/etc/sentinel/config.yaml")
    ap.add_argument("-s", "--seconds", type=int, default=10, help="seconds to record per camera (default 10)")
    ap.add_argument("--no-record", action="store_true", help="only test command + parse, skip ffmpeg")
    args = ap.parse_args()

    try:  # Sentinel's own loader/validator, so config problems look exactly like at startup
        app = S.Sentinel(args.config)
    except Exception as e:
        print(f"FAIL  config: {e}")
        return 1
    cfg = app.config.token_refresh
    if not cfg.enabled:
        print("token_refresh.enabled is false in this config - nothing to test")
        return 1
    print(f"Config OK: interval={cfg.interval_minutes}min cameras={cfg.camera_ids}")
    print(f"Command  : {cfg.command}\n")

    failures = 0
    for cam_id in cfg.camera_ids:
        cam = next(c for c in app.config.cameras if c.id == cam_id)
        template = app.url_templates[cam_id]
        print(f"=== {cam_id} ({cam.name}) ===")
        cmd = cfg.command.replace("{camera_id}", cam_id)

        try:
            p, secs = run_command(cmd)
        except subprocess.TimeoutExpired:
            print("FAIL  command timed out after 60s (Sentinel would give up too)")
            failures += 1
            continue
        n = len([l for l in p.stdout.splitlines() if l.strip()])
        print(f"  command exit={p.returncode} in {secs:.1f}s, non-empty stdout lines={n}")
        if p.returncode != 0:
            print(f"FAIL  non-zero exit. stderr: {S.redact_url(p.stderr.strip()[:300])}")
            failures += 1
            continue
        try:
            url = app.parse_refresh_output(p.stdout, template)
        except RuntimeError as e:
            print(f"FAIL  parse: {S.redact_url(str(e))}")
            failures += 1
            continue
        if not url.startswith(("rtsp://", "rtsps://")) or "{token}" in url:
            print(f"FAIL  result is not a usable URL: {S.redact_url(url)}")
            failures += 1
            continue
        print(f"  OK    parsed URL: {S.redact_url(url)}")

        if not args.no_record:
            delay = getattr(cam, "start_delay", 0)
            if delay:
                print(f"  waiting {delay}s (start_delay) for the camera to publish video ...")
                time.sleep(delay)
            print(f"  recording {args.seconds}s with ffmpeg ...")
            ok, size, probe, tail = record(url, cam, args.seconds)
            if ok:
                print(f"  OK    recorded {size/1024:.0f} KiB  streams: {probe or 'n/a'}")
            else:
                print(f"FAIL  ffmpeg could not record (size={size}). stderr tail:\n{tail}")
                failures += 1
                continue

        try:  # second refresh: still works? token rotated?
            p2, _ = run_command(cmd)
            if p2.returncode != 0:
                print(f"WARN  second refresh failed (exit {p2.returncode})")
            else:
                url2 = app.parse_refresh_output(p2.stdout, template)
                print(f"  INFO  second refresh returned a {'DIFFERENT' if url2 != url else 'SAME'} url")
        except Exception as e:
            print(f"WARN  second refresh error: {S.redact_url(str(e))}")
        print()

    print("RESULT:", "ALL OK" if failures == 0 else f"{failures} camera(s) FAILED")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())