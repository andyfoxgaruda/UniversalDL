import asyncio
import json
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from .browser import SETTLED_NOTE
from .config import PROXY
from .download import describe_progressive
from .fetch import context_headers, fetch_failure, read_prefix, stream
from .media import MANIFESTS, SEGMENT, Candidate, detect, inspect, is_ad_media, positive_int, rank, selection_key
from .net import origin, url
from .proc import ToolFailure, run
from .suggest import MEDIA_URL, address, extract_refs

BROWSER_SERVICE = os.getenv("UDL_BROWSER_SERVICE", "")


@dataclass
class Context:
    page: str
    http: httpx.AsyncClient
    options: dict
    config: dict
    log: object
    browser_settled: bool = False


class Direct:
    name = "direct"

    async def discover(self, ctx):
        return [Candidate(ctx.page, ctx.page, self.name, confidence=0.60)]


class Static:
    name = "static"

    async def discover(self, ctx):
        pending = [(ctx.page, 0, ctx.page, False)]
        visited = set()
        found = {}
        depth_limit = 3 if ctx.options["deep"] else 2
        while pending and len(visited) < (14 if ctx.options["deep"] else 7) and len(found) < 90:
            target, depth, referer, script = pending.pop(0)
            if target in visited:
                continue
            visited.add(target)
            headers = {"Referer": referer}
            try:
                async with stream(ctx.http, target, headers) as (resolved, response):
                    response.raise_for_status()
                    body = await read_prefix(response, 330000)
            except (ValueError, httpx.HTTPError) as exc:
                if depth == 0 and not script:
                    ctx.log(self.name, f"Page fetch failed: {fetch_failure(exc)}")
                continue
            if detect(body):
                found[resolved] = Candidate(resolved, ctx.page, self.name, headers=headers, confidence=0.67)
                continue
            text = body.decode("utf-8", errors="replace")
            if script:
                parsed = None
                title = ""
            else:
                if "<" not in text[:8192]:
                    continue
                parsed = BeautifulSoup(text, "html.parser")
                title = (parsed.title.get_text(" ", strip=True) if parsed.title else "")[:250]
            refs = [(value, 0.48) for value in extract_refs(text)]
            if parsed:
                base = parsed.find("base", href=True)
                if base:
                    resolved = address(resolved, base["href"]) or resolved
                for tag in parsed.select("video, video source, audio source, a[download], a[href], meta[property^='og:video'], [data-video], [data-src], [data-file]")[:180]:
                    value = next((tag.get(k) for k in ("src", "href", "content", "data-video", "data-src", "data-file") if tag.get(k)), None)
                    if tag.name == "a" and not tag.has_attr("download") and not MEDIA_URL.search(value or ""):
                        continue
                    refs.append((value, 0.68 if tag.name in {"video", "source"} else 0.49))
                if depth < depth_limit:
                    for tag in parsed.select("iframe[src], frame[src], embed[src], object[data], script[src]")[:50]:
                        is_script = tag.name == "script"
                        link = address(resolved, tag.get("src") or tag.get("data"))
                        if link and (not is_script or origin(link) == origin(resolved) or ctx.options["deep"]
                                     or any(word in link.lower() for word in ("player", "video", "stream"))):
                            pending.append((link, depth + 1, target, is_script))
            for value, confidence in refs:
                link = address(resolved, value)
                if link and len(found) < 90:
                    existing = found.get(link)
                    if existing is None or existing.confidence < confidence:
                        found[link] = Candidate(link, ctx.page, self.name, title=title, headers={"referer": target}, confidence=confidence)
        ctx.log(self.name, f"Inspected {len(visited)} documents or scripts")
        return list(found.values())


class YtDlp:
    name = "yt-dlp"

    async def discover(self, ctx):
        raw = await run(["yt-dlp", "--ignore-config", "--no-cache-dir", "--no-playlist", "--no-warnings", "--skip-download",
                         "--dump-single-json", "--socket-timeout", "12", "--retries", "0", "--extractor-retries", "0",
                         "--proxy", PROXY, "--", ctx.page], ctx.config["engine_timeout"], proxy=PROXY)
        item = json.loads(raw)
        if item.get("_type") in ("playlist", "multi_video"):
            item = next((entry for entry in item.get("entries", []) if isinstance(entry, dict)), {})
        formats = [fmt for fmt in item.get("formats", [item]) if fmt.get("url") and not fmt.get("has_drm")]
        audio_formats = [fmt for fmt in formats if fmt.get("vcodec") == "none" and fmt.get("acodec") not in ("none", None)]
        best_audio = max(audio_formats, key=lambda fmt: fmt.get("abr") or 0, default={})
        rows = []
        if item.get("has_drm") or any(fmt.get("has_drm") for fmt in item.get("formats", [])):
            ctx.log(self.name, "Extractor reported protected formats")
        for fmt in list(reversed(formats))[:65]:
            if fmt.get("vcodec") == "none" or not address(ctx.page, fmt["url"]):
                continue
            protocol = fmt.get("protocol") or ""
            audio = fmt.get("acodec") not in (None, "none") if fmt.get("acodec") else None
            source = fmt.get("manifest_url") if protocol == "http_dash_segments" else fmt["url"]
            if not source or not address(ctx.page, source):
                continue
            pair = best_audio.get("url") if audio is False and protocol in ("http", "https") else None
            rows.append(Candidate(
                source, ctx.page, self.name, title=str(item.get("title") or "")[:250],
                duration=item.get("duration"), width=positive_int(fmt.get("width")), height=positive_int(fmt.get("height")),
                bitrate=fmt.get("tbr"), codec=fmt.get("vcodec"), audio=audio,
                size=positive_int(fmt.get("filesize") or fmt.get("filesize_approx")),
                headers=context_headers(fmt.get("http_headers") or item.get("http_headers")),
                audio_url=pair if pair and address(ctx.page, pair) else None,
                audio_headers=context_headers(best_audio.get("http_headers")), confidence=0.65,
            ))
        return rows


class Streamlink:
    name = "streamlink"

    async def discover(self, ctx):
        raw = await run(["streamlink", "--no-config", "--json", "--http-proxy", PROXY,
                         "--http-timeout", "12", "--", ctx.page], ctx.config["engine_timeout"], proxy=PROXY)
        item = json.loads(raw)
        candidates = []
        for name, info in list(item.get("streams", {}).items())[:30]:
            if not isinstance(info, dict) or not info.get("url"):
                continue
            target = address(ctx.page, info["url"])
            if target:
                candidates.append(Candidate(target, ctx.page, self.name,
                                            height=positive_int(name.split("p", 1)[0]), confidence=0.62,
                                            headers=context_headers(info.get("headers"))))
        return candidates


class Browser:
    name = "browser"

    async def discover(self, ctx):
        seconds = ctx.config["browser_timeout"]
        if ctx.options["deep"]:
            seconds = min(120, seconds * 2)
        if BROWSER_SERVICE:
            async with httpx.AsyncClient(trust_env=False, timeout=seconds + 16) as service:
                response = await service.post(BROWSER_SERVICE + "/scan", json={
                    "url": ctx.page, "seconds": seconds, "deep": ctx.options["deep"], "mode": ctx.config["mode"],
                    "cookies": browser_cookies(),
                })
                if not response.is_success:
                    ctx.log(self.name, response.json().get("detail", "Browser service returned an error"))
                response.raise_for_status()
                result = response.json()
                rows = [Candidate.load(item) for item in result["candidates"]]
                notes, protected = result["notes"], result["protected"]
        else:
            from .browser import scan
            rows, notes, protected = await scan(ctx.page, seconds, ctx.options["deep"], browser_cookies(), ctx.config["mode"])
        for note in notes:
            ctx.log(self.name, note)
        ctx.browser_settled = SETTLED_NOTE in notes
        if protected:
            ctx.log(self.name, "Encrypted playback or a DRM key-system request was observed")
            if not rows:
                rows = [Candidate(ctx.page, ctx.page, self.name)]
            for row in rows:
                row.drm, row.status, row.reason = True, "protected", "Browser observed encrypted playback"
        return rows


def browser_cookies():
    import http.cookiejar
    from pathlib import Path
    path = os.getenv("UDL_COOKIE_FILE")
    if not path or not Path(path).is_file():
        return []
    jar = http.cookiejar.MozillaCookieJar(path)
    jar.load(ignore_discard=True)
    out = []
    for cookie in jar:
        try:
            url("https://" + cookie.domain.lstrip("."))
        except ValueError:
            continue
        item = {"name": cookie.name, "value": cookie.value, "domain": cookie.domain,
                "path": cookie.path, "secure": cookie.secure}
        if cookie.expires:
            item["expires"] = cookie.expires
        out.append(item)
    return out[:250]


REGISTRY = {engine.name: engine for engine in (Direct(), Static(), YtDlp(), Streamlink(), Browser())}


async def discover(ctx, progress, browser_slots):
    quality = ctx.options["quality"]
    picked = ctx.options["engine"]
    order = [picked] if picked != "auto" else ctx.config["engines"]
    seen = {}
    described = set()
    limit = 45 if ctx.options["deep"] else 23
    for name in order:
        if name == "browser" and picked == "auto" and ctx.options["mode"] == "auto" and not ctx.options["deep"]:
            usable = [item for item in seen.values() if item.status == "validated" and not is_ad_media(item.url)
                      and not SEGMENT.search(urlsplit(item.url).path)]
            if quality and any((item.height == quality or quality in item.renditions)
                               and (item.audio is not False or item.audio_url) and selection_key(item, quality)[1] for item in usable):
                ctx.log(name, "Deferred browser scan because a lightweight source matches the requested resolution")
                continue
        progress("browser_scanning" if name == "browser" else "fetching" if name == "direct" else "extracting", name)
        ctx.log(name, "Started discovery")
        try:
            if name == "browser":
                async with browser_slots():
                    async with asyncio.timeout(min(120, ctx.config["browser_timeout"] * (2 if ctx.options["deep"] else 1)) + 17):
                        rows = await REGISTRY[name].discover(ctx)
            else:
                async with asyncio.timeout(ctx.config["engine_timeout"] + 1):
                    rows = await REGISTRY[name].discover(ctx)
        except Exception as exc:
            ctx.log(name, f"Discovery failed ({type(exc).__name__})")
            continue
        ctx.log(name, f"Found {len(rows)} candidate hints")
        progress("validating", name)
        best_hints = sorted(rows, key=lambda item: rank(item, quality), reverse=True)[:limit]
        probes = asyncio.Semaphore(4 if ctx.config["mode"] == "normal" else 2)

        async def probe(item):
            if item.drm:
                return item
            old = seen.get(item.id)
            if old and old.status == "validated" and item.confidence <= old.confidence and not item.headers.keys() - old.headers.keys():
                return old
            async with probes:
                try:
                    return await asyncio.wait_for(inspect(ctx.http, item), min(22, ctx.config["engine_timeout"]))
                except TimeoutError:
                    item.status, item.reason = "rejected", "Validation timed out"
                    return item

        candidates = await asyncio.gather(*(probe(item) for item in best_hints))
        unknown = {item.id: item for item in candidates if item.status == "validated" and item.kind not in MANIFESTS
                   and not item.height and item.id not in described and not SEGMENT.search(urlsplit(item.url).path)}
        targets = sorted(unknown.values(), key=lambda item: selection_key(item, quality), reverse=True)[:6]
        described.update(item.id for item in targets)

        async def describe(item):
            async with probes:
                try:
                    return await describe_progressive(ctx.http, item)
                except (ValueError, RuntimeError, OSError, ToolFailure, TimeoutError):
                    return False

        if targets:
            results = await asyncio.gather(*(describe(item) for item in targets))
            ctx.log(name, f"Measured video resolution for {sum(results)} of {len(targets)} progressive sources")
        for item in candidates:
            if item.status == "rejected":
                ctx.log(name, f"Candidate rejected: {item.reason}")
            prior = seen.get(item.id)
            if prior is None or item.drm or prior.status != "protected" and (
                item.status == "validated" and prior.status != "validated" or
                item.status == prior.status and selection_key(item, quality) > selection_key(prior, quality)
            ):
                seen[item.id] = item
        ctx.log(name, f"Validated {sum(item.status == 'validated' for item in seen.values())} unique sources so far")
        direct_hit = name == "direct" and any(item.status in ("validated", "protected") for item in seen.values())
        if direct_hit:
            break
    ordered = sorted(seen.values(), key=lambda item: selection_key(item, quality), reverse=True)
    if ctx.browser_settled and not any(item.status in {"validated", "protected"} for item in ordered):
        ctx.log("browser", "No media passed validation after the normal scan; retrying with the full scan window")
        ctx.browser_settled = False
        followup = Context(ctx.page, ctx.http, ctx.options | {"engine": "browser", "deep": True}, ctx.config, ctx.log)
        extended = await discover(followup, progress, browser_slots)
        combined = {item.id: item for item in ordered}
        combined.update({item.id: item for item in extended})
        ordered = sorted(combined.values(), key=lambda item: selection_key(item, quality), reverse=True)
    return ordered[:140]
