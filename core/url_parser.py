import re
from dataclasses import dataclass
from urllib.parse import urlparse, parse_qs

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_meeting_id(raw: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", raw).strip("._")
    if not cleaned or cleaned in (".", ".."):
        raise ValueError(f"Invalid meeting identifier extracted from URL: {raw!r}")
    return cleaned


@dataclass
class ParsedMeetingURL:
    original_url: str
    scheme: str
    host: str
    port: int | None
    path: str
    meeting_id: str
    base_url: str        # e.g. https://online4.tabrizu.ac.ir
    room_url: str        # e.g. https://online4.tabrizu.ac.ir/pXXXXXXXXXXX
    session_token: str | None
    output_zip_url: str  # e.g. https://online4.tabrizu.ac.ir/pXXXXXXXXXXX/output/pXXXXXXXXXXX.zip?download=zip
    mainstream_url: str  # e.g. https://online4.tabrizu.ac.ir/pXXXXXXXXXXX/output/mainstream.xml


class URLParser:
    @staticmethod
    def parse(url: str) -> ParsedMeetingURL:
        """Parses and normalizes any Adobe Connect meeting or recording URL."""
        cleaned_url = url.strip()
        if not cleaned_url:
            raise ValueError("URL cannot be empty.")
        if not cleaned_url.startswith("http://") and not cleaned_url.startswith("https://"):
            cleaned_url = "https://" + cleaned_url

        parsed = urlparse(cleaned_url)
        scheme = (parsed.scheme or "https").lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"Unsupported URL scheme: {scheme!r}")
        host = (parsed.hostname or "").strip()
        if not host or "." not in host and host != "localhost":
            raise ValueError(f"Could not extract valid hostname from URL: {url}")
        port = parsed.port
        path = parsed.path.strip("/")

        # Parse query params for session tokens
        query_params = parse_qs(parsed.query)
        session_token = None
        for key in ["session", "ticket", "breeze", "BREEZESESSION", "token"]:
            if key in query_params and query_params[key][0].strip():
                session_token = query_params[key][0].strip()
                break

        # Strip system endpoints to find the base room path
        room_path_parts = []
        for p in path.split("/"):
            if not p or p in (".", ".."):
                continue
            if p in ["output", "launcher", "system"] or p.endswith(".zip") or p.endswith(".flv"):
                break
            room_path_parts.append(p)

        if not room_path_parts:
            raise ValueError(f"Could not extract meeting path from URL: {url}")

        raw_meeting_id = room_path_parts[-1]
        meeting_id = _sanitize_meeting_id(raw_meeting_id)
        room_path = "/".join(room_path_parts)

        # Build base URL and normalized room URL
        netloc = f"{host}:{port}" if port and port not in (80, 443) else host
        base_url = f"{scheme}://{netloc}"
        room_url = f"{base_url}/{room_path}"

        output_zip_url = f"{room_url}/output/{raw_meeting_id}.zip?download=zip"
        mainstream_url = f"{room_url}/output/mainstream.xml"

        return ParsedMeetingURL(
            original_url=cleaned_url,
            scheme=scheme,
            host=host,
            port=port,
            path=path,
            meeting_id=meeting_id,
            base_url=base_url,
            room_url=room_url,
            session_token=session_token,
            output_zip_url=output_zip_url,
            mainstream_url=mainstream_url,
        )
