import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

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


class TestStalledSegmentRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_segment_with_video_frames_is_queued(self):
        service = CaptureServiceMixin()
        service.logger = Mock()
        service.on_segment_created = AsyncMock()
        service.discard_partial_segment = Mock()
        account = Mock()

        with tempfile.TemporaryDirectory() as temp_dir:
            segment = Path(temp_dir) / "cam5_20261208_225828.mp4"
            segment.write_bytes(b"closed mp4 segment")

            await service.finalize_stalled_segment(
                "cam5", segment, account, frames_written=2980,
                frames_at_segment_start=1800,
            )

        service.on_segment_created.assert_awaited_once_with(
            "cam5", segment, account
        )
        service.discard_partial_segment.assert_not_called()

    async def test_stalled_empty_placeholder_segment_is_discarded(self):
        service = CaptureServiceMixin()
        service.logger = Mock()
        service.on_segment_created = AsyncMock()
        service.discard_partial_segment = Mock()
        account = Mock()
        segment = Path("cam5_placeholder.mp4")

        await service.finalize_stalled_segment(
            "cam5", segment, account, frames_written=0,
            frames_at_segment_start=0,
        )

        service.discard_partial_segment.assert_called_once_with(
            "cam5", segment, 0
        )
        service.on_segment_created.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
