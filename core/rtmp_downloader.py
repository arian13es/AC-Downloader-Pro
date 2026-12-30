"""Pure-Python RTMPS/RTMP downloader for Adobe Connect 11.2+ (`flvplayeras3app`).

Modern Adobe Connect deployments (such as Tabriz University LMS `online4.tabrizu.ac.ir`,
running Adobe Connect 11.2.0) restrict direct HTTP access to `/<id>/output/*.zip` and
`/<id>/output/mainstream.xml` for student (`view`-only) accounts while granting full
authorized playback through the official `flvplayeras3app` RTMPS service using the
one-time `ticket` embedded in the room launch HTML.

This module speaks the official RTMP/AMF0 protocol over stdlib `ssl` + `socket`:
  1. Connects to `flvplayeras3app/{appInstance}` with `ticket` and waits for `loginHandler`.
  2. Burst-downloads `mainstream` (`reset=3`) to recover duration, A/V stream schedule,
     document descriptors, and Share-pod IDs, synthesizing a standard `mainstream.xml`.
  3. Burst-downloads each `ftcontent{pod_id}` (`reset=3`) to recover PDF and PowerPoint
     (`setPptLoaderSo`) slide navigation events, synthesizing `ftcontent{pod_id}.xml`.
  4. Burst-downloads every A/V stream (`reset=1` + large `SetBufferLength`) into valid
     `.flv` files with exact millisecond timestamps at full TCP link speed.
"""

from __future__ import annotations

import re
import socket
import ssl
import struct
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Optional
from xml.sax.saxutils import escape as xml_escape

from core.config import AppConfig, DEFAULT_CONFIG
from core.probe import RecordingProbe
from core.session import HTTPSession
from core.url_parser import ParsedMeetingURL
from utils.logger import logger


# ---------------------------------------------------------------------------
# AMF0 codec (minimal, complete for Adobe Connect RTMP commands & playEvents)
# ---------------------------------------------------------------------------

def _amf0_num(val: float) -> bytes:
    return b"\x00" + struct.pack(">d", float(val))


def _amf0_bool(val: bool) -> bytes:
    return b"\x01" + (b"\x01" if val else b"\x00")


def _amf0_str(val: str) -> bytes:
    encoded = val.encode("utf-8")
    if len(encoded) > 0xFFFF:
        return b"\x0c" + struct.pack(">I", len(encoded)) + encoded
    return b"\x02" + struct.pack(">H", len(encoded)) + encoded


def _amf0_obj(mapping: dict[str, Any]) -> bytes:
    out = bytearray(b"\x03")
    for k, v in mapping.items():
        kb = k.encode("utf-8")
        out.extend(struct.pack(">H", len(kb)))
        out.extend(kb)
        if isinstance(v, bool):
            out.extend(_amf0_bool(v))
        elif isinstance(v, (int, float)):
            out.extend(_amf0_num(v))
        elif isinstance(v, str):
            out.extend(_amf0_str(v))
        elif v is None:
            out.append(0x05)
        elif isinstance(v, dict):
            out.extend(_amf0_obj(v))
        else:
            out.extend(_amf0_str(str(v)))
    out.extend(b"\x00\x00\x09")
    return bytes(out)


def decode_amf0_value(buf: bytes, off: int = 0, refs: list | None = None) -> tuple[Any, int]:
    """Decodes a single AMF0 value starting at `off`, returning `(value, next_offset)`."""
    if refs is None:
        refs = []
    if off >= len(buf):
        raise ValueError("Truncated AMF0 buffer")
    marker = buf[off]
    off += 1

    if marker == 0x00:  # Number
        if off + 8 > len(buf):
            raise ValueError("Truncated AMF0 number")
        return struct.unpack(">d", buf[off:off + 8])[0], off + 8
    if marker == 0x01:  # Boolean
        if off + 1 > len(buf):
            raise ValueError("Truncated AMF0 bool")
        return bool(buf[off]), off + 1
    if marker == 0x02:  # String
        if off + 2 > len(buf):
            raise ValueError("Truncated AMF0 string len")
        n = struct.unpack(">H", buf[off:off + 2])[0]
        off += 2
        return buf[off:off + n].decode("utf-8", errors="ignore"), off + n
    if marker == 0x03:  # Object
        obj: dict[str, Any] = {}
        refs.append(obj)
        while off + 2 < len(buf):
            kl = struct.unpack(">H", buf[off:off + 2])[0]
            if kl == 0 and buf[off + 2] == 0x09:
                return obj, off + 3
            k = buf[off + 2:off + 2 + kl].decode("utf-8", errors="ignore")
            v, off = decode_amf0_value(buf, off + 2 + kl, refs)
            obj[k] = v
        return obj, off
    if marker in (0x05, 0x06):  # Null / Undefined
        return None, off
    if marker == 0x07:  # Reference
        if off + 2 > len(buf):
            raise ValueError("Truncated AMF0 reference")
        idx = struct.unpack(">H", buf[off:off + 2])[0]
        return (refs[idx] if idx < len(refs) else None), off + 2
    if marker == 0x08:  # ECMA Array
        off += 4  # approximate count
        obj = {}
        refs.append(obj)
        while off + 2 < len(buf):
            kl = struct.unpack(">H", buf[off:off + 2])[0]
            if kl == 0 and buf[off + 2] == 0x09:
                return obj, off + 3
            k = buf[off + 2:off + 2 + kl].decode("utf-8", errors="ignore")
            v, off = decode_amf0_value(buf, off + 2 + kl, refs)
            obj[k] = v
        return obj, off
    if marker == 0x0A:  # Strict Array
        if off + 4 > len(buf):
            raise ValueError("Truncated AMF0 array len")
        cnt = struct.unpack(">I", buf[off:off + 4])[0]
        off += 4
        arr: list[Any] = []
        refs.append(arr)
        for _ in range(cnt):
            v, off = decode_amf0_value(buf, off, refs)
            arr.append(v)
        return arr, off
    if marker == 0x0B:  # Date
        if off + 10 > len(buf):
            raise ValueError("Truncated AMF0 date")
        return struct.unpack(">d", buf[off:off + 8])[0], off + 10
    if marker in (0x0C, 0x0F):  # Long String / XML Document
        if off + 4 > len(buf):
            raise ValueError("Truncated AMF0 long string")
        n = struct.unpack(">I", buf[off:off + 4])[0]
        off += 4
        return buf[off:off + n].decode("utf-8", errors="ignore"), off + n
    if marker == 0x10:  # Typed Object
        if off + 2 > len(buf):
            raise ValueError("Truncated AMF0 typed object")
        cl = struct.unpack(">H", buf[off:off + 2])[0]
        off += 2 + cl
        obj = {}
        refs.append(obj)
        while off + 2 < len(buf):
            kl = struct.unpack(">H", buf[off:off + 2])[0]
            if kl == 0 and buf[off + 2] == 0x09:
                return obj, off + 3
            k = buf[off + 2:off + 2 + kl].decode("utf-8", errors="ignore")
            v, off = decode_amf0_value(buf, off + 2 + kl, refs)
            obj[k] = v
        return obj, off
    raise ValueError(f"Unsupported AMF0 marker: 0x{marker:02x}")


def decode_amf0_stream(buf: bytes) -> list[Any]:
    """Decodes all sequential AMF0 values in a message payload."""
    out: list[Any] = []
    refs: list[Any] = []
    off = 0
    while off < len(buf):
        try:
            val, off = decode_amf0_value(buf, off, refs)
            out.append(val)
        except Exception:
            break
    return out


# ---------------------------------------------------------------------------
# Low-level RTMP/RTMPS connection
# ---------------------------------------------------------------------------

class _RTMPConnection:
    """Minimal, reliable RTMP/RTMPS client supporting chunk demuxing and burst VOD playback."""

    def __init__(
        self,
        host: str,
        port: int,
        use_tls: bool = True,
        verify_ssl: bool = False,
        timeout: float = 20.0,
        cancel_event: Optional[threading.Event] = None,
    ):
        self.host = host
        self.port = port
        self.use_tls = use_tls
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self.cancel_event = cancel_event

        self.sock: socket.socket | None = None
        self.in_chunk_size = 128
        self.out_chunk_size = 128
        self.cs_state: dict[int, dict[str, Any]] = {}
        self.buf = bytearray()
        self.bytes_read = 0
        self.last_ack = 0
        self.peer_window_ack = 2_500_000

    def connect_socket(self, retries: int = 3) -> None:
        last_exc: Exception | None = None
        for attempt in range(max(0, retries) + 1):
            self._check_cancel()
            raw: socket.socket | None = None
            try:
                raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
                if self.use_tls:
                    ctx = ssl.create_default_context()
                    if not self.verify_ssl:
                        ctx.check_hostname = False
                        ctx.verify_mode = ssl.CERT_NONE
                    self.sock = ctx.wrap_socket(raw, server_hostname=self.host)
                else:
                    self.sock = raw
                # Use short read timeout internally so cancel_event is responsive
                self.sock.settimeout(2.0)
                return
            except (ssl.SSLError, OSError, TimeoutError) as e:
                last_exc = e
                if raw is not None:
                    try:
                        raw.close()
                    except Exception:
                        pass
                if attempt < retries:
                    logger.debug(f"RTMPS socket/TLS connect retry ({attempt + 1}/{retries}) after: {e}")
                    time.sleep(1.0 * (attempt + 1))
        raise last_exc or OSError(f"Failed to connect to {self.host}:{self.port}")

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def __enter__(self) -> "_RTMPConnection":
        self.connect_socket()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _check_cancel(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            from core.engine import JobCancelled
            raise JobCancelled("Cancellation requested by user.")

    def recv_exact(self, n: int) -> bytes:
        assert self.sock is not None
        deadline = time.monotonic() + self.timeout
        while len(self.buf) < n:
            self._check_cancel()
            try:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise EOFError("RTMP server closed connection")
                self.buf.extend(chunk)
                self.bytes_read += len(chunk)
                deadline = time.monotonic() + self.timeout
            except socket.timeout:
                if time.monotonic() >= deadline:
                    raise TimeoutError("RTMP read timed out")
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def handshake(self) -> None:
        assert self.sock is not None
        # Standard RTMP v3 handshake (C0+C1 -> S0+S1+S2 -> C2)
        c0c1 = (b"\x03" + b"\x00" * 8 + bytes(range(256)) * 6)[:1537]
        self.sock.sendall(c0c1)
        s0 = self.recv_exact(1)
        if s0 != b"\x03":
            raise RuntimeError(f"Unexpected RTMP handshake version: {s0!r}")
        s1 = self.recv_exact(1536)
        _s2 = self.recv_exact(1536)
        self.sock.sendall(s1)

    def send_msg(self, csid: int, msg_type: int, msid: int, payload: bytes, ts: int = 0) -> None:
        assert self.sock is not None
        ext_ts = b""
        hdr_ts = ts
        if ts >= 0xFFFFFF:
            hdr_ts = 0xFFFFFF
            ext_ts = struct.pack(">I", ts & 0xFFFFFFFF)

        hdr = (
            bytes([csid & 0x3F])
            + hdr_ts.to_bytes(3, "big")
            + len(payload).to_bytes(3, "big")
            + bytes([msg_type])
            + msid.to_bytes(4, "little")
            + ext_ts
        )
        out = bytearray()
        first = True
        step = self.out_chunk_size
        for i in range(0, max(1, len(payload)), step):
            if first:
                out.extend(hdr)
                first = False
            else:
                out.append(0xC0 | (csid & 0x3F))
                if ext_ts:
                    out.extend(ext_ts)
            out.extend(payload[i:i + step])
        self.sock.sendall(bytes(out))

    def read_msg(self) -> tuple[int, int, int, bytes]:
        """Reads the next complete RTMP message, returning `(msg_type, timestamp_ms, msid, payload)`."""
        while True:
            b0 = self.recv_exact(1)[0]
            fmt = (b0 >> 6) & 3
            csid = b0 & 0x3F
            if csid == 0:
                csid = 64 + self.recv_exact(1)[0]
            elif csid == 1:
                b = self.recv_exact(2)
                csid = 64 + b[0] + 256 * b[1]

            st = self.cs_state.setdefault(
                csid,
                {"ts": 0, "delta": 0, "len": 0, "type": 0, "msid": 0, "ext": False, "buf": bytearray()},
            )

            if fmt == 0:
                h = self.recv_exact(11)
                raw_ts = int.from_bytes(h[0:3], "big")
                st["len"] = int.from_bytes(h[3:6], "big")
                st["type"] = h[6]
                st["msid"] = int.from_bytes(h[7:11], "little")
                st["ext"] = raw_ts == 0xFFFFFF
                st["ts"] = int.from_bytes(self.recv_exact(4), "big") if st["ext"] else raw_ts
                st["delta"] = 0
            elif fmt == 1:
                h = self.recv_exact(7)
                raw_delta = int.from_bytes(h[0:3], "big")
                st["len"] = int.from_bytes(h[3:6], "big")
                st["type"] = h[6]
                st["ext"] = raw_delta == 0xFFFFFF
                st["delta"] = int.from_bytes(self.recv_exact(4), "big") if st["ext"] else raw_delta
                if not st["buf"]:
                    st["ts"] += st["delta"]
            elif fmt == 2:
                h = self.recv_exact(3)
                raw_delta = int.from_bytes(h[0:3], "big")
                st["ext"] = raw_delta == 0xFFFFFF
                st["delta"] = int.from_bytes(self.recv_exact(4), "big") if st["ext"] else raw_delta
                if not st["buf"]:
                    st["ts"] += st["delta"]
            else:
                if st["ext"]:
                    ext_val = int.from_bytes(self.recv_exact(4), "big")
                    if not st["buf"]:
                        st["ts"] = ext_val if st["delta"] == 0 else st["ts"] + ext_val
                elif not st["buf"]:
                    st["ts"] += st["delta"]

            rem = st["len"] - len(st["buf"])
            if rem > 0:
                st["buf"].extend(self.recv_exact(min(rem, self.in_chunk_size)))

            # Periodic RTMP Acknowledgement so AMS keeps bursting at max speed
            if self.bytes_read - self.last_ack >= max(512_000, self.peer_window_ack // 2):
                self.last_ack = self.bytes_read
                self.send_msg(2, 3, 0, struct.pack(">I", self.bytes_read & 0xFFFFFFFF))

            if len(st["buf"]) >= st["len"]:
                payload = bytes(st["buf"])
                st["buf"].clear()
                mtype = st["type"]
                if mtype == 1 and len(payload) >= 4:
                    self.in_chunk_size = int.from_bytes(payload[:4], "big")
                    continue
                if mtype == 5 and len(payload) >= 4:
                    self.peer_window_ack = max(250_000, int.from_bytes(payload[:4], "big"))
                    continue
                if mtype == 4 and len(payload) >= 6:
                    ev = int.from_bytes(payload[:2], "big")
                    if ev == 6:  # PingRequest -> PingResponse
                        self.send_msg(2, 4, 0, struct.pack(">H", 7) + payload[2:])
                        continue
                return mtype, st["ts"], st["msid"], payload

    def connect_app(self, app: str, tc_url: str, ticket: str) -> int:
        """Performs RTMP connect + waits for Adobe Connect loginHandler + createStream."""
        self.handshake()
        conn_payload = (
            _amf0_str("connect")
            + _amf0_num(1)
            + _amf0_obj(
                {
                    "app": app,
                    "flashVer": "LNX 9,0,124,2",
                    "tcUrl": tc_url,
                    "fpad": False,
                    "capabilities": 15,
                    "audioCodecs": 4071,
                    "videoCodecs": 252,
                    "videoFunction": 1,
                }
            )
            + _amf0_str(ticket)
        )
        self.send_msg(3, 20, 0, conn_payload)

        # Wait for Adobe Connect's async `loginHandler` RPC confirming authorization
        login_ok = False
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            mtype, _, _, payload = self.read_msg()
            if mtype != 20:
                continue
            vals = decode_amf0_stream(payload)
            if not vals:
                continue
            cmd = vals[0]
            if cmd == "_error":
                raise RuntimeError(f"RTMP connect rejected: {vals}")
            if cmd == "loginHandler":
                info = vals[3] if len(vals) > 3 and isinstance(vals[3], dict) else {}
                status = str(info.get("command", "")).lower()
                if status and status != "accepted":
                    raise RuntimeError(f"Adobe Connect loginHandler rejected: {info}")
                login_ok = True
                break

        if not login_ok:
            raise TimeoutError("Timed out waiting for Adobe Connect loginHandler")

        # Set large Window Ack Size and create a media stream
        self.send_msg(2, 5, 0, struct.pack(">I", 10_000_000))
        self.send_msg(3, 20, 0, _amf0_str("createStream") + _amf0_num(2) + b"\x05")

        while True:
            mtype, _, _, payload = self.read_msg()
            if mtype != 20:
                continue
            vals = decode_amf0_stream(payload)
            if len(vals) >= 4 and vals[0] == "_result" and vals[1] == 2:
                return int(vals[3])
            if vals and vals[0] == "_error":
                raise RuntimeError(f"createStream failed: {vals}")


# ---------------------------------------------------------------------------
# FLV writer helper
# ---------------------------------------------------------------------------

def _write_flv_tag(fh, tag_type: int, ts_ms: int, payload: bytes) -> None:
    dlen = len(payload)
    ts_low = ts_ms & 0xFFFFFF
    ts_ext = (ts_ms >> 24) & 0xFF
    header = (
        bytes([tag_type])
        + dlen.to_bytes(3, "big")
        + ts_low.to_bytes(3, "big")
        + bytes([ts_ext, 0, 0, 0])
    )
    fh.write(header)
    fh.write(payload)
    fh.write(struct.pack(">I", 11 + dlen))


# ---------------------------------------------------------------------------
# XML synthesis (bridges RTMPS AMF0 events into existing XML parsers seamlessly)
# ---------------------------------------------------------------------------

def _build_mainstream_xml(
    duration_sec: float,
    stream_starts: dict[str, int],
    stream_stops: dict[str, int],
    ct_descriptors: dict[str, dict[str, str]],
) -> str:
    """Synthesizes a standard mainstream.xml understood by TimelineParser & slide_timeline."""
    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<root>"]
    if duration_sec > 0:
        lines.append(f'  <Message time="0"><duration>{duration_sec:.3f}</duration></Message>')

    for sname in sorted(stream_starts):
        st = stream_starts[sname]
        esc_name = xml_escape(sname)
        lines.append(
            f'  <Message time="{st}"><Array><Object>'
            f"<startTime>{st}</startTime>"
            f"<streamName>/{esc_name}</streamName>"
            f"</Object></Array><Method>streamAdded</Method></Message>"
        )
        if sname in stream_stops and stream_stops[sname] > st:
            stop = stream_stops[sname]
            lines.append(
                f'  <Message time="{stop}"><Array><Object>'
                f"<startTime>{st}</startTime>"
                f"<streamName>/{esc_name}</streamName>"
                f"</Object></Array><Method>streamRemoved</Method></Message>"
            )

    for ct_id, desc in sorted(ct_descriptors.items(), key=lambda kv: str(kv[0])):
        esc_ct = xml_escape(str(ct_id))
        dd_parts = []
        for field in (
            "id",
            "name",
            "playbackContentOutputPath",
            "contentOutputPath",
            "downloadUrl",
            "originatingSco",
            "scoID",
        ):
            val = desc.get(field, "")
            if val:
                dd_parts.append(f"<{field}>{xml_escape(str(val))}</{field}>")
        if not dd_parts:
            continue
        lines.append(
            f'  <Message time="0">ContentManagerId_Mainstream'
            f"<name>{esc_ct}</name><newValue>"
            f"<ctID>{esc_ct}</ctID>"
            f"<documentDescriptor>{''.join(dd_parts)}</documentDescriptor>"
            f"</newValue></Message>"
        )

    lines.append("</root>")
    return "\n".join(lines) + "\n"


def _build_ftcontent_xml(nav_events: list[tuple[int, str, str, str]]) -> str:
    """Synthesizes an ftcontent*.xml understood by core.slide_timeline.parse_slide_schedule."""
    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<root>"]
    for time_ms, method, name, val in nav_events:
        esc_m = xml_escape(method)
        esc_n = xml_escape(name)
        esc_v = xml_escape(val)
        lines.append(
            f'  <Message time="{time_ms}"><Method>{esc_m}</Method>'
            f"<name>{esc_n}</name><newValue>{esc_v}</newValue></Message>"
        )
    lines.append("</root>")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# High-level Adobe Connect 11.2+ RTMPS Recording Downloader
# ---------------------------------------------------------------------------

class RTMPSRecordingDownloader:
    """Downloads complete Adobe Connect recordings via official `flvplayeras3app` RTMPS."""

    def __init__(
        self,
        session: HTTPSession,
        config: AppConfig = DEFAULT_CONFIG,
        cancel_event: Optional[threading.Event] = None,
    ):
        self.session = session
        self.config = config
        self.cancel_event = cancel_event

    @staticmethod
    def parse_rtmp_endpoint(rtmp_params: dict[str, str], fallback_host: str) -> tuple[bool, str, int, str, str]:
        """Builds `(use_tls, host, port, app, tc_url)` from room `swfUrl` parameters."""
        con_strings = rtmp_params.get("conStrings", "")
        first_con = con_strings.split(",")[0].strip() if con_strings else ""
        app_instance = rtmp_params["appInstance"]

        use_tls = True
        host = fallback_host
        port = 2443
        app_prefix = ""

        if first_con:
            # Example: rtmps://online4.tabrizu.ac.ir:2443/?rtmp://localhost:8506/
            m = re.match(r"^(rtmps?|rtmpts?)://([^:/]+)(?::(\d+))?(/(.*))?$", first_con, re.IGNORECASE)
            if m:
                proto = m.group(1).lower()
                use_tls = proto in ("rtmps", "rtmpts")
                host = m.group(2)
                port = int(m.group(3)) if m.group(3) else (443 if use_tls else 1935)
                app_prefix = (m.group(5) or "").lstrip("/")

        app = f"{app_prefix}flvplayeras3app/{app_instance}"
        scheme = "rtmps" if use_tls else "rtmp"
        tc_url = f"{scheme}://{host}:{port}/{app}"
        return use_tls, host, port, app, tc_url

    def _refresh_rtmp_params(self, meeting: ParsedMeetingURL) -> dict[str, str]:
        launch_url = RecordingProbe._room_launch_url(meeting)
        with self.session.get(launch_url, timeout=15) as r:
            params, _ = RecordingProbe.extract_rtmp_params_from_html(r.text)
        if not params:
            raise RuntimeError("Could not refresh RTMPS playback ticket from room page.")
        return params

    def _fetch_mainstream_metadata(
        self, conn: _RTMPConnection, msid: int
    ) -> tuple[float, dict[str, int], dict[str, int], dict[str, dict[str, str]], list[str]]:
        """Burst-downloads `mainstream` (reset=3) and extracts timeline & descriptor metadata."""
        conn.send_msg(2, 4, 0, struct.pack(">HII", 3, msid, 72_000_000))
        play_msg = (
            _amf0_str("play")
            + _amf0_num(0)
            + b"\x05"
            + _amf0_str("mainstream")
            + _amf0_num(0)
            + _amf0_num(-1)
            + _amf0_num(3)
        )
        conn.send_msg(8, 20, msid, play_msg)

        duration_sec = 0.0
        stream_starts: dict[str, int] = {}
        stream_stops: dict[str, int] = {}
        ct_descriptors: dict[str, dict[str, str]] = {}
        content_pod_ids: set[str] = set()
        started = False

        def handle_data_payload(pl: bytes) -> None:
            nonlocal duration_sec
            vals = decode_amf0_stream(pl)
            if not vals:
                return
            head = vals[0]
            if head == "onMetaData" and len(vals) >= 2 and isinstance(vals[1], dict):
                dur = vals[1].get("duration")
                if isinstance(dur, (int, float)) and dur > duration_sec:
                    duration_sec = float(dur)
                return

            if head != "playEvent" or len(vals) < 3:
                return

            meta = vals[1] if isinstance(vals[1], dict) else {}
            target = str(meta.get("name", ""))
            ev_time = int(meta.get("time", 0) or 0)
            method = vals[2]
            args = vals[3] if len(vals) > 3 else None

            # 1. Media stream lifecycle events
            if target == "StreamManagerId_Mainstream" and method in ("streamAdded", "streamRemoved"):
                items = args if isinstance(args, list) else [args]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    raw_name = str(item.get("streamName", "")).strip().lstrip("/")
                    if not raw_name:
                        continue
                    st = item.get("startTime")
                    st_ms = int(st) if isinstance(st, (int, float)) else ev_time
                    if method == "streamAdded":
                        if raw_name not in stream_starts or st_ms < stream_starts[raw_name]:
                            stream_starts[raw_name] = st_ms
                    else:
                        if raw_name not in stream_starts:
                            stream_starts[raw_name] = st_ms
                        stream_stops[raw_name] = max(stream_stops.get(raw_name, 0), ev_time)
                return

            # 2. ContentManager document registry
            if target == "ContentManagerId_Mainstream" and method == "setContentSo" and isinstance(args, list):
                for change in args:
                    if not isinstance(change, dict):
                        continue
                    nv = change.get("newValue")
                    if not isinstance(nv, dict):
                        continue
                    dd = nv.get("documentDescriptor")
                    if not isinstance(dd, dict):
                        continue
                    ct_val = nv.get("ctID", change.get("name"))
                    if ct_val is None:
                        continue
                    ct_key = str(int(ct_val)) if isinstance(ct_val, (int, float)) else str(ct_val)
                    desc_clean: dict[str, str] = {}
                    for f in (
                        "id",
                        "name",
                        "playbackContentOutputPath",
                        "contentOutputPath",
                        "downloadUrl",
                        "originatingSco",
                        "scoID",
                    ):
                        val = dd.get(f)
                        if val is not None and str(val).strip():
                            desc_clean[f] = str(val).strip()
                    if desc_clean:
                        ct_descriptors[ct_key] = desc_clean
                return

            # 3. Share pod discovery (FtContent pods -> ftcontent{pod_id} streams)
            if target == "podManagerSerialized" and isinstance(method, dict):
                pods = method.get("pods")
                if isinstance(pods, dict):
                    for pid, pinfo in pods.items():
                        if isinstance(pinfo, dict) and pinfo.get("type") == "FtContent":
                            content_pod_ids.add(str(pid))

        while True:
            mtype, _, _, payload = conn.read_msg()
            if mtype == 20:
                if b"NetStream.Play.Start" in payload:
                    started = True
                elif started and (b"NetStream.Play.Stop" in payload or b"NetStream.Play.Complete" in payload):
                    break
                elif b"NetStream.Play.Failed" in payload or b"StreamNotFound" in payload:
                    raise RuntimeError(f"Failed to play mainstream over RTMPS: {payload[:160]!r}")
            elif mtype == 18:
                handle_data_payload(payload)
            elif mtype == 22:
                off = 0
                while off + 11 <= len(payload):
                    st_type = payload[off]
                    st_len = int.from_bytes(payload[off + 1:off + 4], "big")
                    if st_type == 18:
                        handle_data_payload(payload[off + 11:off + 11 + st_len])
                    off += 11 + st_len + 4

        return duration_sec, stream_starts, stream_stops, ct_descriptors, sorted(content_pod_ids)

    def _fetch_ftcontent_events(
        self, conn: _RTMPConnection, msid: int, stream_name: str
    ) -> list[tuple[int, str, str, str]]:
        """Burst-downloads an `ftcontent*` pod stream (reset=3) and extracts slide navigation beats."""
        conn.send_msg(2, 4, 0, struct.pack(">HII", 3, msid, 72_000_000))
        play_msg = (
            _amf0_str("play")
            + _amf0_num(0)
            + b"\x05"
            + _amf0_str(stream_name)
            + _amf0_num(0)
            + _amf0_num(-1)
            + _amf0_num(3)
        )
        conn.send_msg(8, 20, msid, play_msg)

        nav_events: list[tuple[int, str, str, str]] = []
        started = False

        def handle_data(pl: bytes) -> None:
            vals = decode_amf0_stream(pl)
            if not vals or vals[0] != "playEvent" or len(vals) < 4:
                return
            meta = vals[1] if isinstance(vals[1], dict) else {}
            ev_time = int(meta.get("time", 0) or 0)
            method = str(vals[2])
            if method not in ("setContentSo", "setPdfContentSo", "setPptLoaderSo"):
                return
            args = vals[3]
            if not isinstance(args, list):
                return
            for change in args:
                if not isinstance(change, dict):
                    continue
                cname = str(change.get("name", ""))
                nval = change.get("newValue")
                if nval is None:
                    continue
                if cname == "ctID":
                    sval = str(int(nval)) if isinstance(nval, (int, float)) else str(nval)
                    nav_events.append((ev_time, method, "ctID", sval))
                elif cname == "memento":
                    nav_events.append((ev_time, method, "memento", str(nval)))
                elif cname in ("slideIndex", "anyChangeSlideIndex"):
                    if isinstance(nval, (int, float)):
                        nav_events.append((ev_time, method, cname, str(int(nval))))
                    elif str(nval).strip().isdigit():
                        nav_events.append((ev_time, method, cname, str(nval).strip()))

        while True:
            mtype, _, _, payload = conn.read_msg()
            if mtype == 20:
                if b"NetStream.Play.Start" in payload:
                    started = True
                elif started and (b"NetStream.Play.Stop" in payload or b"NetStream.Play.Complete" in payload):
                    break
                elif b"NetStream.Play.Failed" in payload or b"StreamNotFound" in payload:
                    return []
            elif mtype == 18:
                handle_data(payload)
            elif mtype == 22:
                off = 0
                while off + 11 <= len(payload):
                    st_type = payload[off]
                    st_len = int.from_bytes(payload[off + 1:off + 4], "big")
                    if st_type == 18:
                        handle_data(payload[off + 11:off + 11 + st_len])
                    off += 11 + st_len + 4

        return nav_events

    def _download_media_flv(
        self,
        conn: _RTMPConnection,
        msid: int,
        stream_name: str,
        dest_path: Path,
        progress_cb: Optional[Callable[[int, int, float], None]] = None,
    ) -> int:
        """Burst-downloads a single A/V stream into a valid `.flv` file.

        Adobe Media Server 5 caps each RTMP VOD `play()` burst at ~3600s (1 hour)
        and emits User Control event `31` (BufferEmpty) without `StreamEOF` when
        the file is longer. When that happens with `last_ts < meta_dur`, we
        transparently issue continuation `play(stream, start_ms, -1, 1)` requests
        until the entire stream reaches EOF.
        """
        tmp_path = dest_path.with_suffix(".flv.part")
        has_audio = False
        has_video = False
        media_tags = 0
        bytes_written = 0
        meta_dur_ms = 0
        last_written_ts = -1
        t_dl = time.monotonic()
        last_report = t_dl
        chunk_base_ms = 0
        max_chunks = 24  # safety bound (24+ hours)

        try:
            with open(tmp_path, "wb") as fh:
                # 9-byte FLV header + PreviousTagSize0 (flags byte patched on close)
                fh.write(b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00")
                bytes_written = 13

                for chunk_idx in range(max_chunks):
                    conn.send_msg(2, 4, 0, struct.pack(">HII", 3, msid, 72_000_000))
                    play_msg = (
                        _amf0_str("play")
                        + _amf0_num(0)
                        + b"\x05"
                        + _amf0_str(stream_name)
                        + _amf0_num(chunk_base_ms)
                        + _amf0_num(-1)
                        + _amf0_num(1)
                    )
                    conn.send_msg(8, 20, msid, play_msg)

                    started = False
                    chunk_media_tags = 0
                    chunk_eof = False
                    chunk_buffer_empty = False
                    chunk_max_abs_ts = chunk_base_ms
                    seen_eof_after_start = False

                    while True:
                        mtype, ts, _, payload = conn.read_msg()
                        if mtype == 20:
                            if b"NetStream.Play.Start" in payload:
                                started = True
                                conn.send_msg(2, 4, 0, struct.pack(">HII", 3, msid, 72_000_000))
                            elif started and (b"NetStream.Play.Stop" in payload or b"NetStream.Play.Complete" in payload):
                                chunk_eof = True
                                break
                            elif b"NetStream.Play.Failed" in payload or b"StreamNotFound" in payload:
                                if chunk_idx == 0:
                                    logger.debug(f"RTMPS stream unavailable: {stream_name}")
                                    return 0
                                chunk_eof = True
                                break
                        elif mtype == 4 and len(payload) >= 2:
                            ev = int.from_bytes(payload[:2], "big")
                            if started and ev == 1:  # StreamEOF
                                seen_eof_after_start = True
                                chunk_eof = True
                                break
                            if started and ev == 31:  # BufferEmpty (AMS ~3600s burst cap)
                                chunk_buffer_empty = True
                                break
                        elif mtype == 8:
                            abs_ts = chunk_base_ms + ts
                            if abs_ts > chunk_max_abs_ts:
                                chunk_max_abs_ts = abs_ts
                            if chunk_idx == 0 or abs_ts > last_written_ts:
                                has_audio = True
                                media_tags += 1
                                chunk_media_tags += 1
                                _write_flv_tag(fh, 8, abs_ts, payload)
                                bytes_written += 15 + len(payload)
                                if abs_ts > last_written_ts:
                                    last_written_ts = abs_ts
                        elif mtype == 9:
                            abs_ts = chunk_base_ms + ts
                            if abs_ts > chunk_max_abs_ts:
                                chunk_max_abs_ts = abs_ts
                            if chunk_idx == 0 or abs_ts > last_written_ts:
                                has_video = True
                                media_tags += 1
                                chunk_media_tags += 1
                                _write_flv_tag(fh, 9, abs_ts, payload)
                                bytes_written += 15 + len(payload)
                                if abs_ts > last_written_ts:
                                    last_written_ts = abs_ts
                        elif mtype == 18:
                            if b"|RtmpSampleAccess" in payload[:30] or b"onStatus" in payload[:20]:
                                continue
                            if chunk_idx == 0 and meta_dur_ms == 0 and b"onMetaData" in payload[:20]:
                                vals = decode_amf0_stream(payload)
                                if vals and vals[0] == "onMetaData" and len(vals) >= 2 and isinstance(vals[1], dict):
                                    dur_val = vals[1].get("duration")
                                    if isinstance(dur_val, (int, float)) and dur_val > 0:
                                        meta_dur_ms = int(dur_val * 1000)
                            if chunk_idx > 0 and b"onMetaData" in payload[:20]:
                                continue
                            abs_ts = chunk_base_ms + ts
                            if chunk_idx == 0 or abs_ts > last_written_ts:
                                _write_flv_tag(fh, 18, abs_ts, payload)
                                bytes_written += 15 + len(payload)
                        elif mtype == 22:
                            off = 0
                            while off + 11 <= len(payload):
                                st_type = payload[off]
                                st_len = int.from_bytes(payload[off + 1:off + 4], "big")
                                st_ts = int.from_bytes(payload[off + 4:off + 7], "big") | (payload[off + 7] << 24)
                                abs_ts = chunk_base_ms + st_ts
                                sub = payload[off + 11:off + 11 + st_len]
                                if st_type in (8, 9):
                                    if abs_ts > chunk_max_abs_ts:
                                        chunk_max_abs_ts = abs_ts
                                    if chunk_idx == 0 or abs_ts > last_written_ts:
                                        if st_type == 8:
                                            has_audio = True
                                        else:
                                            has_video = True
                                        media_tags += 1
                                        chunk_media_tags += 1
                                        _write_flv_tag(fh, st_type, abs_ts, sub)
                                        bytes_written += 15 + len(sub)
                                        if abs_ts > last_written_ts:
                                            last_written_ts = abs_ts
                                elif st_type == 18 and b"|RtmpSampleAccess" not in sub[:30] and b"onStatus" not in sub[:20]:
                                    if chunk_idx == 0 or abs_ts > last_written_ts:
                                        _write_flv_tag(fh, 18, abs_ts, sub)
                                        bytes_written += 15 + len(sub)
                                off += 11 + st_len + 4

                        now = time.monotonic()
                        if progress_cb and now - last_report >= 0.4:
                            last_report = now
                            speed = bytes_written / max(0.01, now - t_dl)
                            progress_cb(bytes_written, max(meta_dur_ms, last_written_ts, 0), speed)

                    if chunk_eof and not chunk_buffer_empty:
                        break
                    if chunk_buffer_empty:
                        # If we already reached the reported end of stream (or got no new media), stop.
                        if meta_dur_ms > 0 and chunk_max_abs_ts >= meta_dur_ms - 2000:
                            break
                        if chunk_media_tags == 0 or chunk_max_abs_ts <= chunk_base_ms + 1000:
                            break
                        if meta_dur_ms == 0:
                            break
                        next_start = chunk_max_abs_ts
                        logger.info(
                            f"RTMPS '{stream_name}' hit AMS burst cap at {next_start / 1000:.1f}s / "
                            f"{meta_dur_ms / 1000:.1f}s; continuing from {next_start / 1000:.1f}s..."
                        )
                        chunk_base_ms = next_start
                        continue
                    if seen_eof_after_start:
                        break
                    break

                # Patch FLV flags byte cleanly (bit 0 = video, bit 2 = audio)
                flags = (0x04 if has_audio else 0) | (0x01 if has_video else 0)
                fh.seek(4)
                fh.write(bytes([flags]))

            if media_tags == 0:
                tmp_path.unlink(missing_ok=True)
                return 0
            tmp_path.replace(dest_path)
            return bytes_written
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def download_recording(
        self,
        meeting: ParsedMeetingURL,
        rtmp_params: dict[str, str],
        progress_callback: Optional[Callable[[int, int, float], None]] = None,
    ) -> Path | None:
        """Downloads all recording streams & metadata over RTMPS into an `unpacked` directory."""
        target_dir = self.config.temp_dir / f"rec_{meeting.meeting_id}_{int(time.time())}" / "unpacked"
        target_dir.mkdir(parents=True, exist_ok=True)

        use_tls, host, port, app, tc_url = self.parse_rtmp_endpoint(rtmp_params, meeting.host)
        ticket = rtmp_params["ticket"]

        logger.info(f"Connecting to Adobe Connect RTMPS ({host}:{port}, app={app})...")
        t_start = time.monotonic()

        with _RTMPConnection(
            host=host,
            port=port,
            use_tls=use_tls,
            verify_ssl=self.config.verify_ssl,
            timeout=max(20.0, float(self.config.request_timeout)),
            cancel_event=self.cancel_event,
        ) as conn:
            msid = conn.connect_app(app=app, tc_url=tc_url, ticket=ticket)
            logger.info("RTMPS authenticated (loginHandler accepted). Fetching mainstream metadata...")

            duration_sec, stream_starts, stream_stops, ct_descriptors, pod_ids = (
                self._fetch_mainstream_metadata(conn, msid)
            )
            logger.info(
                f"RTMPS mainstream parsed: duration={duration_sec:.1f}s, "
                f"streams={len(stream_starts)}, docs={len(ct_descriptors)}, content_pods={pod_ids}"
            )

            # Write synthesized mainstream.xml so all downstream parsers work uniformly
            mainstream_xml = _build_mainstream_xml(duration_sec, stream_starts, stream_stops, ct_descriptors)
            (target_dir / "mainstream.xml").write_text(mainstream_xml, encoding="utf-8")

            # Fetch slide navigation events from Share pods (`ftcontent{pod_id}`)
            for pid in pod_ids:
                ft_name = f"ftcontent{pid}"
                try:
                    nav = self._fetch_ftcontent_events(conn, msid, ft_name)
                    if nav:
                        xml_body = _build_ftcontent_xml(nav)
                        (target_dir / f"{ft_name}.xml").write_text(xml_body, encoding="utf-8")
                        logger.info(f"RTMPS {ft_name}: captured {len(nav)} slide navigation events")
                except Exception as e:
                    logger.debug(f"RTMPS {ft_name} skipped: {e}")

            # Download all media streams (audio, screenshare, webcam)
            media_streams = sorted(stream_starts.keys())
            total = len(media_streams)
            downloaded_ok = 0
            total_bytes = 0

            for idx, sname in enumerate(media_streams, start=1):
                dest = target_dir / f"{sname}.flv"

                def _stream_prog(stream_bytes: int, dur_ms: int, stream_speed: float, _i: int = idx, _name: str = sname) -> None:
                    if progress_callback:
                        frac = 0.0
                        if dur_ms > 0:
                            # Approximate completion within this stream via written bytes/duration ratio isn't exact;
                            # use a gentle bounded increment so the ring visibly moves during large streams.
                            frac = min(0.95, (stream_bytes / (stream_bytes + 5 * 1024 * 1024)))
                        progress_callback((_i - 1) + frac, max(1, total), stream_speed)

                try:
                    nbytes = self._download_media_flv(conn, msid, sname, dest, progress_cb=_stream_prog)
                    if nbytes > 0:
                        downloaded_ok += 1
                        total_bytes += nbytes
                except (EOFError, OSError, TimeoutError) as e:
                    logger.warning(f"RTMPS stream '{sname}' interrupted ({e}); reconnecting with fresh ticket...")
                    # Reconnect with a fresh one-time ticket and retry this stream once
                    try:
                        fresh_params = self._refresh_rtmp_params(meeting)
                        use_tls, host, port, app, tc_url = self.parse_rtmp_endpoint(fresh_params, meeting.host)
                        with _RTMPConnection(
                            host=host,
                            port=port,
                            use_tls=use_tls,
                            verify_ssl=self.config.verify_ssl,
                            timeout=max(20.0, float(self.config.request_timeout)),
                            cancel_event=self.cancel_event,
                        ) as retry_conn:
                            retry_msid = retry_conn.connect_app(app=app, tc_url=tc_url, ticket=fresh_params["ticket"])
                            nbytes = self._download_media_flv(retry_conn, retry_msid, sname, dest, progress_cb=_stream_prog)
                            if nbytes > 0:
                                downloaded_ok += 1
                                total_bytes += nbytes
                    except Exception as retry_err:
                        logger.warning(f"RTMPS retry failed for '{sname}': {retry_err}")

                elapsed = max(0.01, time.monotonic() - t_start)
                if progress_callback:
                    progress_callback(idx, max(1, total), total_bytes / elapsed)

        logger.info(
            f"RTMPS download complete: {downloaded_ok}/{total} media streams "
            f"({total_bytes / (1024 * 1024):.2f} MB in {time.monotonic() - t_start:.1f}s)"
        )
        if downloaded_ok == 0 and not ct_descriptors:
            return None
        return target_dir
