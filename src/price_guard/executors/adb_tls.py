"""Pure-Python ADB-over-TLS 1.3 Direct Client (zero dependency on adb.exe).

Implements the Android 11+ Wireless Debugging ADB protocol (CNXN -> STLS -> TLS 1.3 -> OPEN/WRTE/OKAY/CLSE)
directly over Python `socket` + `ssl`, bypassing Windows adb.exe session-isolation crashes.
"""

from __future__ import annotations

import re
import socket
import ssl
import struct
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

_A_CNXN = 0x4E584E43
_A_STLS = 0x534C5453
_A_OPEN = 0x4E45504F
_A_OKAY = 0x59414B4F
_A_CLSE = 0x45534C43
_A_WRTE = 0x45545257


@dataclass(frozen=True)
class UiNode:
    text: str
    cx: int
    cy: int
    bounds: tuple[int, int, int, int]


class DirectTlsAdbClient:
    """Thread-safe pure-Python TLS 1.3 ADB client with 3x backoff reconnect."""

    def __init__(self, endpoint: str, cert_path: Path, key_path: Path):
        if ":" not in endpoint:
            raise ValueError(f"Expected host:port for ADB_DIRECT, got {endpoint!r}")
        self.endpoint = endpoint
        self.cert_path = cert_path
        self.key_path = key_path
        self._sock: socket.socket | None = None
        self._next_id = 1
        self._lock = threading.Lock()

    def _send_pkt(self, sock: socket.socket, cmd: int, arg0: int, arg1: int, data: bytes = b"") -> None:
        magic = cmd ^ 0xFFFFFFFF
        csum = sum(data) & 0xFFFFFFFF
        sock.sendall(struct.pack("<6I", cmd, arg0, arg1, len(data), csum, magic) + data)

    def _recv_exact(self, sock: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise EOFError("TLS ADB socket closed unexpectedly")
            buf.extend(chunk)
        return bytes(buf)

    def _recv_pkt(self, sock: socket.socket) -> tuple[int, int, int, bytes]:
        cmd, a0, a1, length, _, _ = struct.unpack("<6I", self._recv_exact(sock, 24))
        data = self._recv_exact(sock, length) if length else b""
        return cmd, a0, a1, data

    def _connect(self, timeout: float = 15.0) -> None:
        self.close()
        host, port_s = self.endpoint.rsplit(":", 1)
        raw = socket.create_connection((host, int(port_s)), timeout=timeout)
        raw.settimeout(timeout)
        self._send_pkt(
            raw,
            _A_CNXN,
            0x01000001,
            1048576,
            b"host::features=shell_v2,cmd,stat_v2,ls_v2,abb_exec\x00",
        )
        cmd, _, _, _ = self._recv_pkt(raw)
        if cmd == _A_STLS:
            self._send_pkt(raw, _A_STLS, 0x01000000, 0, b"")
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            ctx.minimum_version = ssl.TLSVersion.TLSv1_3
            ctx.load_cert_chain(certfile=str(self.cert_path), keyfile=str(self.key_path))
            tls = ctx.wrap_socket(raw, server_hostname=host)
            tls.settimeout(timeout)
            cmd, _, _, _ = self._recv_pkt(tls)
            if cmd != _A_CNXN:
                tls.close()
                raise RuntimeError(f"TLS ADB handshake expected CNXN, got {hex(cmd)}")
            self._sock = tls
        elif cmd == _A_CNXN:
            self._sock = raw
        else:
            raw.close()
            raise RuntimeError(f"Unexpected ADB handshake command: {hex(cmd)}")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def run_service(self, service: str, timeout: float = 40.0) -> bytes:
        with self._lock:
            last_err: Exception | None = None
            for attempt in range(3):
                try:
                    if self._sock is None:
                        self._connect(timeout=min(timeout, 15.0))
                    assert self._sock is not None
                    self._sock.settimeout(timeout)
                    lid = self._next_id
                    self._next_id = (self._next_id % 100000) + 1
                    self._send_pkt(self._sock, _A_OPEN, lid, 0, (service + "\x00").encode("utf-8"))
                    out = bytearray()
                    remote_id = 0
                    while True:
                        cmd, a0, a1, data = self._recv_pkt(self._sock)
                        if a1 != lid and cmd in (_A_OKAY, _A_WRTE, _A_CLSE):
                            continue
                        if cmd == _A_OKAY:
                            remote_id = a0
                        elif cmd == _A_WRTE:
                            out.extend(data)
                            self._send_pkt(self._sock, _A_OKAY, lid, a0, b"")
                        elif cmd == _A_CLSE:
                            if remote_id:
                                try:
                                    self._send_pkt(self._sock, _A_CLSE, lid, remote_id, b"")
                                except OSError:
                                    pass
                            break
                    return bytes(out)
                except Exception as exc:
                    last_err = exc
                    self.close()
                    if attempt < 2:
                        time.sleep(1.5 * (attempt + 1))
            assert last_err is not None
            raise last_err

    def shell(self, command: str, timeout: float = 30.0) -> str:
        return self.run_service(f"shell:{command}", timeout=timeout).decode("utf-8", errors="replace")

    def screencap_png(self, timeout: float = 20.0) -> bytes:
        return self.run_service("exec:screencap -p", timeout=timeout)

    def tap(self, x: int, y: int) -> None:
        self.shell(f"input tap {int(x)} {int(y)}", timeout=10.0)

    def press_back(self) -> None:
        self.shell("input keyevent 4", timeout=10.0)

    def dump_ui_nodes(self, xml_remote_path: str = "/sdcard/price_guard_ui.xml") -> list[UiNode]:
        self.shell(f"uiautomator dump {xml_remote_path}", timeout=20.0)
        xml_text = self.shell(f"cat {xml_remote_path}", timeout=15.0)
        return parse_uiautomator_xml(xml_text)


def parse_uiautomator_xml(xml_text: str) -> list[UiNode]:
    """Parse Android uiautomator XML into clickable/labeled UiNode coordinates."""
    idx = xml_text.find("<?xml")
    if idx < 0:
        idx = xml_text.find("<hierarchy")
    if idx < 0:
        return []
    root = ET.fromstring(xml_text[idx:])
    nodes: list[UiNode] = []
    for elem in root.iter("node"):
        text = (elem.attrib.get("text") or elem.attrib.get("content-desc") or "").strip()
        bounds_s = elem.attrib.get("bounds") or ""
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds_s)
        if not text or not m:
            continue
        x1, y1, x2, y2 = (int(m.group(i)) for i in range(1, 5))
        nodes.append(UiNode(text=text, cx=(x1 + x2) // 2, cy=(y1 + y2) // 2, bounds=(x1, y1, x2, y2)))
    return nodes
