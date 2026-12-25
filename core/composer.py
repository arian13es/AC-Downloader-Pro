import os
import subprocess
import threading
from pathlib import Path
from typing import Callable, Optional

try:
    import pymupdf as fitz  # PyMuPDF, used to rasterize PDF slides. Preferred modern name.
except ImportError:
    try:
        import fitz  # legacy alias
    except ImportError:  # Keeps the module importable on pure-stdlib installs
        fitz = None

from core.config import AppConfig, DEFAULT_CONFIG
from core.timeline_parser import RecordingTimeline, SegmentType, StreamSegment
from utils.ffmpeg_utils import FFmpegUtils
from utils.logger import logger

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class VideoComposer:
    def __init__(self, config: AppConfig = DEFAULT_CONFIG):
        self.config = config
        self.ffmpeg_bin = FFmpegUtils.find_executable(config.ffmpeg_path)

    def convert_recording(
        self,
        timeline: RecordingTimeline,
        output_file: Path,
        progress_callback: Optional[Callable[[float, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Composites audio and video tracks from timeline into a unified MP4 or MP3 file."""
        output_file.parent.mkdir(parents=True, exist_ok=True)

        if timeline.total_duration_sec <= 0:
            logger.error("Cannot convert timeline with zero duration.")
            return False

        if self.config.layout_mode == "audio_only" or output_file.suffix.lower() in [".mp3", ".m4a", ".aac"]:
            return self._compose_audio_only(timeline, output_file, progress_callback, cancel_event)
        else:
            return self._compose_video(timeline, output_file, progress_callback, cancel_event)

    def _compose_audio_only(
        self,
        timeline: RecordingTimeline,
        output_file: Path,
        progress_callback: Optional[Callable[[float, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Synthesizes all audio tracks into a single high-quality audio file."""
        logger.info(f"Compositing audio-only track to {output_file.name}")

        if not timeline.audio_segments:
            logger.error("No audio segments found to convert.")
            return False

        cmd = [self.ffmpeg_bin]
        filter_complex: list[str] = []
        audio_labels: list[str] = []

        for idx, seg in enumerate(timeline.audio_segments):
            cmd.extend(["-i", str(seg.file_path)])
            delay_ms = seg.start_time_ms
            if delay_ms > 0:
                filter_complex.append(f"[{idx}:a]adelay={delay_ms}|{delay_ms}[a{idx}]")
                audio_labels.append(f"[a{idx}]")
            else:
                audio_labels.append(f"[{idx}:a]")

        if len(audio_labels) > 1:
            filter_complex.append(
                f"{''.join(audio_labels)}amix=inputs={len(audio_labels)}:duration=longest:dropout_transition=0:normalize=0[aout]"
            )
            final_audio = "[aout]"
        else:
            final_audio = audio_labels[0]

        if filter_complex:
            cmd.extend(["-filter_complex", ";".join(filter_complex), "-map", final_audio])
        else:
            cmd.extend(["-map", "0:a"])

        if output_file.suffix.lower() == ".mp3":
            cmd.extend(["-c:a", "libmp3lame", "-b:a", self.config.audio_bitrate, str(output_file)])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", self.config.audio_bitrate, str(output_file)])

        return FFmpegUtils.run_ffmpeg_with_progress(
            cmd, timeline.total_duration_sec, progress_callback, cancel_event=cancel_event
        )

    def _render_slide_to_png(self, doc_file: Path, png_path: Path) -> bool:
        """Renders the first page of a slide asset (SWF or PDF) to a valid PNG.

        swfrender is invoked EXACTLY as: swfrender {file} -o {output}
        Resolution flags (-X/-Y) crash certain swftools builds and are deliberately omitted.
        """
        png_path.unlink(missing_ok=True)
        suffix = doc_file.suffix.lower()
        try:
            if suffix == ".swf":
                swf_bin = self.config.swfrender_path
                res = subprocess.run(
                    [swf_bin, str(doc_file), "-o", str(png_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                    creationflags=_NO_WINDOW,
                )
                if res.returncode != 0:
                    tail = (res.stderr or res.stdout or "").strip()[-300:]
                    logger.warning(
                        f"swfrender failed for {doc_file.name} (exit code {res.returncode}): {tail}"
                    )
                    return False
            elif suffix == ".pdf":
                if fitz is None:
                    logger.warning("PyMuPDF not installed — skipping PDF slide rendering (pip install pymupdf)")
                    return False
                with fitz.open(doc_file) as doc:
                    page = doc.load_page(0)
                    pix = page.get_pixmap(matrix=fitz.Matrix(2, 2))
                    pix.save(str(png_path))
            else:
                return False
        except FileNotFoundError:
            logger.error(f"Renderer binary not found for {suffix.upper()} slide: {doc_file.name}")
            return False
        except Exception as e:
            logger.warning(f"Failed to render slide ({doc_file.name}): {e}")
            return False

        if not self._is_valid_png(png_path):
            logger.warning(f"Slide renderer produced no valid PNG for {doc_file.name}")
            return False
        return True

    @staticmethod
    def _is_valid_png(path: Path) -> bool:
        """Validates PNG magic bytes rather than trusting file size alone."""
        try:
            if not path.exists() or path.stat().st_size < 64:
                return False
            with open(path, "rb") as f:
                return f.read(8) == b"\x89PNG\r\n\x1a\n"
        except OSError:
            return False

    # ------------------------------------------------------------------
    # Audio mixing shared by every video composition path
    # ------------------------------------------------------------------

    def _mix_audio(self, cmd: list, filter_parts: list, timeline: RecordingTimeline) -> str:
        """Appends audio inputs and the mix filter; returns the audio map label."""
        audio_outputs: list[str] = []
        for idx, seg in enumerate(timeline.audio_segments):
            cmd.extend(["-i", str(seg.file_path)])
            if seg.start_time_ms > 0:
                lbl = f"a_in_{idx}"
                filter_parts.append(f"[{idx}:a]adelay={seg.start_time_ms}|{seg.start_time_ms}[{lbl}]")
                audio_outputs.append(f"[{lbl}]")
            else:
                audio_outputs.append(f"[{idx}:a]")

        if len(audio_outputs) > 1:
            filter_parts.append(
                f"{''.join(audio_outputs)}amix=inputs={len(audio_outputs)}:"
                f"duration=longest:dropout_transition=0:normalize=0[aout]"
            )
            return "[aout]"
        if len(audio_outputs) == 1:
            return audio_outputs[0]
        filter_parts.append(f"aevalsrc=0:d={timeline.total_duration_sec}:s=44100[aout]")
        return "[aout]"

    # ------------------------------------------------------------------
    # Slide-show reconstruction (true page-by-page playback)
    # ------------------------------------------------------------------

    def _resolve_slide_file(self, timeline: RecordingTimeline, doc_index: int) -> Optional[Path]:
        """Maps a 1-based descriptor index to its downloaded slide file (slide_XXX*)."""
        prefix = f"slide_{doc_index:03d}"
        for seg in timeline.document_segments:
            if seg.file_path.name.startswith(prefix):
                return seg.file_path
        return None

    def _render_pdf_page_png(self, doc_file: Path, page_num: int, png_path: Path) -> bool:
        """Rasterizes one PDF page at high resolution."""
        if fitz is None:
            return False
        try:
            with fitz.open(doc_file) as doc:
                if doc.page_count <= 0:
                    return False
                if page_num >= doc.page_count:
                    page_num = doc.page_count - 1
                if page_num < 0:
                    return False
                page = doc.load_page(page_num)
                width = page.rect.width or 612.0
                zoom = min(4.0, max(1.5, 1920.0 / width))
                pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
                pix.save(str(png_path))
            return self._is_valid_png(png_path)
        except Exception as e:
            logger.warning(f"PDF page render failed ({doc_file.name} p{page_num}): {e}")
            return False

    def _make_blank_png(self, path: Path, w: int, h: int) -> bool:
        """Generates the dark canvas frame used when the Share pod was empty."""
        try:
            subprocess.run(
                [
                    self.ffmpeg_bin,
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    f"color=c=#181820:s={w}x{h}",
                    "-frames:v",
                    "1",
                    str(path),
                ],
                capture_output=True,
                check=False,
                creationflags=_NO_WINDOW,
            )
        except Exception as e:
            logger.warning(f"Blank frame generation failed: {e}")
        return self._is_valid_png(path)

    def _build_slideshow_segments(
        self,
        timeline: RecordingTimeline,
        output_file: Path,
        out_w: int,
        out_h: int,
        progress_callback=None,
    ) -> list[tuple[float, float, Path]]:
        """Converts slide_events into drift-free [(start, end, png)] beats starting at t=0.0.

        Returns [] when no schedule is available (caller falls back to a static
        backdrop). Pages are rendered once and cached per (file, page).
        """
        events = timeline.slide_events
        if not events or not timeline.document_segments:
            return []

        total = timeline.total_duration_sec
        render_cache: dict[tuple, Optional[Path]] = {}
        try:
            self.config.temp_dir.mkdir(parents=True, exist_ok=True)
            blank_png = self.config.temp_dir / "blank_canvas.png"
        except Exception:
            blank_png = output_file.parent / f"{output_file.stem}_blank.png"
        have_blank = self._make_blank_png(blank_png, out_w, out_h)

        raw: list[list] = []
        # Prepend a leading blank beat if the first slide starts after t=0.05s
        # so the slideshow stays frame-exact with the audio track from t=0.
        first_start = max(0.0, events[0].time_ms / 1000.0)
        if first_start > 0.05 and have_blank:
            raw.append([0.0, min(first_start, total), ("__blank__", -1)])

        for i, ev in enumerate(events):
            start = max(0.0, ev.time_ms / 1000.0)
            end = min(events[i + 1].time_ms / 1000.0 if i + 1 < len(events) else total, total)
            if end <= start:
                continue
            key = ("__blank__", -1)
            if ev.doc_index > 0 and ev.page_num >= 0:
                doc_file = self._resolve_slide_file(timeline, ev.doc_index)
                if doc_file is not None:
                    key = (str(doc_file), ev.page_num)
            raw.append([start, end, key])

        if not raw:
            return []

        # Coalesce identical consecutive pages
        merged: list[list] = []
        for seg in raw:
            if merged and seg[2] == merged[-1][2]:
                merged[-1][1] = seg[1]
            else:
                merged.append(seg)

        # Eliminate sub-100ms flicker beats by absorbing them into their neighbor
        # rather than inflating duration (which causes cumulative A/V drift).
        clean: list[list] = []
        for seg in merged:
            if seg[1] - seg[0] < 0.1 and clean:
                clean[-1][1] = seg[1]
            else:
                clean.append(seg)
        merged = clean

        segments: list[tuple[float, float, Path]] = []
        for start, end, key in merged:
            if end <= start:
                continue
            if key[0] == "__blank__":
                if not have_blank:
                    continue
                segments.append((start, end, blank_png))
                continue

            if key not in render_cache:
                doc_file = Path(key[0])
                png_path = doc_file.with_name(f"{doc_file.stem}_p{key[1]:03d}.png")
                if doc_file.suffix.lower() == ".pdf":
                    ok = self._render_pdf_page_png(doc_file, key[1], png_path)
                else:
                    ok = self._render_slide_to_png(doc_file, png_path)
                render_cache[key] = png_path if ok else None

            png = render_cache[key]
            if png is None:
                png = blank_png if have_blank else None
                if png is None:
                    continue
            segments.append((start, end, png))

        if progress_callback:
            progress_callback(0.0, f"Slide schedule ready: {len(segments)} visual beats")
        return segments

    @staticmethod
    def _ffconcat_escape(path: Path) -> str:
        """Formats a path safely for FFmpeg's concat demuxer manifest."""
        s = path.resolve().as_posix().replace("'", "'\\''")
        return f"'{s}'"

    def _encode_slideshow(
        self,
        timeline: RecordingTimeline,
        output_file: Path,
        segments: list[tuple[float, float, Path]],
        progress_callback=None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Encodes audio + a page-exact slideshow using FFmpeg's concat demuxer.

        Using `-f concat` instead of N separate `-i` arguments eliminates the Windows
        command-line length limit and keeps memory/CPU usage flat even for 500+ beats.
        """
        if "x" in self.config.resolution:
            out_w, out_h = [int(x) for x in self.config.resolution.split("x")]
        else:
            out_w, out_h = (1920, 1080)

        concat_path = output_file.with_name(f"{output_file.stem}_slides.ffconcat")
        lines = ["ffconcat version 1.0"]
        for start, end, png in segments:
            dur = max(0.05, end - start)
            lines.append(f"file {self._ffconcat_escape(png)}")
            lines.append(f"duration {dur:.3f}")
        # FFmpeg concat demuxer requires repeating the final image so its duration is honored
        lines.append(f"file {self._ffconcat_escape(segments[-1][2])}")
        concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        cmd = [self.ffmpeg_bin]
        filter_parts: list[str] = []
        audio_map = self._mix_audio(cmd, filter_parts, timeline)

        video_input_idx = len(timeline.audio_segments)
        cmd.extend(["-f", "concat", "-safe", "0", "-i", str(concat_path)])

        filter_parts.append(
            f"[{video_input_idx}:v]"
            f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,"
            f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:color=#181820,setsar=1[slideshow]"
        )

        filter_script_path = output_file.with_name(f"{output_file.stem}_filter.txt")
        filter_script_path.write_text(";\n".join(filter_parts), encoding="utf-8")

        cmd.extend(
            [
                "-filter_complex_script",
                str(filter_script_path),
                "-map",
                "[slideshow]",
                "-map",
                audio_map,
                "-c:v",
                "libx264",
                "-tune",
                "stillimage",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(min(self.config.fps, 10)),
                "-c:a",
                self.config.audio_codec,
                "-b:a",
                self.config.audio_bitrate,
                "-t",
                str(timeline.total_duration_sec),
                str(output_file),
            ]
        )

        try:
            return FFmpegUtils.run_ffmpeg_with_progress(
                cmd, timeline.total_duration_sec, progress_callback, cancel_event=cancel_event
            )
        finally:
            for tmp in (filter_script_path, concat_path):
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass

    def _compose_video(
        self,
        timeline: RecordingTimeline,
        output_file: Path,
        progress_callback: Optional[Callable[[float, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Constructs complex FFmpeg pipeline to composite synchronized video and audio."""
        logger.info(f"Starting video synthesis -> {output_file.name}")

        real_cam_segments = [s for s in timeline.camera_segments if not s.info.is_dummy_video]
        if len(real_cam_segments) != len(timeline.camera_segments):
            logger.info(
                f"Ignoring {len(timeline.camera_segments) - len(real_cam_segments)} "
                f"dummy/placeholder video track(s) detected via probe."
            )

        # Respect layout_mode filtering
        layout = self.config.layout_mode
        active_screenshares = [] if layout == "camera_only" else list(timeline.screenshare_segments)
        active_cameras = [] if layout == "screenshare_only" else list(real_cam_segments)

        has_video_tracks = bool(active_screenshares or active_cameras)

        if not has_video_tracks:
            logger.info("No screen share / webcam video streams found. Synthesizing lightweight audio-visual MP4...")
            return self._compose_audio_with_backdrop(timeline, output_file, progress_callback, cancel_event)

        cmd = [self.ffmpeg_bin]
        inputs: list[StreamSegment] = []

        def get_input_idx(seg: StreamSegment) -> int:
            for i, existing in enumerate(inputs):
                if existing.file_path == seg.file_path:
                    return i
            inputs.append(seg)
            return len(inputs) - 1

        for s in timeline.audio_segments:
            get_input_idx(s)
        for s in active_screenshares:
            get_input_idx(s)
        for s in active_cameras:
            get_input_idx(s)

        for inp in inputs:
            cmd.extend(["-i", str(inp.file_path)])

        if "x" in self.config.resolution:
            out_w, out_h = [int(x) for x in self.config.resolution.split("x")]
        else:
            out_w, out_h = (1920, 1080)

        filter_parts: list[str] = []

        # 1. AUDIO MIXING
        audio_outputs: list[str] = []
        for seg in timeline.audio_segments:
            idx = get_input_idx(seg)
            lbl = f"a_in_{idx}"
            if seg.start_time_ms > 0:
                filter_parts.append(f"[{idx}:a]adelay={seg.start_time_ms}|{seg.start_time_ms}[{lbl}]")
                audio_outputs.append(f"[{lbl}]")
            else:
                audio_outputs.append(f"[{idx}:a]")

        if len(audio_outputs) > 1:
            filter_parts.append(
                f"{''.join(audio_outputs)}amix=inputs={len(audio_outputs)}:duration=longest:dropout_transition=0:normalize=0[aout]"
            )
            audio_map = "[aout]"
        elif len(audio_outputs) == 1:
            audio_map = audio_outputs[0]
        else:
            filter_parts.append(f"aevalsrc=0:d={timeline.total_duration_sec}:s=44100[aout]")
            audio_map = "[aout]"

        # 2. VIDEO COMPOSITION (base canvas: dynamic slide concat if available, else static slide, else dark canvas)
        concat_path: Path | None = None
        slideshow_segs = (
            self._build_slideshow_segments(timeline, output_file, out_w, out_h, progress_callback)
            if not active_screenshares
            else []
        )

        if slideshow_segs:
            concat_path = output_file.with_name(f"{output_file.stem}_slides.ffconcat")
            lines = ["ffconcat version 1.0"]
            for st, en, png in slideshow_segs:
                lines.append(f"file {self._ffconcat_escape(png)}")
                lines.append(f"duration {max(0.05, en - st):.3f}")
            lines.append(f"file {self._ffconcat_escape(slideshow_segs[-1][2])}")
            concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            cmd.extend(["-f", "concat", "-safe", "0", "-i", str(concat_path)])
            bg_idx = len(inputs)
            filter_parts.append(
                f"[{bg_idx}:v]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,"
                f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:color=#1e1e24,setsar=1[canvas]"
            )
        else:
            backdrop_image = None
            if not active_screenshares:
                for doc_seg in timeline.document_segments:
                    doc_file = doc_seg.file_path
                    png_path = doc_file.with_suffix(".png")
                    if progress_callback:
                        progress_callback(0.0, f"Rendering slide ({doc_file.name}) for canvas...")
                    if self._render_slide_to_png(doc_file, png_path):
                        backdrop_image = png_path
                        break

            if backdrop_image:
                cmd.extend(["-loop", "1", "-framerate", str(self.config.fps), "-i", str(backdrop_image)])
                bg_idx = len(inputs)
                filter_parts.append(
                    f"[{bg_idx}:v]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,"
                    f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:color=#1e1e24[canvas]"
                )
            else:
                if not active_screenshares:
                    if progress_callback:
                        progress_callback(0.0, "Slide backdrop unavailable — output will be audio over a blank canvas")
                    logger.warning("No slide backdrop could be rendered. Falling back to blank canvas.")
                filter_parts.append(
                    f"color=c=#1e1e24:s={out_w}x{out_h}:d={timeline.total_duration_sec}:r={self.config.fps}[canvas]"
                )

        current_base = "[canvas]"

        # Side-by-side splits canvas width (75% primary / 25% camera) when both are present
        use_sbs = layout == "side_by_side" and bool(active_screenshares) and bool(active_cameras)
        scr_w = int(out_w * 0.75) if use_sbs else out_w
        scr_h = out_h

        for s_idx, seg in enumerate(active_screenshares):
            idx = get_input_idx(seg)
            scaled_lbl = f"v_scr_scaled_{s_idx}"
            overlay_lbl = f"v_scr_base_{s_idx}"
            start_s = seg.start_time_sec
            end_s = start_s + seg.duration_sec

            # Shift overlay PTS to start_s so video aligns frame-accurately with audio!
            filter_parts.append(
                f"[{idx}:v]setpts=PTS-STARTPTS+{start_s:.3f}/TB,"
                f"scale={scr_w}:{scr_h}:force_original_aspect_ratio=decrease,"
                f"pad={scr_w}:{scr_h}:(ow-iw)/2:(oh-ih)/2:color=black[{scaled_lbl}]"
            )
            filter_parts.append(
                f"{current_base}[{scaled_lbl}]overlay=0:0:eof_action=pass:"
                f"enable='between(t,{start_s:.3f},{end_s:.3f})'[{overlay_lbl}]"
            )
            current_base = f"[{overlay_lbl}]"

        for c_idx, seg in enumerate(active_cameras):
            idx = get_input_idx(seg)
            start_s = seg.start_time_sec
            end_s = start_s + seg.duration_sec

            if use_sbs:
                cam_w = out_w - scr_w
                cam_lbl = f"v_cam_sbs_{c_idx}"
                cam_over_lbl = f"v_cam_base_{c_idx}"
                filter_parts.append(
                    f"[{idx}:v]setpts=PTS-STARTPTS+{start_s:.3f}/TB,"
                    f"scale={cam_w}:{out_h}:force_original_aspect_ratio=decrease,"
                    f"pad={cam_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:color=#1e1e24[{cam_lbl}]"
                )
                filter_parts.append(
                    f"{current_base}[{cam_lbl}]overlay={scr_w}:0:eof_action=pass:"
                    f"enable='between(t,{start_s:.3f},{end_s:.3f})'[{cam_over_lbl}]"
                )
            elif active_screenshares or timeline.document_segments:
                pip_w = int(out_w * 0.22)
                pip_h = int(out_h * 0.22)
                cam_lbl = f"v_cam_pip_{c_idx}"
                cam_over_lbl = f"v_cam_base_{c_idx}"
                filter_parts.append(
                    f"[{idx}:v]setpts=PTS-STARTPTS+{start_s:.3f}/TB,"
                    f"scale={pip_w}:{pip_h}:force_original_aspect_ratio=decrease[{cam_lbl}]"
                )
                filter_parts.append(
                    f"{current_base}[{cam_lbl}]overlay=main_w-overlay_w-20:20:eof_action=pass:"
                    f"enable='between(t,{start_s:.3f},{end_s:.3f})'[{cam_over_lbl}]"
                )
            else:
                cam_lbl = f"v_cam_full_{c_idx}"
                cam_over_lbl = f"v_cam_base_{c_idx}"
                filter_parts.append(
                    f"[{idx}:v]setpts=PTS-STARTPTS+{start_s:.3f}/TB,"
                    f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,"
                    f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:color=black[{cam_lbl}]"
                )
                filter_parts.append(
                    f"{current_base}[{cam_lbl}]overlay=0:0:eof_action=pass:"
                    f"enable='between(t,{start_s:.3f},{end_s:.3f})'[{cam_over_lbl}]"
                )
            current_base = f"[{cam_over_lbl}]"

        video_map = current_base
        encoder = FFmpegUtils.detect_best_video_encoder(self.config.hwaccel, ffmpeg_path=self.ffmpeg_bin)

        filter_script_path = output_file.with_name(f"{output_file.stem}_filter.txt")
        filter_script_path.write_text(";\n".join(filter_parts), encoding="utf-8")

        cmd.extend(
            [
                "-filter_complex_script",
                str(filter_script_path),
                "-map",
                video_map,
                "-map",
                audio_map,
                "-c:v",
                encoder,
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                self.config.audio_codec,
                "-b:a",
                self.config.audio_bitrate,
                "-t",
                str(timeline.total_duration_sec),
            ]
        )

        if encoder == "libx264":
            cmd.extend(["-preset", self.config.preset, "-crf", str(self.config.crf)])

        cmd.append(str(output_file))
        try:
            return FFmpegUtils.run_ffmpeg_with_progress(
                cmd, timeline.total_duration_sec, progress_callback, cancel_event=cancel_event
            )
        finally:
            for tmp in (filter_script_path, concat_path):
                if tmp is not None:
                    try:
                        tmp.unlink(missing_ok=True)
                    except Exception:
                        pass

    def _compose_audio_with_backdrop(
        self,
        timeline: RecordingTimeline,
        output_file: Path,
        progress_callback: Optional[Callable[[float, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Synthesis for voice-only / slide classrooms.

        When a slide schedule was reconstructed from Share-pod events, builds a
        page-exact slideshow; otherwise falls back to a single static backdrop.
        """
        if "x" in self.config.resolution:
            out_w, out_h = [int(x) for x in self.config.resolution.split("x")]
        else:
            out_w, out_h = (1920, 1080)

        segments = self._build_slideshow_segments(timeline, output_file, out_w, out_h, progress_callback)
        if segments:
            logger.info(f"Compositing page-exact slideshow ({len(segments)} beats) -> {output_file.name}")
            return self._encode_slideshow(
                timeline, output_file, segments, progress_callback, cancel_event=cancel_event
            )

        logger.info(f"No slide schedule; compositing static backdrop -> {output_file.name}")

        cmd = [self.ffmpeg_bin]
        filter_parts: list[str] = []
        audio_map = self._mix_audio(cmd, filter_parts, timeline)

        backdrop_image = None
        for doc_seg in timeline.document_segments:
            doc_file = doc_seg.file_path
            png_path = doc_file.with_suffix(".png")
            if progress_callback:
                progress_callback(0.0, f"Rendering slide ({doc_file.name})...")
            if self._render_slide_to_png(doc_file, png_path):
                backdrop_image = png_path
                break

        if backdrop_image:
            cmd.extend(["-loop", "1", "-framerate", "2", "-i", str(backdrop_image)])
            bg_idx = len(timeline.audio_segments)
            filter_parts.append(
                f"[{bg_idx}:v]scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,"
                f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:color=#181820[vout]"
            )
        else:
            if progress_callback:
                progress_callback(0.0, "Slide backdrop unavailable — output will be audio over a blank canvas")
            logger.warning("No slide backdrop could be rendered. Falling back to blank canvas.")
            filter_parts.append(f"color=c=#181820:s={out_w}x{out_h}:r=2:d={timeline.total_duration_sec}[vout]")

        filter_script_path = output_file.with_name(f"{output_file.stem}_filter.txt")
        filter_script_path.write_text(";\n".join(filter_parts), encoding="utf-8")

        cmd.extend(
            [
                "-filter_complex_script",
                str(filter_script_path),
                "-map",
                "[vout]",
                "-map",
                audio_map,
                "-c:v",
                "libx264",
                "-tune",
                "stillimage",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                self.config.audio_codec,
                "-b:a",
                self.config.audio_bitrate,
                "-t",
                str(timeline.total_duration_sec),
                str(output_file),
            ]
        )

        try:
            return FFmpegUtils.run_ffmpeg_with_progress(
                cmd, timeline.total_duration_sec, progress_callback, cancel_event=cancel_event
            )
        finally:
            try:
                filter_script_path.unlink(missing_ok=True)
            except Exception:
                pass
