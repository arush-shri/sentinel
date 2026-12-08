import asyncio
from dataclasses import dataclass, field
from typing import List, Optional

from .camera import CameraConfig
from .segment import SegmentInfo

@dataclass
class CameraState:
    config: CameraConfig
    process: Optional[asyncio.subprocess.Process] = None
    current_segment: Optional[SegmentInfo] = None
    segments_pending: List[SegmentInfo] = field(default_factory=list)
    # Uploaded successfully but local unlink failed — cleanup_local retries these
    segments_to_delete: List[SegmentInfo] = field(default_factory=list)
    segments_uploaded: int = 0
    segments_failed: int = 0
    last_heartbeat: float = 0
    total_bytes_uploaded: int = 0
