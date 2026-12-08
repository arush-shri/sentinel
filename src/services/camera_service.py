"""Camera service compatibility exports."""
from .capture_service import CaptureServiceMixin

CameraServiceMixin = CaptureServiceMixin
__all__ = ["CameraServiceMixin"]
