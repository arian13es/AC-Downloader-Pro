"""Regression tests for LMS (Adobe Connect 11.2+ RTMPS) support and audited bug fixes."""

import http.server
import io
import socketserver
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

from core.config import AppConfig
from core.downloader import RecordingDownloader
from core.engine import JobCancelled
from core.probe import RecordingProbe
from core.rtmp_downloader import (
    RTMPSRecordingDownloader,
    _amf0_bool,
    _amf0_num,
    _amf0_obj,
    _amf0_str,
    _build_ftcontent_xml,
    _build_mainstream_xml,
    decode_amf0_stream,
)
from core.session import SessionManager
from core.slide_timeline import parse_slide_schedule
from core.timeline_parser import TimelineParser
from core.url_parser import URLParser
from utils.ffmpeg_utils import FFmpegUtils


class TestLMSAndRegressions(unittest.TestCase):
    def test_url_parser_online4_and_sanitization(self):
        url = "https://online4.tabrizu.ac.ir/p1234567890a/?page=m&session=breez_example_token_12345"
        parsed = URLParser.parse(url)
        self.assertEqual(parsed.host, "online4.tabrizu.ac.ir")
        self.assertEqual(parsed.meeting_id, "p1234567890a")
        self.assertEqual(parsed.session_token, "breez_example_token_12345")
        self.assertEqual(parsed.room_url, "https://online4.tabrizu.ac.ir/p1234567890a")

        with self.assertRaises(ValueError):
            URLParser.parse("/no-host-path")
        with self.assertRaises(ValueError):
            URLParser.parse("https://online4.tabrizu.ac.ir/..")

    def test_probe_extracts_rtmp_params_from_ac112_html(self):
        sample_html = (
            "<html><head><title>&#1705;&#1604;&#1575;&#1587; 1</title></head><body>"
            "'swfUrl=https%3A%2F%2Fonline4.tabrizu.ac.ir%2Fcommon%2Fshell.swf%3F"
            "appInstance%3D7%2F9900001-1%2Foutput%2F%26ticket%3Dabc123%26"
            "conStrings%3Drtmps%253A%252F%252Fonline4.tabrizu.ac.ir%253A2443%252F%253Frtmp%253A%252F%252Flocalhost%253A8506%252F"
            "%26sco-id%3D9900001'"
            "</body></html>"
        )
        params, title = RecordingProbe.extract_rtmp_params_from_html(sample_html)
        self.assertEqual(title, "کلاس 1")
        self.assertEqual(params["appInstance"], "7/9900001-1/output/")
        self.assertEqual(params["ticket"], "abc123")
        self.assertEqual(params["sco-id"], "9900001")

        use_tls, host, port, app, tc_url = RTMPSRecordingDownloader.parse_rtmp_endpoint(params, "online4.tabrizu.ac.ir")
        self.assertTrue(use_tls)
        self.assertEqual(host, "online4.tabrizu.ac.ir")
        self.assertEqual(port, 2443)
        self.assertEqual(app, "?rtmp://localhost:8506/flvplayeras3app/7/9900001-1/output/")
        self.assertIn("flvplayeras3app/7/9900001-1/output/", tc_url)

    def test_probe_detects_central_login_as_auth_required(self):
        from unittest.mock import MagicMock
        from core.probe import RecordingType
        from core.session import Response

        def fake_get(url, *args, **kwargs):
            r = MagicMock(spec=Response)
            r.__enter__ = lambda s: r
            r.__exit__ = lambda s, *a: None
            r.status_code = 200
            r.headers = {"content-type": "text/html;charset=UTF-8"}
            r.raw = io.BytesIO(b"<html><title>Adobe Connect Central Login</title></html>")
            r.text = "<html><head><title>Adobe Connect Central Login</title></head></html>"
            return r

        fake_session = MagicMock()
        fake_session.get.side_effect = fake_get
        meeting = URLParser.parse("https://online4.tabrizu.ac.ir/p1234567890a/?page=m&session=expired")
        res = RecordingProbe.probe(fake_session, meeting)
        self.assertEqual(res.recording_type, RecordingType.AUTH_REQUIRED)

    def test_amf0_roundtrip(self):
        blob = _amf0_str("connect") + _amf0_num(1.0) + _amf0_obj({"app": "test", "fpad": False, "n": 42}) + _amf0_bool(True)
        decoded = decode_amf0_stream(blob)
        self.assertEqual(decoded[0], "connect")
        self.assertEqual(decoded[1], 1.0)
        self.assertEqual(decoded[2], {"app": "test", "fpad": False, "n": 42.0})
        self.assertEqual(decoded[3], True)

    def test_synthesized_xml_parses_ppt_slide_schedule_and_duration(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            ms_xml = _build_mainstream_xml(
                duration_sec=5439.5,
                stream_starts={"cameraVoip_0_2": 111},
                stream_stops={"cameraVoip_0_2": 20706},
                ct_descriptors={"5": {"originatingSco": "9900002", "name": "Lecture 3.pptx"}},
            )
            (d / "mainstream.xml").write_text(ms_xml, encoding="utf-8")
            ft_xml = _build_ftcontent_xml(
                [
                    (10000, "setContentSo", "ctID", "5"),
                    (10050, "setPptLoaderSo", "anyChangeSlideIndex", "41"),
                    (50000, "setPptLoaderSo", "slideIndex", "40"),
                ]
            )
            (d / "ftcontent16.xml").write_text(ft_xml, encoding="utf-8")

            events = parse_slide_schedule(d)
            pages = [(e.time_ms, e.doc_index, e.page_num) for e in events if e.doc_index > 0]
            self.assertEqual(pages, [(10050, 1, 41), (50000, 1, 40)])

            # Even without any FLV files, slide-only timeline should preserve duration & slide events
            tl = TimelineParser.parse_directory(d)
            self.assertAlmostEqual(tl.total_duration_sec, 5439.5, places=1)
            self.assertTrue(len(tl.slide_events) >= 2)

    def test_timeline_parser_ignores_arbitrary_number_tags(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            # Screen width 1920 inside <Number> must NOT inflate duration to 1920s!
            (d / "mainstream.xml").write_text(
                "<root><Message time='0'><Number>1920</Number><duration>120.5</duration></Message></root>",
                encoding="utf-8",
            )
            tl = TimelineParser.parse_directory(d)
            self.assertAlmostEqual(tl.total_duration_sec, 120.5, places=1)

    def test_downloader_reads_lowercase_content_length_and_recovers_from_416(self):
        payload = b"FLV" + b"\x00" * 2048

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.headers.get("Range"):
                    self.send_response(416)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(b"Range Not Satisfiable")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                dest = Path(td) / "stream.flv"
                # Seed an oversized .part file to trigger HTTP 416
                part = dest.with_suffix(".flv.part")
                part.write_bytes(b"X" * 9999)

                totals = []
                cfg = AppConfig(temp_dir=Path(td), max_retries=2)
                dl = RecordingDownloader(SessionManager.create_session(cfg), cfg)
                ok = dl.download_file(f"http://127.0.0.1:{port}/stream.flv", dest, lambda c, tot, sp: totals.append(tot))
                self.assertTrue(ok)
                self.assertEqual(dest.read_bytes(), payload)
                self.assertIn(len(payload), totals)
        finally:
            server.shutdown()
            server.server_close()

    def test_zip_slip_sibling_prefix_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            zip_path = td_p / "evil.zip"
            extract_dir = td_p / "unpacked"
            sibling_evil = td_p / "unpacked_evil" / "pwn.txt"

            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("../unpacked_evil/pwn.txt", "pwned")
                zf.writestr("safe.txt", "ok")

            cfg = AppConfig(temp_dir=td_p)
            dl = RecordingDownloader(SessionManager.create_session(cfg), cfg)
            ok = dl.extract_zip(zip_path, extract_dir)
            self.assertTrue(ok)
            self.assertTrue((extract_dir / "safe.txt").exists())
            self.assertFalse(sibling_evil.exists())

    def test_ffmpeg_cancel_raises_and_terminates_process(self):
        ffmpeg = FFmpegUtils.find_executable("ffmpeg")
        cancel = threading.Event()
        cancel.set()
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "cancelled.mp4"
            with self.assertRaises(JobCancelled):
                FFmpegUtils.run_ffmpeg_with_progress(
                    [ffmpeg, "-f", "lavfi", "-i", "color=c=black:s=320x240:d=30", str(out)],
                    30.0,
                    None,
                    cancel_event=cancel,
                )


if __name__ == "__main__":
    unittest.main()
