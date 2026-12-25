import json
import os
import re
import shutil
import subprocess
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from utils.logger import logger

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


@dataclass
class MediaStreamInfo:
    has_video: bool = False
    has_audio: bool = False
    duration: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    video_codec: str = ""
    audio_codec: str = ""
    sample_rate: int = 44100
    channels: int = 2
    # Adobe Connect cameraVoip streams often carry a placeholder video track
    # (typically 160x120 solid black). Such tracks must never be used as a
    # visible layer; they exist only to keep the FLV container well-formed.
    is_dummy_video: bool = False


class FFmpegUtils:
    @staticmethod
    def _bundled_tool(name: str) -> str | None:
        try:
            from core.config import DEFAULT_CONFIG
            if name in ("ffmpeg", "ffmpeg.exe"):
                p = Path(DEFAULT_CONFIG.ffmpeg_path)
                if p.is_file():
                    return str(p)
            elif name in ("ffprobe", "ffprobe.exe"):
                p = Path(DEFAULT_CONFIG.ffprobe_path)
                if p.is_file():
                    return str(p)
        except Exception:
            pass
        return None

    @staticmethod
    def find_executable(name: str) -> str:
        """Finds the absolute path to ffmpeg or ffprobe binary (checking bundled tools/ first)."""
        # If caller already passed an existing file path, honor it directly
        p = Path(name)
        if p.is_file():
            return str(p)

        bundled = FFmpegUtils._bundled_tool(name)
        if bundled:
            return bundled

        path = shutil.which(name)
        if path:
            return path
        candidates = [
            Path(r"C:\ffmpeg\bin") / f"{name}.exe",
            Path(r"C:\Program Files\ffmpeg\bin") / f"{name}.exe",
        ]
        for c in candidates:
            if c.is_file():
                return str(c)
        return name

    @staticmethod
    def detect_best_video_encoder(requested: str = "auto", ffmpeg_path: str = "ffmpeg") -> str:
        """Detects available hardware video encoders (NVENC, QSV, AMF) or falls back to libx264."""
        if requested not in ["auto", "none"]:
            return f"h264_{requested}"
        if requested == "none":
            return "libx264"

        ffmpeg_bin = FFmpegUtils.find_executable(ffmpeg_path)
        try:
            res = subprocess.run(
                [ffmpeg_bin, "-hide_banner", "-encoders"],
                capture_output=True,
                text=True,
                check=False,
                creationflags=_NO_WINDOW,
            )
            encoders = res.stdout.lower()
            for enc in ("h264_nvenc", "h264_qsv", "h264_amf"):
                if enc in encoders:
                    test = subprocess.run(
                        [
                            ffmpeg_bin,
                            "-f",
                            "lavfi",
                            "-i",
                            "color=c=black:s=64x64:d=0.1",
                            "-c:v",
                            enc,
                            "-f",
                            "null",
                            "-",
                        ],
                        capture_output=True,
                        check=False,
                        creationflags=_NO_WINDOW,
                    )
                    if test.returncode == 0:
                        return enc
        except Exception as e:
            logger.debug(f"Encoder detection error: {e}")

        return "libx264"

    @staticmethod
    def _probe_via_ffprobe(file_path: Path, ffprobe_path: str = "ffprobe") -> MediaStreamInfo:
        info = MediaStreamInfo()
        ffprobe_bin = FFmpegUtils.find_executable(ffprobe_path)
        cmd = [
            ffprobe_bin,
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels",
            "-of",
            "json",
            str(file_path),
        ]

        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=True,
                creationflags=_NO_WINDOW,
            )
            data = json.loads(res.stdout)

            if "format" in data and "duration" in data["format"]:
                try:
                    info.duration = float(data["format"]["duration"])
                except ValueError:
                    pass

            for s in data.get("streams", []):
                ctype = s.get("codec_type")
                if ctype == "video":
                    w = int(s.get("width", 0))
                    h = int(s.get("height", 0))
                    if w > 0 and h > 0:
                        info.has_video = True
                        info.video_codec = s.get("codec_name", "")
                        info.width = w
                        info.height = h
                        r_fps = s.get("r_frame_rate", "30/1")
                        if "/" in r_fps:
                            num, den = r_fps.split("/")
                            if float(den) > 0:
                                info.fps = float(num) / float(den)
                        else:
                            info.fps = float(r_fps)
                elif ctype == "audio":
                    info.has_audio = True
                    info.audio_codec = s.get("codec_name", "")
                    info.sample_rate = int(s.get("sample_rate", 44100))
                    info.channels = int(s.get("channels", 2))

            if info.has_video and 0 < info.width <= 320 and 0 < info.height <= 240:
                info.is_dummy_video = True

            if not info.has_audio and not info.has_video:
                logger.warning(
                    f"ffprobe: no streams detected in {file_path.name} ({file_path.stat().st_size} bytes)"
                )

        except subprocess.CalledProcessError as e:
            stderr_tail = (e.stderr or "").strip()[-200:]
            logger.warning(f"ffprobe failed for {file_path.name} (exit {e.returncode}): {stderr_tail}")
        except Exception as e:
            logger.warning(f"ffprobe failed for {file_path.name}: {e}")

        return info

    @staticmethod
    def probe_media_file(file_path: Path, ffprobe_path: str = "ffprobe") -> MediaStreamInfo:
        """Extracts technical stream information.

        FLV files are inspected with the pure-Python parser first; if a video stream
        is detected without dimensions in `onMetaData`, ffprobe is consulted so
        160x120 dummy placeholder tracks are accurately flagged.
        """
        info = MediaStreamInfo()
        if not file_path.exists() or file_path.stat().st_size == 0:
            return info

        # Pure AMF metadata streams (never carry A/V)
        stem = file_path.stem.lower()
        if stem.startswith(
            ("ftchat", "ftcontent", "ftstage", "indexstream", "mainstream", "transcriptstream")
        ):
            return info

        if file_path.suffix.lower() == ".flv":
            try:
                from utils.flv_probe import probe_flv

                info = probe_flv(file_path)
                if info.has_video and (info.width == 0 or info.height == 0):
                    # Supplement missing video dimensions from ffprobe so dummy-track detection works on .flv
                    fp_info = FFmpegUtils._probe_via_ffprobe(file_path, ffprobe_path)
                    if fp_info.width > 0 and fp_info.height > 0:
                        info.width = fp_info.width
                        info.height = fp_info.height
                        info.is_dummy_video = fp_info.is_dummy_video
                        if fp_info.duration > info.duration:
                            info.duration = fp_info.duration
                if info.has_audio or info.has_video or info.duration > 0:
                    if not info.has_audio and not info.has_video:
                        logger.warning(
                            f"flv-probe: no media streams in {file_path.name} "
                            f"({file_path.stat().st_size} bytes) — data-only stream"
                        )
                    return info
            except Exception as e:
                logger.warning(f"flv-probe failed for {file_path.name}: {e} — falling back to ffprobe")

        return FFmpegUtils._probe_via_ffprobe(file_path, ffprobe_path)

    @staticmethod
    def run_ffmpeg_with_progress(
        cmd: list[str],
        total_duration_sec: float,
        progress_callback: Optional[Callable[[float, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Executes FFmpeg safely, parses stderr stream metrics live, and kills the child on cancel."""
        if not cmd:
            return False

        logger.debug(f"Executing FFmpeg: {' '.join(cmd)}")
        full_cmd = [cmd[0], "-y", "-nostdin"] + cmd[1:]
        process: subprocess.Popen | None = None

        try:
            process = subprocess.Popen(
                full_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="ignore",
                bufsize=1,
                creationflags=_NO_WINDOW,
            )

            time_re = re.compile(r"time=(-?\d+):(\d+):(\d+(?:\.\d+)?)")
            speed_re = re.compile(r"speed=\s*([\d\.]+)x")
            err_tail: deque = deque(maxlen=30)

            if process.stderr:
                for line in iter(process.stderr.readline, ""):
                    if cancel_event is not None and cancel_event.is_set():
                        from core.engine import JobCancelled
                        raise JobCancelled("Cancellation requested by user.")

                    err_tail.append(line.rstrip())
                    t_match = time_re.search(line)
                    s_match = speed_re.search(line)
                    if t_match and total_duration_sec > 0:
                        h, m, s = [float(x) for x in t_match.groups()]
                        cur_sec = h * 3600.0 + m * 60.0 + s
                        pct = min(99.0, max(0.0, (cur_sec / total_duration_sec) * 100.0))
                        speed_str = s_match.group(1) if s_match else "1.0"
                        if progress_callback:
                            progress_callback(pct, f"Synthesizing: {pct:.1f}% ({speed_str}x speed)")

            process.wait()

            if process.returncode != 0:
                logger.error(f"FFmpeg exited with code {process.returncode}")
                for line in list(err_tail)[-12:]:
                    logger.error(f"  ffmpeg| {line}")
                return False

            if progress_callback:
                progress_callback(100.0, "Conversion complete (100%)")
            return True

        except Exception as e:
            from core.engine import JobCancelled
            if isinstance(e, JobCancelled):
                raise
            logger.error(f"FFmpeg execution error: {e}")
            return False
        finally:
            if process is not None:
                if process.poll() is None:
                    try:
                        process.terminate()
                        process.wait(timeout=3)
                    except Exception:
                        try:
                            process.kill()
                            process.wait(timeout=2)
                        except Exception:
                            pass
                if process.stderr is not None:
                    try:
                        process.stderr.close()
                    except Exception:
                        pass
