import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

import httpx

from .fetch import context_headers, fetch_failure, stream
from .media import MANIFESTS, Candidate, inspect, resolution_order, scoped_headers
from .proc import ToolFailure, run
from .relay import relay
from .storage import require_storage

RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")


class IncompleteTransfer(ToolFailure):
    pass


async def direct(http, address, headers, destination, settings, progress, guard, report=None):
    retries = min(settings["retries"], 3)
    for attempt in range(retries + 1):
        guard()
        try:
            return await transfer_file(http, address, headers, destination, settings, progress, guard, report)
        except (httpx.TransportError, httpx.HTTPStatusError, IncompleteTransfer) as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            retryable = status is None or status in {408, 425, 429, 500, 502, 503, 504}
            if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError)):
                reason = "Source closed the connection before the transfer finished"
            else:
                reason = str(exc) if isinstance(exc, IncompleteTransfer) else fetch_failure(exc)
            if not retryable or attempt == retries:
                raise ToolFailure(reason) from None
            if report:
                report(f"{reason}. Retrying the same quality (retry {attempt + 1} of {retries})")
            await asyncio.sleep(min(2 ** attempt, 5))


async def transfer_file(http, address, headers, destination, settings, progress, guard, report):
    marker = destination.with_suffix(destination.suffix + ".json")
    offset = 0
    fingerprint = hashlib.sha256(address.encode()).hexdigest()
    validator = ""
    try:
        state = json.loads(marker.read_text())
        if state["source"] == fingerprint and destination.is_file() and state.get("complete"):
            expected = state.get("total")
            if expected and destination.stat().st_size == expected:
                progress(1.0, None, 0, expected)
                return
        if state["source"] == fingerprint and state["validator"] and destination.is_file():
            offset = destination.stat().st_size
            validator = state["validator"]
    except (OSError, ValueError, KeyError):
        pass
    request_headers = context_headers(headers) | {"accept-encoding": "identity"}
    if offset:
        request_headers |= {"Range": f"bytes={offset}-", "If-Range": validator}
    async with stream(http, address, request_headers) as (_, response):
        if offset and response.status_code == 416:
            destination.unlink(missing_ok=True)
            marker.unlink(missing_ok=True)
            return await transfer_file(http, address, headers, destination, settings, progress, guard, report)
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity") != "identity":
            raise ToolFailure("Server encoded the file despite an identity request")
        size = int(response.headers.get("content-length") or 0)
        if response.status_code == 206:
            match = RANGE.fullmatch(response.headers.get("content-range", ""))
            if not match or int(match[1]) != offset or not offset <= int(match[2]) < int(match[3]):
                raise ToolFailure("Server returned an incompatible byte range")
            total = int(match[3])
        else:
            offset, total = 0, size
        threshold = settings["min_free_mib"] * 1024 * 1024
        require_storage(threshold + max(0, total - offset))
        etag = response.headers.get("etag", "")
        response_validator = (etag if not etag.startswith("W/") else "") or response.headers.get("last-modified")
        if offset and response_validator and validator != response_validator:
            destination.unlink(missing_ok=True)
            marker.unlink(missing_ok=True)
            raise IncompleteTransfer("Source changed during the transfer")
        receipt = {"source": fingerprint, "validator": response_validator or (validator if offset else "")}
        if offset and report:
            report(f"Resuming the same source from {offset} bytes")
        with destination.open("ab" if offset else "wb") as file:
            marker.write_text(json.dumps(receipt))
            start = last = time.monotonic()
            finished = offset
            async for block in response.aiter_raw():
                file.write(block)
                finished += len(block)
                now = time.monotonic()
                if now - last > 0.6:
                    guard()
                    speed = (finished - offset) / max(now - start, 0.01)
                    progress(finished / total if total else None, speed, max(0, total - finished) / speed if total and speed else None, total or None)
                    last = now
            file.flush()
            os.fsync(file.fileno())
        if not finished or total and finished != total:
            raise IncompleteTransfer("Transferred file size does not match the response")
        marker.write_text(json.dumps(receipt | {"complete": True, "total": finished}))
        progress(1.0, None, 0, finished)


async def probe(path, timeout=20, *, remote=False, kind=""):
    args = ["ffprobe", "-v", "error", "-protocol_whitelist", "http,tcp" if remote else "file",
            "-show_format", "-show_streams", "-of", "json"]
    if remote:
        args += ["-rw_timeout", "15000000"]
    if kind == "hls":
        args += ["-allowed_extensions", "ALL", "-f", "hls"]
    if kind == "dash":
        args += ["-allowed_extensions", "ALL", "-f", "dash"]
    progressive = {"mp4": "mov", "m4v": "mov", "mov": "mov", "webm": "matroska", "mkv": "matroska",
                   "ts": "mpegts", "avi": "avi", "flv": "flv", "ogv": "ogg"}
    if remote and kind in progressive:
        args += ["-probesize", "1048576", "-analyzeduration", "2000000", "-f", progressive[kind]]
    return json.loads(await run(args + ["-i", path], timeout))


async def describe_progressive(http, item):
    async with relay(http, byte_budget=8 * 1024 * 1024) as feed:
        address = feed.resource(item.url, item.url, item.headers, "progressive")
        try:
            data = await probe(address, timeout=10, remote=True, kind=item.kind)
        except (OSError, TimeoutError, ToolFailure, ValueError):
            return False
    try:
        info = verify(data)
    except ToolFailure as exc:
        item.drm = "Encrypted" in str(exc)
        item.status = "protected" if item.drm else "rejected"
        item.reason = str(exc)
        return False
    item.width, item.height, item.duration = info["width"], info["height"], info["duration"] or item.duration
    item.audio, item.codec = info["audio"], info["codec"]
    video = next((s for s in data["streams"] if s.get("width") == info["width"] and s.get("height") == info["height"]), {})
    bit_rate = video.get("bit_rate") or data.get("format", {}).get("bit_rate") or ""
    if str(bit_rate).isdigit():
        item.bitrate = int(bit_rate) / 1000
    return True


def source_format(item, choice):
    if choice in ("mp4", "mkv"):
        return choice
    if item.audio_url or item.kind in MANIFESTS:
        return "mkv"
    return item.kind


async def mux(args, output, fmt, timeout, progress, duration=None):
    fragments = ""
    baseline = time.monotonic()

    def analyze(chunk):
        nonlocal fragments
        fragments += chunk
        while "\n" in fragments:
            line, fragments = fragments.split("\n", 1)
            key, _, value = line.strip().partition("=")
            if key == "out_time_us" and value.lstrip("-").isdigit() and duration:
                elapsed = int(value) / 1e6
                projected = max(0, duration - elapsed) * (time.monotonic() - baseline) / max(elapsed, 0.01)
                progress(max(0, min(0.995, elapsed / duration)), None, projected, None)

    format_name = {"mkv": "matroska", "ts": "mpegts", "ogv": "ogg"}.get(fmt, fmt)
    mp4_options = ["-movflags", "+faststart"] if fmt == "mp4" else []
    await run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-progress", "pipe:1",
               *args, "-c", "copy", *mp4_options, "-f", format_name, output], timeout, line=analyze)


def hls_variant(variants, quality):
    return max(variants, key=lambda item: (resolution_order(item["height"], quality), item.get("bandwidth") or 0))


def stream_mapping(info, quality):
    video = [s for s in info.get("streams", []) if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")]
    if not video:
        raise ToolFailure("Stream has no video track")
    selected = hls_variant([{"height": s.get("height"), "index": s["index"],
                             "bandwidth": int(s.get("bit_rate") or 0)} for s in video], quality)
    return ["-map", f"0:{selected['index']}", "-map", "0:a:0?", "-map", "0:s?"]


async def adaptive(http, item, output, fmt, job_options, settings, progress):
    timeout = settings["download_timeout"]
    async with relay(http) as feed:
        source, audio = item.url, None
        if item.kind == "hls" and item.variants:
            variant = hls_variant(item.variants, job_options["quality"])
            source, audio = variant["url"], variant["audio"]
        entry = feed.resource(source, item.url, item.headers, item.kind)
        base = ["-protocol_whitelist", "http,tcp", "-rw_timeout", "20000000",
                "-allowed_extensions", "ALL", "-f", item.kind, "-i", entry]
        try:
            if audio:
                aud = feed.resource(audio, item.url, item.headers, "hls")
                base += ["-protocol_whitelist", "http,tcp", "-rw_timeout", "20000000", "-allowed_extensions", "ALL", "-f", "hls", "-i", aud]
                maps = ["-map", "0:v:0", "-map", "1:a:0", "-map", "0:s?"]
            elif item.kind == "dash":
                try:
                    info = await probe(entry, min(30, timeout), remote=True, kind="dash")
                    maps = stream_mapping(info, job_options["quality"])
                except (ToolFailure, TimeoutError):
                    if not item.live or feed.protected:
                        raise
                    maps = ["-map", "0:v:0", "-map", "0:a:0?", "-map", "0:s?"]
            else:
                maps = ["-map", "0:v:0", "-map", "0:a:0?", "-map", "0:s?"]
            if fmt == "mp4":
                maps = [value for value in maps] + ["-sn"]
            live = item.live
            duration = item.duration
            if source != item.url:
                selected = await inspect(http, Candidate(source, item.page, item.engine, headers=scoped_headers(item.headers, item.url, source)))
                if selected.drm:
                    feed.protected = True
                    raise ToolFailure("Encrypted HLS playlist")
                live, duration = selected.live or selected.status != "validated", selected.duration
            cap = ["-t", str(job_options["live_seconds"])] if live else []
            await mux(base + maps + cap, output, fmt, timeout, progress, job_options["live_seconds"] if live else duration)
        except (ToolFailure, TimeoutError):
            if feed.protected:
                raise ToolFailure("Encrypted or DRM-protected media is unsupported") from None
            tool = shutil.which("N_m3u8DL-RE")
            if not tool:
                raise
            output.unlink(missing_ok=True)
            master = feed.resource(item.url, item.url, item.headers, item.kind)
            with tempfile.TemporaryDirectory(dir=output.parent, prefix=output.stem + ".mux-") as scratch:
                live_limit = job_options["live_seconds"]
                clock = f"{live_limit // 3600:02}:{live_limit // 60 % 60:02}:{live_limit % 60:02}"
                await run([tool, master, "--no-log", "--thread-count", "2", "--save-dir", scratch,
                           "--tmp-dir", scratch, "--save-name", "result", "--live-record-limit", clock,
                           "--mux-after-done", f"format={fmt}:muxer=ffmpeg", "--auto-select"], timeout)
                result = Path(scratch) / f"result.{fmt}"
                if not result.is_file():
                    raise ToolFailure("Adaptive fallback produced no muxed video")
                result.replace(output)
        if feed.protected:
            raise ToolFailure("Encrypted or DRM-protected media is unsupported")


async def download(http, item, stem, settings, options, stage, progress, guard, report=None):
    fmt = source_format(item, options["container"])
    output = stem.with_suffix(f".final.{fmt}")
    output.unlink(missing_ok=True)
    if item.kind in MANIFESTS:
        await adaptive(http, item, output, fmt, options, settings, progress)
        return output
    incoming = stem.with_name(f"{stem.name}.{item.id}.source")
    await direct(http, item.url, item.headers, incoming, settings, progress, guard, report)
    if fmt == item.kind and not item.audio_url:
        return incoming
    stage("merging", item.engine)
    args = ["-protocol_whitelist", "file", "-i", incoming]
    if item.audio_url:
        audio = stem.with_name(f"{stem.name}.{item.id}.audio")
        await direct(http, item.audio_url, item.audio_headers, audio, settings, progress, guard, report)
        args += ["-protocol_whitelist", "file", "-i", audio, "-map", "0:v:0", "-map", "1:a:0"]
    else:
        args += ["-map", "0:v:0", "-map", "0:a?", "-map", "0:s?"] if fmt != "mp4" else ["-map", "0:v:0", "-map", "0:a?"]
    await mux(args, output, fmt, settings["download_timeout"], progress, item.duration)
    return output


async def embed_cover(source, stem, info, probe_data, timeout, report):
    fmt = info["format"]
    if fmt not in {"mp4", "m4v", "mkv"}:
        return source
    if fmt == "mkv" and not hasattr(os, "memfd_create"):
        report("Skipped MKV cover art because in-memory attachments are unavailable")
        return source
    streams = probe_data["streams"]
    if any(stream.get("disposition", {}).get("attached_pic") for stream in streams):
        return source
    output = stem.with_suffix(f".cover.{fmt}")
    ffmpeg = ["ffmpeg", "-v", "error", "-nostdin", "-y"]
    try:
        duration = info["duration"]
        offset = min(duration * 0.2, 30) if duration and duration > 0 else 0
        for position in dict.fromkeys((offset, 0)):
            cover = await run(ffmpeg + ["-protocol_whitelist", "file", "-ss", str(position), "-i", source,
                                       "-map", "0:V:0", "-frames:v", "1", "-vf", "scale='min(640,iw)':-2",
                                       "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1"], 15)
            if cover:
                break
        else:
            raise ToolFailure("FFmpeg did not produce a cover image")

        base = ffmpeg + ["-protocol_whitelist", "file", "-i", source]
        if fmt == "mkv":
            attachment = sum(stream.get("codec_type") == "attachment" for stream in streams)
            with os.fdopen(os.memfd_create("cover.jpg"), "wb") as image:
                image.write(cover)
                image.flush()
                fd = image.fileno()
                await run(base + ["-map", "0", "-c", "copy", "-attach", f"/proc/self/fd/{fd}",
                                  f"-metadata:s:t:{attachment}", "filename=cover.jpg",
                                  f"-metadata:s:t:{attachment}", "mimetype=image/jpeg", output],
                          timeout, pass_fds=(fd,))
        else:
            video = sum(stream.get("codec_type") == "video" for stream in streams)
            await run(base + ["-protocol_whitelist", "pipe", "-f", "mjpeg", "-i", "pipe:0",
                              "-map", "0", "-map", "1:v:0", "-c", "copy",
                              f"-disposition:v:{video}", "attached_pic", "-f", "mp4", output],
                      timeout, input_data=cover)
        result = await probe(output)
        verify(result)
        embedded = next((stream for stream in result["streams"]
                         if stream.get("disposition", {}).get("attached_pic")), None)
        if embedded is None:
            raise ToolFailure("The output file did not contain embedded cover art")
        info["cover_stream"] = embedded["index"]
    except (OSError, TimeoutError, ToolFailure, ValueError) as exc:
        report(f"Could not embed cover art ({type(exc).__name__}). Keeping the downloaded video.")
        return source
    return output


def verify(info):
    videos = [s for s in info.get("streams", []) if s.get("codec_type") == "video"
              and s.get("width", 0) > 0 and not s.get("disposition", {}).get("attached_pic")]
    if not videos:
        raise ToolFailure("FFprobe found no playable video track")
    if any(s.get("codec_tag_string") in ("encv", "enca") for s in info["streams"]):
        raise ToolFailure("Encrypted or DRM-protected media is unsupported")
    video = videos[0]
    try:
        duration = float(info.get("format", {}).get("duration", 0)) or None
    except ValueError:
        duration = None
    return {"width": video.get("width"), "height": video.get("height"), "codec": video.get("codec_name"),
            "audio": any(s.get("codec_type") == "audio" for s in info["streams"]), "duration": duration}
