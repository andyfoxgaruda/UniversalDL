import re
import shutil
from pathlib import PureWindowsPath

from .config import MARKER, MEDIA, STORAGE_ID


class StorageUnavailable(Exception):
    pass


def confined(base, relative):
    windows = PureWindowsPath(relative)
    if windows.anchor or "\\" in relative or ":" in relative:
        raise ValueError("Use a relative path within Downloads")
    target = (base / relative).resolve()
    if not target.is_relative_to(base.resolve()):
        raise ValueError("Path leaves Downloads")
    return target


def folder_path(value):
    pieces = value.split("/") if value else []
    if (len(value) > 200 or any(p in ("", ".", "..", ".partials", ".previews")
            or p != p.strip(" .") or not re.fullmatch(r"[\w .-]+", p) for p in pieces)):
        raise ValueError("Invalid download folder")
    return confined(MEDIA, value)


def require_storage(minimum=0):
    if not MEDIA.is_dir():
        raise StorageUnavailable("Download volume is missing")
    try:
        if MARKER:
            marker = MEDIA / MARKER
            confined(MEDIA, MARKER)
            if not marker.is_file() or marker.is_symlink():
                raise StorageUnavailable("Download volume marker is missing")
            if STORAGE_ID:
                with marker.open("rb") as file:
                    if file.read(4096).decode().strip() != STORAGE_ID:
                        raise StorageUnavailable("Download volume marker does not match")
        usage = shutil.disk_usage(MEDIA)
        if usage.free < minimum:
            raise StorageUnavailable("Download volume is below the free space threshold")
        return usage
    except (OSError, UnicodeError, ValueError) as exc:
        raise StorageUnavailable("Download volume is inaccessible") from exc


def working_directory():
    path = confined(MEDIA, ".partials")
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def filename(value):
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", str(value)).strip(" .")
    return clean.encode()[:160].decode(errors="ignore").strip(" .") or "video"


def storage_status():
    try:
        val = require_storage()
        return {"available": True, "total": val.total, "used": val.used, "free": val.free}
    except StorageUnavailable as exc:
        return {"available": False, "error": str(exc)}
