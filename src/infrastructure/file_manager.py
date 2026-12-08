"""Asynchronous filesystem checks used by capture and upload services."""

import asyncio
from pathlib import Path


async def wait_file_stable(path: Path, interval: float = 1.0, max_checks: int = 5) -> bool:
    """Return True once size stops changing (or after max_checks); False if the file vanished."""
    prev = None
    for _ in range(max_checks):
        try:
            cur = path.stat().st_size
        except FileNotFoundError:
            return False
        if cur == prev:
            return True
        prev = cur
        await asyncio.sleep(interval)
    return True
