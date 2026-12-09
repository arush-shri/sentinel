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

from ..infrastructure.ffmpeg import (
    build_capture_command,
    has_missing_video_pixel_format,
    is_noisy_line,
    large_dts_jump,
)
from ..infrastructure.process_manager import stop_process_gracefully
from ..infrastructure.file_manager import wait_file_stable as wait_until_file_stable
from ..models import AccountConfig, CameraConfig, CameraState, SegmentInfo, resolve_rtsp_url
from ..utils.url_utils import redact_url

class CaptureServiceMixin:
    # Wait between attempts when a planned session refresh returns no new URL.
    SESSION_REFRESH_RETRY_SECONDS = 15

    async def capture_camera(self, cam_id: str):
        state = self.camera_states[cam_id]
        cam = state.config
        account = self.config.accounts[cam.account]

        buffer_dir = Path(self.config.global_cfg.buffer_dir) / cam_id
        buffer_dir.mkdir(parents=True, exist_ok=True)

        segment_pattern = buffer_dir / cam.segment_pattern

        waiting_logged = False
        last_started_url: Optional[str] = None

        while self.running:
            rtsp_url = resolve_rtsp_url(cam)

            # Wait until the first token refresh provides a real URL.
            if "{token}" in rtsp_url:
                if not waiting_logged:
                    self.logger.warning(
                        f"[{cam_id}] Waiting for the first token refresh"
                    )
                    waiting_logged = True

                await asyncio.sleep(2)
                continue

            waiting_logged = False

            # Fresh cloud session: give the camera time to start publishing video.
            if cam.start_delay > 0 and rtsp_url != last_started_url:
                self.logger.info(
                    f"[{cam_id}] New stream URL - waiting {cam.start_delay}s "
                    "for the camera to start publishing video"
                )
                await asyncio.sleep(cam.start_delay)
                if not self.running:
                    break
                rtsp_url = resolve_rtsp_url(cam)  # a refresh may have landed meanwhile
            last_started_url = rtsp_url

            self.logger.info(
                f"[{cam_id}] Recording {cam.stream} stream: "
                f"{redact_url(rtsp_url)}"
            )

            cmd = build_capture_command(
                cam,
                rtsp_url,
                segment_pattern,
                self.config.global_cfg.segment_duration,
            )

            self.logger.info(
                f"[{cam_id}] Starting FFmpeg capture"
            )

            open_segment: Optional[Path] = None
            open_segment_frame_start = 0
            stderr_tail: List[str] = []

            process = None
            started_at = time.monotonic()
            progress = {
                "frames": 0,
                "changed": started_at,
                "stalled": False,   # video stopped / timeline broke -> keep segment, new session
                "rotate": False,    # planned switch to a fresh session (no data lost)
            }
            noisy = {"suppressed": 0, "last": 0.0}
            restart_delay = 5
            helper_tasks: List[asyncio.Task] = []

            try:
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,  # -progress pipe:1
                    stderr=asyncio.subprocess.PIPE,
                )

                state.process = process

                async def read_progress():
                    async for raw in process.stdout:
                        m = re.match(r"frame=(\d+)", raw.decode(errors="replace").strip())
                        if m and int(m.group(1)) != progress["frames"]:
                            progress["frames"] = int(m.group(1))
                            progress["changed"] = time.monotonic()

                async def video_watchdog():
                    while process.returncode is None:
                        try:  # wakes immediately when FFmpeg exits, else checks every 5s
                            await asyncio.wait_for(asyncio.shield(process.wait()), 5)
                            return
                        except asyncio.TimeoutError:
                            pass
                        idle = time.monotonic() - progress["changed"]
                        if cam.video_timeout > 0 and idle > cam.video_timeout:
                            self.logger.error(
                                f"[{cam_id}] No video frames for {int(idle)}s "
                                f"(frames written so far: {progress['frames']}) - "
                                "restarting FFmpeg"
                            )
                            progress["stalled"] = True
                            await stop_process_gracefully(process)
                            return

                async def session_rotator():
                    """Switch to a fresh cloud session BEFORE the relay cuts the video."""
                    limit = cam.session_max_seconds
                    if limit <= 0:
                        return

                    async def ended(timeout: float) -> bool:
                        try:
                            await asyncio.wait_for(asyncio.shield(process.wait()), timeout)
                            return True
                        except asyncio.TimeoutError:
                            return False

                    if await ended(limit):
                        return
                    while True:
                        before = cam.rtsp_url
                        self.logger.info(
                            f"[{cam_id}] Session is {limit}s old - requesting a fresh stream "
                            "session before the relay cuts the video"
                        )
                        await self.refresh_camera_url(cam)
                        if cam.rtsp_url != before:
                            break
                        self.logger.warning(
                            f"[{cam_id}] Session rotation: refresh gave no new URL, retrying in "
                            f"{self.SESSION_REFRESH_RETRY_SECONDS}s"
                        )
                        if await ended(self.SESSION_REFRESH_RETRY_SECONDS):
                            return
                    if cam.start_delay > 0 and await ended(cam.start_delay):
                        return
                    progress["rotate"] = True
                    self.logger.info(f"[{cam_id}] Switching recording to the new session")
                    await stop_process_gracefully(process)

                helper_tasks = [
                    asyncio.create_task(read_progress()),
                    asyncio.create_task(video_watchdog()),
                    asyncio.create_task(session_rotator()),
                ]

                async for raw_line in process.stderr:
                    line = raw_line.decode(
                        errors="replace"
                    ).strip()

                    if not line:
                        continue

                    stderr_tail.append(line)

                    if len(stderr_tail) > 50:
                        stderr_tail.pop(0)

                    if has_missing_video_pixel_format(line):
                        self.logger.warning(
                            f"[{cam_id}] FFmpeg received a video track with no pixel format; "
                            "stopping the cloud-relay placeholder stream"
                        )
                        progress["stalled"] = True
                        if process.returncode is None:
                            process.terminate()

                    # Source timeline reset/wrap (relay session renewal): FFmpeg would clamp
                    # every following packet to previous+1, so start a clean session instead.
                    if (
                        not progress["stalled"]
                        and not progress["rotate"]
                        and large_dts_jump(line)
                        and time.monotonic() - started_at >= 15
                    ):
                        self.logger.warning(
                            f"[{cam_id}] Source timestamps jumped backwards by several seconds "
                            "(stream timeline reset) - restarting FFmpeg with a new session"
                        )
                        progress["stalled"] = True
                        helper_tasks.append(
                            asyncio.create_task(stop_process_gracefully(process))
                        )

                    # FFmpeg opens a new segment after closing the previous one.
                    match = re.search(
                        r"Opening '(.+?)' for writing",
                        line
                    )

                    if match:
                        seg_path = Path(match.group(1))

                        if open_segment != seg_path:
                            if open_segment is not None:
                                await self.on_segment_created(
                                    cam_id,
                                    open_segment,
                                    account,
                                )

                            open_segment = seg_path
                            open_segment_frame_start = progress["frames"]

                    # Broken source timestamps repeat the same warning for every packet:
                    # log one line, then a summary at most every 30 s.
                    if is_noisy_line(line):
                        now = time.monotonic()
                        if now - noisy["last"] >= 30:
                            extra = noisy["suppressed"]
                            noisy["suppressed"] = 0
                            noisy["last"] = now
                            log = (
                                self.logger.debug
                                if "dts" in line.lower()
                                else self.logger.info
                            )
                            log(
                                f"[{cam_id}] FFmpeg: {redact_url(line)}"
                                + (f"  (+{extra} similar lines suppressed)" if extra else "")
                            )
                        else:
                            noisy["suppressed"] += 1
                        continue

                    # Log stream detection and FFmpeg errors.
                    if (
                        "Input #0" in line
                        or "Stream #" in line
                        or "Error" in line
                        or "error" in line
                        or "Output #" in line
                        or re.search(
                            r"(?i)warn|missed|non-monoton|unspecified|max delay"
                            r"|keyframe|corrupt|invalid|no frame|decode",
                            line,
                        )
                    ):
                        self.logger.info(
                            f"[{cam_id}] FFmpeg: {redact_url(line)}"
                        )

                return_code = await process.wait()
                for t in helper_tasks:
                    t.cancel()

                if progress["rotate"]:
                    # Planned switch: FFmpeg stopped cleanly, the segment is complete.
                    if open_segment is not None:
                        await self.on_segment_created(cam_id, open_segment, account)
                    last_started_url = resolve_rtsp_url(cam)  # delay already served
                    restart_delay = 0
                elif progress["stalled"]:
                    # FFmpeg has exited, so its MP4 trailer is closed. Keep the
                    # segment if video frames were written to this segment before
                    # the stall; only discard an empty placeholder/stub segment.
                    if open_segment is not None:
                        await self.finalize_stalled_segment(
                            cam_id,
                            open_segment,
                            account,
                            progress["frames"],
                            open_segment_frame_start,
                        )
                    # Get a brand-new cloud session; start_delay applies on restart.
                    if cam_id in self.config.token_refresh.camera_ids:
                        await self.refresh_camera_url(cam)
                elif return_code == 0:
                    # FFmpeg exited cleanly, so the final segment can be queued.
                    if open_segment is not None:
                        await self.on_segment_created(
                            cam_id,
                            open_segment,
                            account,
                        )

                    if self.running:
                        self.logger.warning(
                            f"[{cam_id}] FFmpeg exited normally. "
                            "Restarting in 5 seconds."
                        )

                else:
                    # Do not upload the final segment after an abnormal exit.
                    self.logger.error(
                        f"[{cam_id}] FFmpeg exited with code "
                        f"{return_code}. Final segment was not queued."
                    )

                    if stderr_tail:
                        self.logger.error(
                            f"[{cam_id}] FFmpeg diagnostics:\n"
                            + "\n".join(stderr_tail[-20:])
                        )

                if self.running and restart_delay:
                    await asyncio.sleep(restart_delay)

            except asyncio.CancelledError:
                # Shutdown handles termination of the active FFmpeg process.
                raise

            except Exception as exc:
                self.logger.exception(
                    f"[{cam_id}] Capture error: {exc}"
                )

                # Stop an FFmpeg process if an exception occurred while it
                # was still running.
                if process is not None and process.returncode is None:
                    try:
                        process.terminate()
                        await asyncio.wait_for(
                            process.wait(),
                            timeout=5,
                        )
                    except asyncio.TimeoutError:
                        process.kill()
                        await process.wait()
                    except ProcessLookupError:
                        pass

                if self.running:
                    await asyncio.sleep(10)

            finally:
                for t in helper_tasks:
                    t.cancel()
                if state.process is process and (
                    process is None or process.returncode is not None
                ):
                    state.process = None
    async def on_segment_created(self, cam_id: str, seg_path: Path, account: AccountConfig):
        state = self.camera_states[cam_id]
        if not seg_path.exists():
            return

        # Wait a moment for file to be fully written
        await asyncio.sleep(0.5)

        size = seg_path.stat().st_size
        # A failed mp4 header write leaves a near-empty corrupt file — never upload those
        if size < 1024:
            self.logger.warning(f"[{cam_id}] Segment too small ({size} B), likely corrupt — skipping: {seg_path.name}")
            try:
                seg_path.unlink()
            except OSError:
                pass
            return
        seg_info = SegmentInfo(
            path=seg_path,
            camera_id=cam_id,
            account_key=account.key,
            start_time=time.time(),
            size_bytes=size,
        )
        state.segments_pending.append(seg_info)
        self.db.insert_local(cam_id, seg_info)  # status = LOCAL
        state.last_heartbeat = time.time()
        self.logger.debug(f"[{cam_id}] Segment ready: {seg_path.name} ({size/1024:.1f} KB)")
    async def finalize_stalled_segment(
        self,
        cam_id: str,
        seg_path: Path,
        account: AccountConfig,
        frames_written: int,
        frames_at_segment_start: int,
    ) -> None:
        """Queue a closed stalled segment when it contains captured video frames."""
        segment_frames = max(0, frames_written - frames_at_segment_start)
        if segment_frames > 0:
            self.logger.warning(
                f"[{cam_id}] Keeping stalled segment {seg_path.name} with "
                f"{segment_frames} video frames captured before the stream stalled"
            )
            await self.on_segment_created(cam_id, seg_path, account)
        else:
            self.discard_partial_segment(cam_id, seg_path, frames_written)

    def discard_partial_segment(self, cam_id: str, seg_path: Path, frames_written: int) -> None:
        """Remove an active FFmpeg segment that contains no video frames."""
        if not seg_path.exists():
            return
        try:
            size_bytes = seg_path.stat().st_size
            seg_path.unlink()
            self.logger.warning(
                f"[{cam_id}] Discarded incomplete segment {seg_path.name} "
                f"({size_bytes} bytes; {frames_written} frames before video stalled)"
            )
        except OSError as exc:
            # Quarantine rather than letting startup recovery upload a known-bad clip.
            quarantine = seg_path.with_name(
                f"{seg_path.name}.partial-{int(time.time())}"
            )
            try:
                seg_path.rename(quarantine)
                self.logger.error(
                    f"[{cam_id}] Could not delete incomplete segment {seg_path.name}; "
                    f"quarantined as {quarantine.name}: {exc}"
                )
            except OSError as rename_exc:
                self.logger.error(
                    f"[{cam_id}] Could not remove or quarantine incomplete segment "
                    f"{seg_path.name}: {rename_exc}"
                )

    async def wait_file_stable(self, path: Path, interval: float = 1.0, max_checks: int = 5) -> bool:
        return await wait_until_file_stable(path, interval, max_checks)
