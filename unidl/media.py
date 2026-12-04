import hashlib
import re
from dataclasses import asdict, dataclass, field
from urllib.parse import urljoin, urlsplit

from defusedxml import ElementTree

from .fetch import MAX_BODY, context_headers, fetch_failure, stream
from .net import url

FORMATS = {"mp4", "webm", "mkv", "mov", "ts", "m4v", "avi", "ogv", "flv"}
MANIFESTS = {"hls", "dash"}
ADS = re.compile(r"(?:^|[/.?&=_-])(?:ads?|advert(?:isement)?s?|preroll|promo|preview|trailer|bumper|background)(?:$|[/.?&=_-])", re.I)
AD_PATH = re.compile(r"(?:^|[/._-])(?:ads?|advert(?:isement)?s?|pre[-_]?roll|mid[-_]?roll|post[-_]?roll|vast|vpaid)(?:$|[/._-])", re.I)
AD_HOSTS = ("doubleclick.net", "googlesyndication.com", "googleadservices.com")
SEGMENT = re.compile(r"(?:[/.=_-](?:seg(?:ment)?|chunk|frag(?:ment)?|init)[-_.\d]|\.m4s(?:$|\?))", re.I)
ATTR = re.compile(r'(?:^|,)([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))')


def is_ad_host(value):
    host = (urlsplit(value).hostname or "").rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in AD_HOSTS)


def is_ad_media(value):
    return is_ad_host(value) or bool(AD_PATH.search(urlsplit(value).path))


@dataclass
class Candidate:
    url: str
    page: str
    engine: str
    kind: str = ""
    title: str = ""
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    bitrate: float | None = None
    codec: str | None = None
    audio: bool | None = None
    size: int | None = None
    headers: dict = field(default_factory=dict)
    status: str = "unverified"
    confidence: float = 0.4
    drm: bool = False
    reason: str = ""
    audio_url: str | None = None
    audio_headers: dict = field(default_factory=dict)
    live: bool = False
    variants: list = field(default_factory=list)
    renditions: list[int] = field(default_factory=list)

    @property
    def id(self):
        return hashlib.sha256(f"{self.url}\n{self.audio_url or ''}".encode()).hexdigest()[:20]

    def serialize(self):
        return asdict(self) | {"id": self.id}

    @classmethod
    def load(cls, data):
        return cls(**{k: v for k, v in data.items() if k != "id"})


def detect(data, mime="", address=""):
    content = data.lstrip(b"\xef\xbb\xbf \r\n\t")
    if content.startswith(b"#EXTM3U") and b"#EXT-X-" in content:
        return "hls"
    if content.startswith(b"<") and re.search(rb"<(?:[\w.-]+:)?MPD(?:\s|>)", content[:8192]):
        return "dash"
    if len(data) >= 12 and data[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free"):
        return "mov" if data[8:12] == b"qt  " else "mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm" if b"webm" in data[:256] else "mkv"
    if len(data) > 376 and data[0] == data[188] == data[376] == 0x47:
        return "ts"
    if data.startswith(b"RIFF") and data[8:12] == b"AVI ":
        return "avi"
    if data.startswith(b"OggS") and b"theora" in data[:8192]:
        return "ogv"
    if data.startswith(b"FLV") and len(data) >= 9 and data[4] & 1:
        return "flv"
    return ""


def hls_attributes(line):
    return {key: quoted or unquoted for key, quoted, unquoted in ATTR.findall(line.partition(":")[2])}


def parse_hls(text, address):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    encrypted = any(hls_attributes(line).get("METHOD", "NONE") != "NONE" for line in lines
                    if line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")))
    tracks = [hls_attributes(line) for line in lines if line.startswith("#EXT-X-MEDIA:")]
    variants = []
    for i, line in enumerate(lines[:-1]):
        if not line.startswith("#EXT-X-STREAM-INF:") or lines[i + 1].startswith("#"):
            continue
        attrs = hls_attributes(line)
        match = re.fullmatch(r"(\d+)x(\d+)", attrs.get("RESOLUTION", ""))
        audio = sorted((a for a in tracks if a.get("TYPE") == "AUDIO" and a.get("GROUP-ID") == attrs.get("AUDIO") and a.get("URI")),
                       key=lambda a: a.get("DEFAULT") != "YES")
        variants.append({"url": urljoin(address, lines[i + 1]), "width": int(match[1]) if match else None,
                         "height": int(match[2]) if match else None, "bandwidth": positive_int(attrs.get("AVERAGE-BANDWIDTH") or attrs.get("BANDWIDTH")),
                         "audio": urljoin(address, audio[0]["URI"]) if audio else None})
    duration = sum(float(n) for n in re.findall(r"(?m)^#EXTINF:(\d+(?:\.\d+)?)", text))
    return encrypted, bool(duration and "#EXT-X-ENDLIST" not in text), variants, duration or None


def parse_dash(data):
    root = ElementTree.fromstring(data)
    local = lambda node: node.tag.rsplit("}", 1)[-1]
    if local(root) != "MPD":
        raise ValueError("Invalid DASH manifest")
    protected = any(local(node) == "ContentProtection" for node in root.iter())
    heights = [int(node.get("height")) for node in root.iter() if node.get("height", "").isdigit()]
    audio = any(node.get("contentType") == "audio" or node.get("mimeType", "").startswith("audio/") for node in root.iter())
    return protected, root.get("type") == "dynamic", sorted(set(heights)), audio


def positive_int(value):
    try:
        return max(0, int(value)) or None
    except (ValueError, TypeError, OverflowError):
        return None


def scoped_headers(headers, current, target):
    from .fetch import redirected_headers
    from .net import origin
    return headers if origin(current) == origin(target) else redirected_headers(headers)


async def read_media_prefix(response):
    data = bytearray()
    kind = ""
    async for block in response.aiter_bytes(chunk_size=8192):
        data.extend(block[:MAX_BODY - len(data)])
        kind = kind or detect(data)
        if kind in FORMATS or len(data) >= (MAX_BODY if kind in MANIFESTS else 65536):
            break
    return bytes(data)


async def inspect(http, candidate):
    request_headers = context_headers(candidate.headers)
    try:
        address = url(candidate.url)
        async with stream(http, address, request_headers | {"Range": f"bytes=0-{MAX_BODY - 1}"}) as (address, response):
            if response.status_code in (400, 403, 416):
                data = None
            else:
                response.raise_for_status()
                data = await read_media_prefix(response)
                length = response.headers.get("content-range", "").split("/")[-1] if response.status_code == 206 else response.headers.get("content-length")
                candidate.size = positive_int(length) or candidate.size
        if data is None:
            async with stream(http, candidate.url, request_headers) as (address, response):
                response.raise_for_status()
                data = await read_media_prefix(response)
                candidate.size = positive_int(response.headers.get("content-length")) or candidate.size
        kind = detect(data)
        if kind in MANIFESTS and len(data) >= MAX_BODY:
            raise ValueError("Manifest inspection limit exceeded")
        if not kind:
            candidate.status, candidate.reason = "rejected", "Response did not contain a supported media signature"
            return candidate
        candidate.headers = scoped_headers(request_headers, candidate.url, address)
        candidate.url, candidate.kind = address, kind
        if kind == "hls":
            candidate.drm, candidate.live, candidate.variants, duration = parse_hls(data.decode("utf-8-sig"), address)
            candidate.duration = candidate.duration or duration
            candidate.renditions = sorted({v["height"] for v in candidate.variants if v["height"]})
            candidate.height = max(candidate.renditions, default=candidate.height)
            if not candidate.variants and b"#EXTINF:" not in data:
                candidate.status, candidate.reason = "rejected", "HLS manifest contains no playable playlist"
                return candidate
        if kind == "dash":
            candidate.drm, candidate.live, candidate.renditions, candidate.audio = parse_dash(data)
            candidate.height = max(candidate.renditions, default=candidate.height)
        if kind in MANIFESTS:
            candidate.size = None
        candidate.status = "protected" if candidate.drm else "validated"
        candidate.reason = "Encrypted manifest" if candidate.drm else ""
        candidate.confidence = min(0.99, candidate.confidence + 0.20)
        return candidate
    except Exception as exc:
        candidate.status, candidate.reason = "rejected", fetch_failure(exc)
        return candidate


def rank(item, quality):
    height = item.height or 0
    quality_score = min(height, quality) / max(quality, 1) if quality else min(height, 2160) / 2160
    if quality and height > quality:
        quality_score = max(0, 0.35 - (height - quality) / 2160)
    path = urlsplit(item.url).path
    return (item.confidence + quality_score + (0.38 if item.kind in MANIFESTS else 0)
            + (0.32 if item.audio is True else -0.55 if item.audio is False and not item.audio_url else 0)
            + (0.3 if (item.duration or 0) > 70 else -0.45 if item.duration and item.duration < 16 else 0)
            - (1.8 if ADS.search(path) else 0) - (2 if SEGMENT.search(path) else 0))


def resolution_order(height, quality):
    if not height:
        return (1, 0)
    if quality and height > quality:
        return (0, -height)
    return (2, height)


def selection_key(item, quality):
    path = urlsplit(item.url).path
    looks_secondary = bool(is_ad_media(item.url) or ADS.search(path) or SEGMENT.search(path))
    short_clip = bool(item.duration and item.duration < 16)
    video_only = item.audio is False and not item.audio_url and item.kind not in MANIFESTS
    resolution = max(resolution_order(height, quality) for height in (item.renditions or [item.height]))
    return (item.status == "validated", not looks_secondary, not short_clip, not video_only, resolution,
            item.bitrate or 0, rank(item, quality), item.size or 0)
