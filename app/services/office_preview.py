"""
View-only PDF renderings of Office documents (PowerPoint, Word, Excel, OpenDocument, text) so learners can read
them inside Intellect without ever receiving the original file.

Requires LibreOffice (`soffice`) on the server. Without it `available()` is False and callers fall back to the
download policy. Renderings are cached on local disk (keyed by content id + size), converted at most once at a
time per file, and bounded by a timeout.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
import threading
from typing import Optional

import httpx

log = logging.getLogger(__name__)

OFFICE_MIMES = {
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.presentationml.slideshow",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.oasis.opendocument.text",
    "application/vnd.oasis.opendocument.presentation",
    "application/vnd.oasis.opendocument.spreadsheet",
    "application/rtf", "text/rtf", "text/plain", "text/csv",
}
_EXT = {
    "application/vnd.ms-powerpoint": "ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.openxmlformats-officedocument.presentationml.slideshow": "ppsx",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-excel": "xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.oasis.opendocument.text": "odt",
    "application/vnd.oasis.opendocument.presentation": "odp",
    "application/vnd.oasis.opendocument.spreadsheet": "ods",
    "application/rtf": "rtf", "text/rtf": "rtf", "text/plain": "txt", "text/csv": "csv",
}
CACHE_DIR = os.environ.get("PREVIEW_CACHE_DIR") or os.path.join(tempfile.gettempdir(), "intellect_previews")
TIMEOUT_S = int(os.environ.get("PREVIEW_TIMEOUT_SECONDS", "120"))
MAX_BYTES = int(os.environ.get("PREVIEW_MAX_SOURCE_MB", "60")) * 1024 * 1024
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
_convert_slots = threading.Semaphore(int(os.environ.get("PREVIEW_MAX_PARALLEL", "2")))   # soffice is heavy


def soffice_path() -> Optional[str]:
    return shutil.which("soffice") or shutil.which("libreoffice")


def available() -> bool:
    return soffice_path() is not None


def is_previewable(mime: Optional[str]) -> bool:
    return (mime or "").split(";")[0].strip().lower() in OFFICE_MIMES


def _lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def cache_path(content_id: int, size: Optional[int]) -> str:
    return os.path.join(CACHE_DIR, f"{content_id}_{size or 0}.pdf")


def _fetch_source(url_or_path: str, signed_url_factory) -> bytes:
    if url_or_path.startswith("http"):
        with httpx.Client(timeout=60, follow_redirects=True) as c:
            r = c.get(signed_url_factory())
            r.raise_for_status()
            if len(r.content) > MAX_BYTES:
                raise ValueError("Source file too large to preview")
            return r.content
    with open(url_or_path, "rb") as f:
        return f.read()


def render_pdf(*, content_id: int, size: Optional[int], mime: str, source: str, signed_url_factory=None) -> str:
    """Return the path of the cached PDF, converting first if needed. Raises RuntimeError on failure."""
    exe = soffice_path()
    if not exe:
        raise RuntimeError("Preview engine not installed")
    os.makedirs(CACHE_DIR, exist_ok=True)
    out = cache_path(content_id, size)
    with _lock_for(out):
        if os.path.exists(out) and os.path.getsize(out) > 0:
            return out
        ext = _EXT.get(mime.split(";")[0].strip().lower(), "bin")
        with tempfile.TemporaryDirectory(prefix="prev_") as tmp:
            src = os.path.join(tmp, f"source.{ext}")
            with open(src, "wb") as f:
                f.write(_fetch_source(source, signed_url_factory))
            profile = os.path.join(tmp, "profile")          # private profile: parallel runs never fight over locks
            cmd = [exe, f"-env:UserInstallation=file://{profile}", "--headless", "--norestore", "--nolockcheck",
                   "--convert-to", "pdf", "--outdir", tmp, src]
            with _convert_slots:
                try:
                    subprocess.run(cmd, check=True, capture_output=True, timeout=TIMEOUT_S)
                except subprocess.TimeoutExpired as e:
                    raise RuntimeError("Preview timed out") from e
                except subprocess.CalledProcessError as e:
                    log.warning("soffice failed: %s", (e.stderr or b"")[-300:])
                    raise RuntimeError("Could not render this file") from e
            produced = os.path.join(tmp, "source.pdf")
            if not os.path.exists(produced) or os.path.getsize(produced) == 0:
                raise RuntimeError("Could not render this file")
            tmp_out = out + f".{os.getpid()}.tmp"
            shutil.copyfile(produced, tmp_out)
            os.replace(tmp_out, out)                         # atomic: readers never see a half-written file
    return out
