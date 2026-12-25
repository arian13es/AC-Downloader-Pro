import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.composer import VideoComposer
from core.config import AppConfig
from core.slide_timeline import SlideEvent
from core.timeline_parser import RecordingTimeline, SegmentType, StreamSegment
from utils.ffmpeg_utils import FFmpegUtils, MediaStreamInfo


class TestVideoComposer(unittest.TestCase):
    def test_audio_only_composition_builds_expected_cmd(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out.mp3"
            config = AppConfig(layout_mode="audio_only", temp_dir=Path(td))
            composer = VideoComposer(config)

            timeline = RecordingTimeline(total_duration_sec=60.0)
            timeline.audio_segments.append(
                StreamSegment(
                    name="cameraVoip_0_0",
                    file_path=Path(td) / "a.flv",
                    xml_path=None,
                    segment_type=SegmentType.AUDIO_VOIP,
                    start_time_ms=5000,
                    info=MediaStreamInfo(has_audio=True, duration=60.0),
                    duration_ms=60000,
                )
            )

            captured = {}

            def fake_run(cmd, dur, cb=None, cancel_event=None):
                captured["cmd"] = cmd
                captured["dur"] = dur
                return True

            with patch.object(FFmpegUtils, "run_ffmpeg_with_progress", side_effect=fake_run):
                ok = composer.convert_recording(timeline, out)

            self.assertTrue(ok)
            self.assertIn("libmp3lame", captured["cmd"])
            self.assertTrue(any("adelay=5000|5000" in str(x) for x in captured["cmd"]))

    def test_video_overlay_applies_setpts_offset(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out.mp4"
            config = AppConfig(temp_dir=Path(td), resolution="1280x720")
            composer = VideoComposer(config)

            timeline = RecordingTimeline(total_duration_sec=120.0)
            timeline.audio_segments.append(
                StreamSegment(
                    name="cameraVoip_0_0",
                    file_path=Path(td) / "a.flv",
                    xml_path=None,
                    segment_type=SegmentType.AUDIO_VOIP,
                    start_time_ms=0,
                    info=MediaStreamInfo(has_audio=True, duration=120.0),
                    duration_ms=120000,
                )
            )
            timeline.screenshare_segments.append(
                StreamSegment(
                    name="screenshare_0_1",
                    file_path=Path(td) / "scr.flv",
                    xml_path=None,
                    segment_type=SegmentType.SCREENSHARE,
                    start_time_ms=45000,
                    info=MediaStreamInfo(has_video=True, width=1280, height=720, duration=30.0),
                    duration_ms=30000,
                )
            )

            captured = {}

            def fake_run(cmd, dur, cb=None, cancel_event=None):
                idx = cmd.index("-filter_complex_script") + 1
                captured["filter"] = Path(cmd[idx]).read_text(encoding="utf-8")
                return True

            with patch.object(FFmpegUtils, "detect_best_video_encoder", return_value="libx264"), \
                 patch.object(FFmpegUtils, "run_ffmpeg_with_progress", side_effect=fake_run):
                ok = composer.convert_recording(timeline, out)

            self.assertTrue(ok)
            self.assertIn("setpts=PTS-STARTPTS+45.000/TB", captured["filter"])
            self.assertIn("between(t,45.000,75.000)", captured["filter"])

    def test_slideshow_prepends_leading_blank_and_uses_concat_demuxer(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            out = td_path / "out.mp4"
            fake_png = td_path / "slide_001_p000.png"
            fake_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)
            fake_doc = td_path / "slide_001.pdf"
            fake_doc.write_bytes(b"%PDF-1.4\n")

            config = AppConfig(temp_dir=td_path, resolution="1280x720")
            composer = VideoComposer(config)

            timeline = RecordingTimeline(total_duration_sec=100.0)
            timeline.audio_segments.append(
                StreamSegment(
                    name="cameraVoip_0_0",
                    file_path=td_path / "a.flv",
                    xml_path=None,
                    segment_type=SegmentType.AUDIO_VOIP,
                    info=MediaStreamInfo(has_audio=True, duration=100.0),
                    duration_ms=100000,
                )
            )
            timeline.document_segments.append(
                StreamSegment(name="slide_001", file_path=fake_doc, xml_path=None, segment_type=SegmentType.DOCUMENT)
            )
            # First slide appears at t=30s; slideshow MUST prepend blank 0..30s!
            timeline.slide_events = [SlideEvent(time_ms=30000, ct_id="5", page_num=0, doc_index=1)]

            captured = {}

            def fake_run(cmd, dur, cb=None, cancel_event=None):
                captured["cmd"] = cmd
                idx = cmd.index("-f")
                self.assertEqual(cmd[idx + 1], "concat")
                manifest = Path(cmd[cmd.index("-i", idx) + 1])
                captured["manifest"] = manifest.read_text(encoding="utf-8")
                return True

            with patch.object(VideoComposer, "_render_pdf_page_png", return_value=True), \
                 patch.object(FFmpegUtils, "run_ffmpeg_with_progress", side_effect=fake_run):
                ok = composer.convert_recording(timeline, out)

            self.assertTrue(ok)
            self.assertIn("duration 30.000", captured["manifest"])
            self.assertIn("duration 70.000", captured["manifest"])


if __name__ == "__main__":
    unittest.main()
