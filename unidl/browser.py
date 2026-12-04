import asyncio
import contextlib
import os
from collections import Counter
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from playwright.async_api import async_playwright

from .config import PROXY
from .fetch import context_headers
from .media import ADS, SEGMENT, Candidate, is_ad_host, is_ad_media
from .net import url
from .suggest import MEDIA_URL, address, extract_refs

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
slots = asyncio.Semaphore(int(os.getenv("UDL_BROWSER_CAPACITY", "1")))

INIT = """(() => {
  const state = {drm:false, blobs:0, urls:[], mse:0};
  Object.defineProperty(window, '__udl', {value:state});
  const remember = value => {
    if (typeof value === 'string' && state.urls.length < 200 && value.length < 8192) state.urls.push(value);
  };
  window.addEventListener('encrypted', () => state.drm = true, true);
  const access = navigator.requestMediaKeySystemAccess;
  if (access) navigator.requestMediaKeySystemAccess = function(...args) {
    state.drm = true;
    return access.apply(this,args);
  };
  const make = URL.createObjectURL;
  URL.createObjectURL = function(obj) {
    state.blobs++;
    if (window.MediaSource && obj instanceof MediaSource) state.mse++;
    return make.call(this,obj);
  };
  const fetcher = window.fetch;
  window.fetch = function(input,...args) {
    remember(typeof input === 'string' ? input : input?.url);
    return fetcher.call(this,input,...args);
  };
  const open = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(method, input, ...args) {
    remember(String(input));
    return open.call(this,method,input,...args);
  };
  const append = window.SourceBuffer?.prototype.appendBuffer;
  if (append) SourceBuffer.prototype.appendBuffer = function(...args) {
    state.mse++;
    return append.apply(this,args);
  };
})();"""

DOM = """() => {
  const state = window.__udl || {};
  const media = [...document.querySelectorAll('video,audio')].slice(0, 24).map(v => ({
    src: v.currentSrc || v.src, w:v.videoWidth,h:v.videoHeight,d:Number.isFinite(v.duration)?v.duration:null,
    audio:v.tagName==='AUDIO', encrypted:!!v.mediaKeys
  }));
  const refs = [...document.querySelectorAll('video source,audio source,meta[property="og:video"],[data-video],[data-src]')].slice(0, 60)
    .map(n=>n.src || n.content || n.dataset.video || n.dataset.src);
  const add = item => {
    if (typeof item === 'string') { if (refs.length < 90) refs.push(item); }
    else if (Array.isArray(item)) item.slice(0,12).forEach(add);
    else if (item && typeof item === 'object') add(item.file || item.src || item.sources || item.manifest);
  };
  try { if (window.jwplayer) add(window.jwplayer().getPlaylistItem()); } catch {}
  try { Object.values(window.videojs?.getPlayers?.() || {}).slice(0,8).forEach(p=>add(p.currentSources())); } catch {}
  try { add(window.player?.getAssetUri?.()); add(window.player?.source); add(window.hls?.url); add(window.player?.getClip?.()); } catch {}
  const observed = [...(state.urls||[]), ...performance.getEntriesByType('resource').filter(x=>['video','audio'].includes(x.initiatorType)).map(x=>x.name)];
  return {media, refs, observed:observed.slice(0,200), drm:!!state.drm, blobs:state.blobs||0,mse:state.mse||0,title:document.title};
}"""

PLAY = """() => {
  for (const v of [...document.querySelectorAll('video')].slice(0,8)) {
    v.muted=true;
    if (v.paused && (v.currentSrc || v.src || v.querySelector('source'))) v.play().catch(()=>{});
  }
  window.scrollBy(0, Math.max(300,window.innerHeight*.8));
}"""
PLAY_SELECTOR = '.vjs-big-play-button, .jw-icon-playback, .plyr__control--overlaid, .fp-play, [data-plyr="play"], button[aria-label="Play"], button[title="Play"]'
SETTLED_NOTE = "Ended normal scan after media discovery settled"


def navigation_failure(exc):
    message = str(exc)
    for code, reason in {
        "ERR_CONNECTION_RESET": "the HTTPS connection was reset",
        "ERR_CONNECTION_CLOSED": "the HTTPS connection closed before the page loaded",
        "ERR_SSL_PROTOCOL_ERROR": "the HTTPS handshake failed",
        "ERR_TUNNEL_CONNECTION_FAILED": "the outbound proxy could not establish an HTTPS tunnel",
        "ERR_PROXY_CONNECTION_FAILED": "Chromium could not reach the outbound proxy",
        "ERR_NAME_NOT_RESOLVED": "the hostname did not resolve",
        "ERR_TIMED_OUT": "the connection timed out",
        "ERR_CONNECTION_TIMED_OUT": "the connection timed out",
        "ERR_CONNECTION_REFUSED": "the connection was refused",
        "ERR_CERT_": "the HTTPS certificate could not be verified",
    }.items():
        if "net::" + code in message:
            return reason
    if type(exc).__name__ == "TimeoutError":
        return "the page did not finish loading before the browser timeout"
    return "Chromium did not receive a page response"


async def scan(page_url, seconds, deep, cookies=(), mode="low", proxy=PROXY):
    counters = Counter()
    seen = {}
    notes = []
    browser_title = ""
    clock = asyncio.get_running_loop().time
    deadline = clock() + seconds
    last_discovery = None
    has_media_response = False

    def add(raw, base, *, headers=None, confidence=0.48, meta=None, media_response=False):
        nonlocal last_discovery, has_media_response
        target = address(base, raw)
        if not target or is_ad_media(target) or (len(seen) >= 130 and target not in seen):
            return
        old = seen.get(target)
        if old is None:
            seen[target] = Candidate(target, page_url, "browser", confidence=confidence)
        item = seen[target]
        path = urlsplit(target).path
        if not ADS.search(path) and not SEGMENT.search(path):
            if old is None and confidence >= 0.55 or (meta and meta.get("height") and meta["height"] != item.height):
                last_discovery = clock()
            if media_response and not has_media_response:
                has_media_response = True
                last_discovery = clock()
        item.confidence = max(item.confidence, confidence)
        if headers:
            item.headers |= context_headers(headers)
        for attr, value in (meta or {}).items():
            if value is not None:
                setattr(item, attr, value)

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=True, chromium_sandbox=os.getenv("UDL_CHROMIUM_SANDBOX", "1") != "0",
            args=["--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp", "--disable-background-networking"],
            timeout=min(seconds * 1000, 15000),
        )
        notes.append(f"Chromium launched ({browser.version})")
        try:
            context = await browser.new_context(proxy={"server": proxy, "bypass": "<-loopback>"}, service_workers="block",
                                                accept_downloads=False, viewport={"width": 1280, "height": 800})
            if cookies:
                await context.add_cookies(list(cookies))

            async def route_request(route):
                try:
                    url(route.request.url)
                except ValueError:
                    await route.abort()
                    return
                resource = route.request.resource_type
                if (is_ad_host(route.request.url)
                        or resource in {"media", "fetch", "xhr"} and is_ad_media(route.request.url)):
                    counters["ad requests blocked"] += 1
                    await route.abort("blockedbyclient")
                    return
                if route.request.resource_type in ({"font", "image"} if mode == "low" else {"font"}):
                    await route.abort()
                    return
                await route.continue_()

            await context.route("**/*", route_request)
            await context.add_init_script(INIT)
            page = await context.new_page()
            page.on("popup", lambda popup: asyncio.create_task(popup.close()))
            pending = set()

            async def on_response(response):
                request = response.request
                headers = response.headers
                mime = headers.get("content-type", "").lower()
                disposition = headers.get("content-disposition", "")
                media = (request.resource_type == "media" or MEDIA_URL.search(response.url)
                         or mime.startswith(("video/", "audio/")) or any(x in mime for x in ("mpegurl", "dash+xml"))
                         or MEDIA_URL.search(disposition.rstrip('"'))
                         or request.resource_type in {"fetch", "xhr"} and "octet-stream" in mime)
                if media and request.method == "GET":
                    counters["media requests"] += 1
                    counters["manifest hints"] += bool("mpegurl" in mime or "dash+xml" in mime or ".m3u8" in response.url or ".mpd" in response.url)
                    add(response.url, response.url, headers=await request.all_headers(), confidence=0.69,
                        media_response=response.ok and bool(MEDIA_URL.search(response.url) or mime.startswith("video/")
                                                             or "mpegurl" in mime or "dash+xml" in mime))
                length = headers.get("content-length", "")
                inspect_body = (length.isdigit() and 0 < int(length) <= 96000
                                and not headers.get("content-encoding") and counters["bodies"] < 32
                                and request.resource_type in {"fetch", "xhr"} and response.ok)
                if inspect_body:
                    counters["bodies"] += 1
                    from .media import detect
                    with contextlib.suppress(Exception):
                        body = await asyncio.wait_for(response.body(), 2)
                        if detect(body) and request.method == "GET":
                            add(response.url, response.url, headers=await request.all_headers(), confidence=0.73, media_response=True)
                        elif "json" in mime or body.lstrip().startswith((b"{", b"[")):
                            for value in extract_refs(body.decode(errors="replace")):
                                add(value, response.url, confidence=0.55)

            def schedule(response):
                if len(pending) < 24 and counters["responses"] < 1500:
                    counters["responses"] += 1
                    task = asyncio.create_task(on_response(response))
                    pending.add(task)
                    def done(result):
                        pending.discard(result)
                        if not result.cancelled():
                            result.exception()
                    task.add_done_callback(done)

            context.on("response", schedule)
            clicked = set()
            try:
                navigation_failed = None
                try:
                    response = await page.goto(page_url, wait_until="domcontentloaded", timeout=min(12000, seconds * 450))
                    notes.append(f"Page navigation returned HTTP {response.status}" if response else "Page navigation returned no HTTP response")
                    if response and response.status >= 400:
                        navigation_failed = f"the website returned HTTP {response.status}"
                except Exception as exc:
                    navigation_failed = navigation_failure(exc)
                if navigation_failed:
                    notes.append(f"Page navigation failed: {navigation_failed}")
                    # A page may still be usable after a DOMContentLoaded timeout.
                    # A network error document has no media to scan.
                    if page.url in ("about:blank", "chrome-error://chromewebdata/"):
                        deadline = min(deadline, asyncio.get_running_loop().time())
                minimum_scan_end = clock() + 7
                while asyncio.get_running_loop().time() < deadline - 0.4:
                    for frame in page.frames[:16 if deep else 8]:
                        remaining = deadline - asyncio.get_running_loop().time()
                        if remaining < 0.4:
                            break
                        try:
                            async with asyncio.timeout(min(2, remaining)):
                                await frame.evaluate(PLAY)
                                button = frame.locator(PLAY_SELECTOR).first
                                if frame not in clicked and await button.is_visible():
                                    await button.click(timeout=450, no_wait_after=True)
                                    clicked.add(frame)
                                info = await frame.evaluate(DOM)
                                browser_title = browser_title or str(info["title"])[:250]
                                counters["video elements"] = max(counters["video elements"], len(info["media"]))
                                counters["blob or MediaSource activity"] = max(counters["blob or MediaSource activity"], info["blobs"] + info["mse"])
                                counters["encrypted playback signals"] |= bool(info["drm"] or any(m["encrypted"] for m in info["media"]))
                                for entry in info["media"]:
                                    add(entry["src"], frame.url, confidence=0.77,
                                        meta={"width": entry["w"] or None, "height": entry["h"] or None, "duration": entry["d"],
                                              "audio": False if entry["audio"] else None})
                                for ref in info["refs"]:
                                    add(ref, frame.url, confidence=0.56)
                                for ref in info["observed"][:80]:
                                    if isinstance(ref, str) and (deep or MEDIA_URL.search(ref)):
                                        add(ref, frame.url, confidence=0.34)
                        except Exception:
                            continue
                    playback = bool(counters["blob or MediaSource activity"] and counters["video elements"]
                                    and sum(item.confidence >= 0.55 and not ADS.search(urlsplit(item.url).path)
                                            and not SEGMENT.search(urlsplit(item.url).path) for item in seen.values()) >= 2)
                    if (not deep and not navigation_failed and not pending and (has_media_response or playback)
                            and last_discovery is not None
                            and clock() >= minimum_scan_end and clock() - last_discovery >= 2.5):
                        notes.append(SETTLED_NOTE)
                        break
                    await asyncio.sleep(min(0.85, max(0, deadline - clock())))
            finally:
                for task in list(pending):
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            for item in seen.values():
                item.title = browser_title
                try:
                    if "cookie" not in item.headers:
                        available = await context.cookies([item.url])
                        if available:
                            item.headers["cookie"] = "; ".join(f"{c['name']}={c['value']}" for c in available)
                except Exception:
                    pass
        finally:
            await browser.close()
    notes.append(f"Observed {counters['video elements']} media elements, {counters['media requests']} media requests and {counters['manifest hints']} manifest hints")
    if counters["blob or MediaSource activity"]:
        notes.append("Observed blob or MediaSource playback. Only retrievable HTTP sources are offered.")
    blocked = counters["ad requests blocked"]
    if blocked:
        notes.append(f"Blocked {blocked} likely ad request{'s' if blocked != 1 else ''}")
    return list(seen.values()), notes, bool(counters["encrypted playback signals"])


@app.get("/health")
async def health():
    return {"ok": True}


@app.post("/scan")
async def scan_endpoint(request: Request):
    async with slots:
        try:
            payload = await request.json()
            limit = max(3, min(120, int(payload["seconds"])))
            async with asyncio.timeout(limit + 14):
                results, notes, protected = await scan(url(payload["url"]), limit, bool(payload["deep"]),
                                                       payload.get("cookies", []), payload.get("mode", "low"))
            return {"candidates": [item.serialize() for item in results], "notes": notes, "protected": protected}
        except Exception as exc:
            reason = str(exc).lower()
            if any(hint in reason for hint in ("no usable sandbox", "failed to move to new namespace", "(namespace sandbox)")):
                raise HTTPException(502, "The Linux host prevented Chromium from creating its sandbox") from None
            raise HTTPException(502, f"Browser scan failed ({type(exc).__name__})") from None
