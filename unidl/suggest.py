import html
import json
import re
from urllib.parse import urljoin

from .net import url

MEDIA_URL = re.compile(r"(?i)\.(?:mp4|m4v|mkv|webm|mov|avi|ogv|flv|ts|m3u8|mpd)(?:$|[?#])")
MEDIA_KEY = re.compile(r"^(?:contenturl|videourl|downloadurl|playbackurl|streamurl|manifest(?:url)?|hls|dash|file|src|source|url)$", re.I)
QUOTED = re.compile(r"""["']([^"'\r\n]{1,4096})["']""")
CONFIG = re.compile(r"""(?i)\b(?:file|src|contentUrl|playbackUrl|manifestUrl|streamUrl|videoUrl|hls|dash)["']?\s*[:=]\s*["']([^"'\r\n]{1,4096})""")
ESCAPE = re.compile(r"\\u00(2f|26|3a|3f|3d|25)", re.I)


def address(base, link):
    if not isinstance(link, str):
        return None
    link = ESCAPE.sub(lambda match: chr(int(match[1], 16)), html.unescape(link.strip())).replace(r"\/", "/")
    try:
        return url(urljoin(base, link)) if link and not link.startswith(("#", "blob:", "data:")) else None
    except (ValueError, UnicodeError):
        return None


def extract_refs(body):
    def walk(value, depth=0, key=""):
        if depth > 12 or len(found) >= 100:
            return
        if isinstance(value, dict):
            for name, item in list(value.items())[:120]:
                walk(item, depth + 1, name)
        elif isinstance(value, list):
            for item in value[:100]:
                walk(item, depth + 1, key)
        elif isinstance(value, str) and (
            MEDIA_URL.search(value) or MEDIA_KEY.fullmatch(key) and value.startswith(("http", "/", "./", "../"))
        ):
            found.append(value)

    found = []
    try:
        walk(json.loads(body))
    except (ValueError, RecursionError):
        pass
    found.extend(m[1] for m in CONFIG.finditer(body[:300000]))
    found.extend(m[1] for m in QUOTED.finditer(body[:300000]) if MEDIA_URL.search(m[1]) or MEDIA_URL.search(m[1].replace(r"\/", "/")))
    return list(dict.fromkeys(found))[:100]
