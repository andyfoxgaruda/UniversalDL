import os
from pathlib import Path

DATA = Path(os.getenv("UDL_DATA", "/data"))
MEDIA = Path(os.getenv("UDL_MEDIA", "/downloads"))
MARKER = os.getenv("UDL_STORAGE_MARKER", ".universaldl-storage")
STORAGE_ID = os.getenv("UDL_STORAGE_ID", "")
PROXY = os.getenv("UDL_EGRESS_PROXY", "http://egress:3128")
ENGINES = ("direct", "static", "yt-dlp", "streamlink", "browser")
ACTIVE = ("fetching", "extracting", "browser_scanning", "validating", "downloading", "merging", "verifying")
TERMINAL = ("completed", "failed", "cancelled", "analyzed", "paused")
DEFAULTS = {
    "quality": 0, "container": "source", "folder": "", "template": "{title}",
    "workers": 1, "browser_sessions": 1, "browser_timeout": 30, "engine_timeout": 25,
    "download_timeout": 3600, "job_timeout": 3900, "retries": 2,
    "engines": list(ENGINES), "min_free_mib": 512, "live_seconds": 600,
    "mode": "low", "thumbnails": False, "log_level": "info", "notifications": False,
}
