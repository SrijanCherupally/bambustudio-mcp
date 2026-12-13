"""Grab a single JPEG frame from the printer camera.

* P1 / A1 series: proprietary TLS JPEG stream on port 6000.
* X1 / H2 / P2 series: RTSPS on port 322 (needs ``ffmpeg`` on PATH).
"""

from __future__ import annotations

import shutil
import socket
import ssl
import struct
import subprocess

from .config import PrinterConfig

TCP_MODELS = ("P1", "A1")


def camera_mode(cfg: PrinterConfig) -> str:
    if cfg.camera in ("rtsp", "tcp"):
        return cfg.camera
    model = (cfg.model or "").upper().replace(" ", "")
    if model.startswith(TCP_MODELS):
        return "tcp"
    return "rtsp"


def snapshot(cfg: PrinterConfig, timeout: float = 15) -> bytes:
    mode = camera_mode(cfg)
    if mode == "tcp":
        return _snapshot_tcp(cfg, timeout)
    return _snapshot_rtsp(cfg, timeout)


def _snapshot_tcp(cfg: PrinterConfig, timeout: float) -> bytes:
    auth = struct.pack("<IIII", 0x40, 0x3000, 0, 0)
    auth += b"bblp".ljust(32, b"\x00") + cfg.access_code.encode().ljust(32, b"\x00")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((cfg.ip, 6000), timeout=timeout) as raw:
        with ctx.wrap_socket(raw, server_hostname=cfg.ip) as s:
            s.sendall(auth)
            header = _recv_exact(s, 16)
            size = struct.unpack("<I", header[:4])[0]
            img = _recv_exact(s, size)
    if not img.startswith(b"\xff\xd8"):
        raise RuntimeError("Camera returned data that is not a JPEG (is LAN liveview enabled?)")
    return img


def _recv_exact(s, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("camera stream closed")
        buf += chunk
    return bytes(buf)


def _snapshot_rtsp(cfg: PrinterConfig, timeout: float) -> bytes:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("X1/H2-series camera needs ffmpeg on PATH (winget install ffmpeg).")
    url = f"rtsps://bblp:{cfg.access_code}@{cfg.ip}:322/streaming/live/1"
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp", "-i", url,
         "-frames:v", "1", "-f", "image2", "-vcodec", "mjpeg", "pipe:1"],
        capture_output=True, timeout=timeout,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr.decode(errors='replace')[-400:]}")
    return proc.stdout
