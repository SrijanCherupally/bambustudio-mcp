"""Implicit-TLS FTPS client for the printer's SD card (port 990, user ``bblp``)."""

from __future__ import annotations

import ftplib
import hashlib
import io
import os
import ssl
from pathlib import Path

from .config import PrinterConfig


class ImplicitFTP_TLS(ftplib.FTP_TLS):
    """FTP_TLS that wraps the control socket immediately (implicit TLS) and reuses the
    TLS session on data connections, which Bambu printers require."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size

    def storbinary(self, cmd, fp, blocksize=65536, callback=None, rest=None):
        # Same as ftplib's, but skip conn.unwrap(): Bambu's server hangs on TLS shutdown.
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd, rest) as conn:
            while True:
                buf = fp.read(blocksize)
                if not buf:
                    break
                conn.sendall(buf)
                if callback:
                    callback(buf)
        return self.voidresp()


def _context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class PrinterFTP:
    def __init__(self, cfg: PrinterConfig, timeout: float = 30):
        self.cfg = cfg
        self.timeout = timeout

    def _open(self) -> ImplicitFTP_TLS:
        ftp = ImplicitFTP_TLS(context=_context(), timeout=self.timeout)
        ftp.connect(self.cfg.ip, 990)
        ftp.login("bblp", self.cfg.access_code)
        ftp.prot_p()
        return ftp

    def upload(self, local_path: str | os.PathLike, remote_name: str | None = None) -> dict:
        local = Path(local_path)
        remote = remote_name or local.name
        data = local.read_bytes()
        md5 = hashlib.md5(data).hexdigest()
        ftp = self._open()
        try:
            ftp.storbinary(f"STOR {remote}", io.BytesIO(data))
        finally:
            try:
                ftp.quit()
            except Exception:
                ftp.close()
        return {"remote_name": remote, "bytes": len(data), "md5": md5}

    def list(self, path: str = "/") -> list[dict]:
        ftp = self._open()
        try:
            entries = []
            try:
                for name, facts in ftp.mlsd(path):
                    if name in (".", ".."):
                        continue
                    entries.append({"name": name, "type": facts.get("type"), "size": int(facts["size"]) if "size" in facts else None,
                                    "modified": facts.get("modify")})
            except ftplib.error_perm:
                lines: list[str] = []
                ftp.retrlines(f"LIST {path}", lines.append)
                for line in lines:
                    parts = line.split(None, 8)
                    if len(parts) == 9:
                        entries.append({"name": parts[8], "type": "dir" if line.startswith("d") else "file",
                                        "size": int(parts[4]) if parts[4].isdigit() else None,
                                        "modified": " ".join(parts[5:8])})
            return entries
        finally:
            ftp.close()

    def delete(self, remote_path: str) -> None:
        ftp = self._open()
        try:
            ftp.delete(remote_path)
        finally:
            ftp.close()

    def download(self, remote_path: str, local_path: str | os.PathLike) -> int:
        ftp = self._open()
        buf = io.BytesIO()
        try:
            ftp.retrbinary(f"RETR {remote_path}", buf.write)
        finally:
            ftp.close()
        Path(local_path).write_bytes(buf.getvalue())
        return len(buf.getvalue())
