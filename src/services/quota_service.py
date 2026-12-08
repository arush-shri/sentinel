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

class QuotaServiceMixin:
    QUOTA_CACHE_TTL = 60
    async def account_usage_percent(self, account: AccountConfig) -> Optional[float]:
        """Cloud account usage in percent via `rclone about --json` on the remote root.
        Returns None when the backend doesn't report a finite quota (quota enforcement
        is then skipped for that account)."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "rclone", "about", "--json", f"{account.remote_name}:",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=self.rclone_env,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                self.logger.debug(
                    f"[{account.key}] rclone about failed (quota enforcement off): "
                    f"{stderr.decode(errors='replace').strip()[:200]}"
                )
                return None
            info = json.loads(stdout.decode(errors="replace"))
            total = info.get("total") or 0
            used = info.get("used") or 0
            if total <= 0:
                return None  # unlimited or unknown quota
            return used * 100.0 / total
        except Exception as e:
            self.logger.debug(f"[{account.key}] could not read cloud quota: {e}")
            return None
    async def enforce_quota(self, account_key: str):
        """Serialize per account: the upload worker and the cleanup worker can
        trigger this concurrently; without a lock both pick the same oldest DB
        row and one of the two deletes fails with 'doesn't exist'."""
        lock = self._quota_locks.get(account_key)
        if lock is None:
            lock = self._quota_locks[account_key] = asyncio.Lock()  # created in-loop: binds to the running loop
        async with lock:
            await self._enforce_quota_locked(account_key)
    async def _enforce_quota_locked(self, account_key: str):
        """Delete-before-upload balance: when the account is at/over
        global.cloud_quota_percent full, delete exactly ONE oldest uploaded
        (CLOUD) segment — chosen from the DB, oldest first across all cameras
        on this account — before the pending upload goes out. Clips are
        ~equal size, so 1 delete per 1 upload keeps usage pinned at the
        threshold instead of growing. The deleted cloud file's DB row is
        removed too. Quota reads are cached for QUOTA_CACHE_TTL seconds so a
        burst of queued segments doesn't spam `rclone about`."""
        account = self.config.accounts[account_key]
        threshold = self.config.global_cfg.cloud_quota_percent

        now = time.time()
        cached = self._quota_cache.get(account_key)
        usage = cached[1] if cached and now - cached[0] < self.QUOTA_CACHE_TTL else None
        if usage is None:
            usage = await self.account_usage_percent(account)
            if usage is not None:
                self._quota_cache[account_key] = (now, usage)
        if usage is None or usage < threshold:
            return

        # Over threshold: delete the single oldest CLOUD row's file (1:1 balance)
        oldest = None  # (uploaded_at, cam_id, filename)
        for cam in self.config.cameras:
            if not cam.enabled or cam.account != account_key:
                continue
            row = self.db.oldest_cloud(cam.id)
            if row and (oldest is None or row[1] < oldest[0]):
                oldest = (row[1], cam.id, row[0])
        if oldest is None:
            self.logger.warning(
                f"[{account_key}] Usage {usage:.1f}% >= {threshold}% but the DB has no "
                f"CLOUD rows to delete — the next upload will likely hit storageQuotaExceeded"
            )
            return
        _, cam_id, filename = oldest
        proc = await asyncio.create_subprocess_exec(
            # --drive-use-trash=false: permanently delete on gdrive (a trashed file
            # still counts against Drive quota); harmless no-op on other backends
            "rclone", "deletefile", "--drive-use-trash=false",
            f"{account.remote_name}:{account.path}/{filename}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=self.rclone_env,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            err = stderr.decode(errors="replace").lower()
            if "doesn't exist" in err or "not found" in err or "is a directory" in err or "no such file" in err:
                # Cloud file is already gone — drop the stale DB row so it can't
                # block quota deletes forever (it would always be the oldest)
                self.db.delete_row(cam_id, filename)
                self.logger.info(f"[{cam_id}] Quota: cloud file {filename} already gone — removed stale DB row")
            else:
                self.logger.warning(
                    f"[{cam_id}] Quota: failed to delete cloud file {filename}: "
                    f"{stderr.decode(errors='replace').strip()[:200]}"
                )
            return
        self.db.delete_row(cam_id, filename)  # cloud file gone -> DB row gone
        self.logger.info(
            f"[{cam_id}] Quota: deleted oldest cloud file {filename} "
            f"(usage {usage:.1f}% >= {threshold}%) — 1 delete before this upload"
        )
        # Refresh the cache so the next check sees post-delete usage
        fresh = await self.account_usage_percent(account)
        if fresh is not None:
            self._quota_cache[account_key] = (time.time(), fresh)
