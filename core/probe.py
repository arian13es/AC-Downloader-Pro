import html as html_mod
import re
import urllib.parse
from dataclasses import dataclass, field
from enum import Enum
from core.session import HTTPSession
from core.url_parser import ParsedMeetingURL
from utils.logger import logger


class RecordingType(Enum):
    ZIP_ARCHIVE = "zip_archive"
    COMPONENT_DIR = "component_dir"
    RTMPS_STREAM = "rtmps_stream"
    DIRECT_MP4 = "direct_mp4"
    AUTH_REQUIRED = "auth_required"
    NOT_FOUND = "not_found"
    UNKNOWN = "unknown"


@dataclass
class ProbeResult:
    recording_type: RecordingType
    download_url: str | None = None
    direct_mp4_url: str | None = None
    content_length: int | None = None
    title: str = ""
    error_message: str | None = None
    rtmp_params: dict[str, str] = field(default_factory=dict)


class RecordingProbe:
    @staticmethod
    def extract_rtmp_params_from_html(page_html: str) -> tuple[dict[str, str], str]:
        """Extracts official Adobe Connect playback parameters (`swfUrl`) and title from room HTML."""
        title = ""
        m_title = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.IGNORECASE | re.DOTALL)
        if m_title:
            title = html_mod.unescape(m_title.group(1)).strip()

        m_swf = re.search(r"swfUrl=([^'\"&\s<>]+)", page_html)
        if not m_swf:
            return {}, title

        decoded = urllib.parse.unquote(m_swf.group(1))
        if "?" not in decoded:
            return {}, title

        qs = {k: v[0] for k, v in urllib.parse.parse_qs(decoded.split("?", 1)[1]).items() if v}
        # Only treat as valid RTMPS playback params when appInstance + ticket + conStrings are present
        if qs.get("appInstance") and qs.get("ticket") and qs.get("conStrings"):
            return qs, title
        return {}, title

    @staticmethod
    def _room_launch_url(meeting: ParsedMeetingURL) -> str:
        """Builds the room URL carrying the session token when available."""
        if meeting.session_token and "session=" not in meeting.original_url:
            sep = "&" if "?" in meeting.room_url else "?"
            return f"{meeting.room_url}/{sep}page=m&session={meeting.session_token}"
        if meeting.session_token:
            return meeting.original_url
        return meeting.room_url

    @staticmethod
    def probe(session: HTTPSession, meeting: ParsedMeetingURL) -> ProbeResult:
        """Probes the Adobe Connect recording server to identify format and accessibility.

        Checks legacy HTTP ZIP / component directory first (fast path for older AC
        deployments). If HTTP /output/ returns Not Authorized (standard on Adobe
        Connect 11.2+ such as online4.tabrizu.ac.ir for student accounts), probes
        the room launch page for official RTMPS (`flvplayeras3app`) playback params.
        """
        http_auth_denied = False

        # 1. Probe the standard HTTP ZIP download endpoint
        try:
            with session.get(meeting.output_zip_url, headers={"Range": "bytes=0-1024"}, timeout=15) as r_zip:
                ctype = r_zip.headers.get("content-type", "").lower()

                if "zip" in ctype or "octet-stream" in ctype or "application/x-zip-compressed" in ctype:
                    clen = None
                    crange = r_zip.headers.get("content-range", "")
                    if "/" in crange and crange.split("/")[-1].isdigit():
                        clen = int(crange.split("/")[-1])
                    else:
                        clen_hdr = r_zip.headers.get("content-length")
                        clen = int(clen_hdr) if clen_hdr and clen_hdr.isdigit() else None
                    logger.info(f"Target identified: Full ZIP package available ({meeting.output_zip_url})")
                    return ProbeResult(
                        recording_type=RecordingType.ZIP_ARCHIVE,
                        download_url=meeting.output_zip_url,
                        content_length=clen,
                        title=meeting.meeting_id,
                    )

                text_preview = r_zip.raw.read(1024).decode("utf-8", errors="ignore").lower()
                if "not authorized" in text_preview:
                    http_auth_denied = True
        except Exception as e:
            logger.debug(f"Zip probe failed: {e}")

        # 2. Check if mainstream.xml is directly accessible over HTTP
        if not http_auth_denied:
            try:
                with session.get(meeting.mainstream_url, timeout=15) as r_xml:
                    xml_text = r_xml.text
                    if r_xml.status_code == 200 and ("<Message" in xml_text or "<root" in xml_text or "<stream" in xml_text):
                        logger.info("Target identified: Individual Component directory")
                        return ProbeResult(
                            recording_type=RecordingType.COMPONENT_DIR,
                            download_url=f"{meeting.room_url}/output/",
                            title=meeting.meeting_id,
                        )
                    elif "not authorized" in xml_text.lower():
                        http_auth_denied = True
            except Exception as e:
                logger.debug(f"Mainstream XML probe failed: {e}")

        # 3. Inspect the room launch page: supports Adobe Connect 11.2+ RTMPS playback
        #    even when HTTP /output/ is restricted to hosts/admins.
        try:
            launch_url = RecordingProbe._room_launch_url(meeting)
            with session.get(launch_url, timeout=15) as r_room:
                room_html = r_room.text
                rtmp_params, title = RecordingProbe.extract_rtmp_params_from_html(room_html)
                if rtmp_params:
                    logger.info(
                        f"Target identified: Adobe Connect RTMPS playback stream "
                        f"(sco-id={rtmp_params.get('sco-id', '?')}, appInstance={rtmp_params.get('appInstance')})"
                    )
                    return ProbeResult(
                        recording_type=RecordingType.RTMPS_STREAM,
                        download_url=launch_url,
                        title=title or meeting.meeting_id,
                        rtmp_params=rtmp_params,
                    )

                low = room_html.lower()
                if "<title>not found</title>" in low:
                    return ProbeResult(
                        recording_type=RecordingType.NOT_FOUND,
                        error_message="Recording room was not found on this server.",
                    )
                if (
                    "not authorized" in low
                    or "denied" in low
                    or "adobe connect central login" in low
                    or "<title>login</title>" in low
                    or http_auth_denied
                ):
                    return ProbeResult(
                        recording_type=RecordingType.AUTH_REQUIRED,
                        error_message="Session ticket invalid or expired. Refresh your LMS session.",
                    )
        except Exception as e:
            if http_auth_denied:
                return ProbeResult(
                    recording_type=RecordingType.AUTH_REQUIRED,
                    error_message="Authentication failed or session token has expired on the server.",
                )
            return ProbeResult(recording_type=RecordingType.UNKNOWN, error_message=str(e))

        if http_auth_denied:
            return ProbeResult(
                recording_type=RecordingType.AUTH_REQUIRED,
                error_message="Authentication failed or session token has expired on the server.",
            )

        return ProbeResult(
            recording_type=RecordingType.UNKNOWN,
            error_message="Unable to detect recording format. Check URL and session validity.",
        )
