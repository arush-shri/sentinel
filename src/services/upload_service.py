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

from ..models import AccountConfig, CameraConfig, CameraState, SegmentInfo, resolve_rtsp_url
from ..utils.url_utils import redact_url
import asyncio

class UploadServiceMixin:
    async def upload_worker(self):
        """Single upload worker processes queue sequentially per account to avoid rate limits"""
        account_queues: Dict[str, asyncio.Queue] = defaultdict(asyncio.Queue)
        account_workers = {}

        # Route segments to per-account queues
        async def route_segments():
            while self.running:
                for cam_id, state in self.camera_states.items():
                    while state.segments_pending:
                        seg = state.segments_pending.pop(0)
                        await account_queues[seg.account_key].put(seg)
                await asyncio.sleep(1)

        # Start per-account upload workers
        for acc_key in self.config.accounts:
            account_workers[acc_key] = asyncio.create_task(
                self.upload_worker_for_account(acc_key, account_queues[acc_key])
            )

        await asyncio.gather(route_segments(), *account_workers.values())
    async def upload_worker_for_account(self, account_key: str, queue: asyncio.Queue):
        account = self.config.accounts[account_key]
        self.logger.info(f"[upload:{account_key}] Worker started")

        while self.running:
            try:
                seg = await asyncio.wait_for(queue.get(), timeout=5)
            except asyncio.TimeoutError:
                continue  # re-check self.running so shutdown isn't blocked
            # Quota management: if the account is at/over its usage threshold, delete
            # ONE oldest uploaded cloud file (from the DB) first — 1 delete per 1 upload
            await self.enforce_quota(account_key)
            # Safety net: never upload a file whose size is still changing
            if not await self.wait_file_stable(seg.path):
                self.logger.warning(f"[{seg.camera_id}] Segment vanished before upload: {seg.path.name}")
                queue.task_done()
                continue
            try:
                await self.upload_segment(seg, account)
                seg.uploaded = True
                seg.upload_time = time.time()
                self.db.mark_uploaded(seg.camera_id, seg)  # status = CLOUD
                state = self.camera_states[seg.camera_id]
                state.segments_uploaded += 1
                state.total_bytes_uploaded += seg.size_bytes
                self.logger.info(f"[{seg.camera_id}] Uploaded: {seg.path.name} -> {account.remote_name}:{account.path}")
                # Cloud copy is verified — delete the local segment immediately
                try:
                    seg.path.unlink()
                    self.logger.debug(f"[{seg.camera_id}] Deleted local segment after upload: {seg.path.name}")
                except OSError as e:
                    self.logger.warning(f"[{seg.camera_id}] Uploaded but local delete failed for {seg.path.name}: {e} — cleanup will retry")
                    state.segments_to_delete.append(seg)
            except Exception as e:
                self.logger.error(f"[{seg.camera_id}] Upload failed: {seg.path.name}: {e}")
                state = self.camera_states[seg.camera_id]
                state.segments_failed += 1
                self.db.mark_failed(seg.camera_id, seg, str(e))
                # Re-queue with backoff
                await asyncio.sleep(30)
                await queue.put(seg)
            finally:
                queue.task_done()
    async def upload_segment(self, seg: SegmentInfo, account: AccountConfig):
        remote_path = f"{account.remote_name}:{account.path}/{seg.path.name}"

        cmd = ["rclone", "copyto", "--progress"]
        if account.bwlimit:
            cmd.extend(["--bwlimit", account.bwlimit])
        if self.config.global_cfg.verify_uploads:
            cmd.append("--checksum")
        cmd.extend([str(seg.path), remote_path])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.rclone_env,
        )
        stdout, stderr = await proc.communicate()

        if proc.returncode != 0:
            err = stderr.decode()
            # Self-heal: if remote directory was deleted, recreate and retry once
            if "directory not found" in err.lower() or "not found" in err.lower():
                self.logger.warning(f"Remote dir missing for {account.remote_name}:{account.path}, recreating...")
                subprocess.run(
                    ["rclone", "mkdir", f"{account.remote_name}:{account.path}"],
                    capture_output=True, text=True, timeout=30, env=self.rclone_env
                )
                retry = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=self.rclone_env,
                )
                stdout, stderr = await retry.communicate()
                if retry.returncode != 0:
                    raise RuntimeError(f"rclone retry failed: {stderr.decode()}")
            else:
                raise RuntimeError(f"rclone failed: {err}")

        # Verify file exists on remote
        if self.config.global_cfg.verify_uploads:
            await self.verify_remote(seg.path.name, account)
    async def verify_remote(self, filename: str, account: AccountConfig):
        cmd = ["rclone", "lsf", f"{account.remote_name}:{account.path}", "--include", filename]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.rclone_env,
        )
        stdout, _ = await proc.communicate()
        if filename not in stdout.decode():
            raise RuntimeError(f"Verification failed: {filename} not found on remote")
