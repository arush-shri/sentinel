from dataclasses import dataclass
from typing import Optional

@dataclass
class AccountConfig:
    key: str
    type: str
    remote_name: str
    path: str
    bwlimit: Optional[str] = None
