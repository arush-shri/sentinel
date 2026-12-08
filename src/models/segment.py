from dataclasses import dataclass
from pathlib import Path
from typing import Optional

@dataclass
class SegmentInfo:
    path: Path
    camera_id: str
    account_key: str
    start_time: float
    size_bytes: int
    uploaded: bool = False
    upload_time: Optional[float] = None
