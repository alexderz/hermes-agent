"""Shared image-file validation and bounded persistence for the delegated MCP bridge.

The parent bridge and the stdio child both need the same picture of which local files
may be returned to a delegated model and which bytes they contain. Keeping the checks
in one small stdlib-only module stops the two sides from drifting (the parent once kept
a ``.png`` path while labelling the bytes with a differently encoded ``data:`` URI).
"""

from __future__ import annotations

import contextlib
import logging
import os
import stat
import tempfile
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DELEGATED_IMAGE_MAX_BYTES = 10 * 1024 * 1024
DELEGATED_IMAGE_PREFIX = "delegated_"
DELEGATED_IMAGE_CACHE_MAX_FILES = 50
IMAGE_EXT_BY_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def allowed_image_roots(profile_home: str | Path | None = None) -> tuple[str, ...]:
    """Directories a delegated image may live under (active cache, profile cache, tempdir)."""
    roots: list[str] = []
    try:
        from hermes_constants import get_hermes_home

        roots.append(str(Path(get_hermes_home()).resolve() / "cache"))
    except Exception:  # health: allow BLE001 -- an unreadable home leaves the other roots
        logger.debug("delegated image home root unavailable", exc_info=True)
    if profile_home:
        with contextlib.suppress(Exception):
            roots.append(str(Path(profile_home).resolve() / "cache"))
    with contextlib.suppress(Exception):
        roots.append(str(Path(tempfile.gettempdir()).resolve()))
    return tuple(dict.fromkeys(roots))


def sniff_image_mime(data: bytes, fallback: str = "image/png") -> str:
    """MIME type from the actual image header bytes, falling back to *fallback*."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    return fallback


def mime_from_suffix(path: str, fallback: str = "image/png") -> str:
    lower = path.lower()
    if lower.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if lower.endswith(".webp"):
        return "image/webp"
    if lower.endswith(".gif"):
        return "image/gif"
    if lower.endswith(".png"):
        return "image/png"
    return fallback


def image_file_eligible(path: Any, *, roots: tuple[str, ...] | None = None) -> bool:
    """True when *path* is an owned regular non-symlink image under an allowed root."""
    if not isinstance(path, str) or not path:
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    if st.st_uid != os.geteuid() or st.st_size <= 0 or st.st_size > DELEGATED_IMAGE_MAX_BYTES:
        return False
    try:
        resolved = os.path.realpath(path)
        allowed = roots if roots is not None else allowed_image_roots()
        if not any(os.path.commonpath((root, resolved)) == root for root in allowed):
            return False
    except (OSError, ValueError):
        return False
    return True


def read_eligible_image(path: Any, *, roots: tuple[str, ...] | None = None) -> bytes | None:
    """Bytes for an eligible image file, opened without following symlinks; None otherwise."""
    if not image_file_eligible(path, roots=roots):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        fst = os.fstat(fd)
        if (
            not stat.S_ISREG(fst.st_mode)
            or fst.st_uid != os.geteuid()
            or fst.st_size <= 0
            or fst.st_size > DELEGATED_IMAGE_MAX_BYTES
        ):
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(DELEGATED_IMAGE_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
    if not data or len(data) > DELEGATED_IMAGE_MAX_BYTES:
        return None
    return data


def image_file_mime(path: str, *, roots: tuple[str, ...] | None = None) -> str:
    """MIME type from the file's own header bytes, falling back to its suffix."""
    fallback = mime_from_suffix(path)
    data = read_eligible_image(path, roots=roots)
    if data is None:
        return fallback
    return sniff_image_mime(data[:32], fallback=fallback)


def delegated_image_cache_dir() -> Path:
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home()) / "cache" / "images"


def prune_delegated_images(
    directory: Path, *, max_files: int = DELEGATED_IMAGE_CACHE_MAX_FILES, keep: str | None = None
) -> None:
    """Best-effort unlink of oldest ``delegated_*`` files beyond *max_files*."""
    try:
        entries: list[tuple[float, str]] = []
        for entry in directory.iterdir():
            if not entry.name.startswith(DELEGATED_IMAGE_PREFIX):
                continue
            try:
                info = entry.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                entries.append((info.st_mtime, str(entry)))
        if len(entries) <= max_files:
            return
        entries.sort()
        for _mtime, path in entries[: len(entries) - max_files]:
            if keep is not None and path == keep:
                continue
            with contextlib.suppress(OSError):
                os.unlink(path)
    except OSError:
        logger.debug("delegated image prune failed", exc_info=True)


def persist_delegated_image(
    data: bytes,
    mime_type: str,
    *,
    max_files: int = DELEGATED_IMAGE_CACHE_MAX_FILES,
) -> str | None:
    """Write owner-only image bytes under ``$HERMES_HOME/cache/images`` and prune old ones."""
    if not data or len(data) > DELEGATED_IMAGE_MAX_BYTES:
        return None
    ext = IMAGE_EXT_BY_MIME.get((mime_type or "").strip().lower(), ".png")
    path: Path | None = None
    try:
        root = delegated_image_cache_dir()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = root / f"{DELEGATED_IMAGE_PREFIX}{uuid.uuid4().hex}{ext}"
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        except Exception:  # health: allow BLE001 -- remove the partial file, then the caller degrades to text
            with contextlib.suppress(OSError):
                os.unlink(path)
            raise
        prune_delegated_images(root, max_files=max_files, keep=str(path))
    except Exception:  # health: allow BLE001 -- an unwritable image cache degrades to a text-only result
        logger.debug("delegated multimodal image persist failed", exc_info=True)
        return None
    return str(path)
