import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from src.infrastructure.ffmpeg import has_missing_video_pixel_format
from src.services.capture_service import CaptureServiceMixin


class TestPartialSegmentHandling(unittest.TestCase):
    def test_placeholder_video_track_is_detected(self):
        self.assertTrue(
            has_missing_video_pixel_format(
                "Stream #0:1: Video: h264, none, 640x368, 10 fps"
            )
        )
        self.assertFalse(
            has_missing_video_pixel_format(
                "Stream #0:1: Video: hevc (Main), yuv420p(tv), 2304x1296, 20 fps"
            )
        )

    def test_incomplete_segment_is_deleted_after_video_stall(self):
        service = CaptureServiceMixin()
        service.logger = Mock()

        with tempfile.TemporaryDirectory() as temp_dir:
            segment = Path(temp_dir) / "cam5_20261208_214535.mp4"
            segment.write_bytes(b"partial video")

            service.discard_partial_segment("cam5", segment, frames_written=0)

            self.assertFalse(segment.exists())
            service.logger.warning.assert_called_once()
            self.assertIn("Discarded incomplete segment", service.logger.warning.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
