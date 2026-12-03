"""Expose one scoped set of validated media resources to FFmpeg on loopback."""
import asyncio
import contextlib
import hashlib
import re
import socket
from contextlib import asynccontextmanager
from urllib.parse import urljoin

import httpx
import uvicorn
from defusedxml import ElementTree
from starlette.applications import Starlette
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route
from xml.etree.ElementTree import Element, tostring

from .fetch import MAX_BODY, read_prefix, stream
from .media import detect, parse_dash, parse_hls, scoped_headers
from .net import url

URI = re.compile(r'URI="([^"]+)"')
MANIFEST_MIME = {"hls": "application/vnd.apple.mpegurl", "dash": "application/dash+xml"}


class Relay:
    def __init__(self, http, byte_budget=None):
        self.http = http
        self.byte_budget = byte_budget
        self.mapping = {}
        self.protected = False
        self.app = Starlette(routes=[Route("/r/{token}/{rest:path}", self.get)])

    def resource(self, target, root, headers, kind=""):
        target = url(target)
        # Keep DASH template tokens in the outbound relative path so FFmpeg can expand them.
        target = target.split("#", 1)[0]
        where = target.rfind("/", 0, target.find("?") if "?" in target else len(target)) + 1
        base, leaf = target[:where], target[where:]
        if "$" in base:
            where = target.rfind("/", 0, target.index("$")) + 1
            base, leaf = target[:where], target[where:]
        key = hashlib.sha256(repr((base, root, headers, kind)).encode()).hexdigest()[:24]
        if len(self.mapping) >= 4096 and key not in self.mapping:
            raise ValueError("Manifest routing limit exceeded")
        self.mapping[key] = base, root, headers, kind
        return self.base_url + f"/r/{key}/{leaf}"

    def rewrite_hls(self, payload, current, root, headers):
        encrypted, _, _, _ = parse_hls(payload, current)
        if encrypted:
            self.protected = True
            raise ValueError("HLS encryption detected")
        lines = []
        for line in payload.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                line = self.resource(urljoin(current, line), root, headers)
            elif 'URI="' in line:
                line = URI.sub(lambda m: f'URI="{self.resource(urljoin(current, m[1]), root, headers)}"', line)
            lines.append(line)
        return "\n".join(lines) + "\n"

    def rewrite_dash(self, payload, current, root, headers):
        if parse_dash(payload)[0]:
            self.protected = True
            raise ValueError("DASH content protection detected")
        doc = ElementTree.fromstring(payload)
        links = {"media", "initialization", "index", "sourceURL", "href"}
        namespace = doc.tag.split("}")[0] + "}" if "}" in doc.tag else ""
        ignored = {"Location", "PatchLocation", "UTCTiming", "ProgramInformation"}

        def visit(node, base):
            options = [child for child in node if child.tag.rsplit("}", 1)[-1] == "BaseURL"]
            if options:
                base = urljoin(base, options[0].text or "")
                for child in options:
                    node.remove(child)
            for key in list(node.attrib):
                local = key.rsplit("}", 1)[-1]
                if local == "href" or local == "actuate":
                    del node.attrib[key]
                elif local in links and node.attrib[key]:
                    node.attrib[key] = self.resource(urljoin(base, node.attrib[key]), root, headers)
            for child in list(node):
                if child.tag.rsplit("}", 1)[-1] in ignored:
                    node.remove(child)
                else:
                    visit(child, base)
            if options and not base.endswith("/"):
                entry = Element(namespace + "BaseURL")
                entry.text = self.resource(base, root, headers)
                node.insert(0, entry)

        visit(doc, current)
        return tostring(doc, encoding="utf-8")

    async def get(self, request):
        if self.byte_budget == 0:
            return Response(status_code=503)
        token = request.path_params["token"]
        if token not in self.mapping:
            return Response(status_code=404)
        upstream, root, headers, expected = self.mapping[token]
        raw = request.scope["raw_path"].decode("ascii").split(f"/r/{token}/", 1)[-1]
        if raw.startswith("/") or ":" in raw.split("/", 1)[0]:
            return Response(status_code=400)
        target = upstream + raw + (("?" + request.url.query) if request.url.query else "")
        forwarded = scoped_headers(headers, root, target) | {"Accept-Encoding": "identity"}
        if expected == "progressive" and request.headers.get("range"):
            forwarded["Range"] = request.headers["range"]
        manager = stream(self.http, target, forwarded)
        entered = False
        handed_off = False
        try:
            current, response = await manager.__aenter__()
            entered = True
            response.raise_for_status()
            blocks = response.aiter_bytes()
            first = b"" if expected == "progressive" else await anext(blocks, b"")
            mime = response.headers.get("content-type", "")
            kind = detect(first) or (expected if expected in MANIFEST_MIME else "")
            if expected != "progressive" and not kind and ("mpegurl" in mime or "dash+xml" in mime):
                kind = "hls" if "mpegurl" in mime else "dash"
            if kind in MANIFEST_MIME:
                buffer = bytearray(first)
                async for block in blocks:
                    buffer.extend(block)
                    if len(buffer) > MAX_BODY:
                        raise ValueError("Manifest exceeds inspection limit")
                out = (self.rewrite_hls(buffer.decode("utf-8-sig"), current, root, headers)
                       if kind == "hls" else self.rewrite_dash(buffer, current, root, headers))
                return Response(out, media_type=MANIFEST_MIME[kind])
            if expected != "progressive" and request.headers.get("range"):
                await manager.__aexit__(None, None, None)
                entered = False
                manager = stream(self.http, target, forwarded | {"Range": request.headers["range"]})
                _, response = await manager.__aenter__()
                entered = True
                response.raise_for_status()
                blocks = response.aiter_bytes()
                first = b""

            async def chunks():
                try:
                    if first:
                        yield first
                    async for block in blocks:
                        if self.byte_budget is not None:
                            allowed = self.byte_budget
                            self.byte_budget = max(0, allowed - len(block))
                            if len(block) > allowed:
                                if allowed:
                                    yield block[:allowed]
                                break
                        yield block
                finally:
                    await manager.__aexit__(None, None, None)

            output_headers = {k: v for k, v in response.headers.items() if k in {"content-range", "accept-ranges"}}
            if self.byte_budget is None and response.headers.get("content-length") and not response.headers.get("content-encoding"):
                output_headers["content-length"] = response.headers["content-length"]
            handed_off = True
            return StreamingResponse(chunks(), status_code=response.status_code, media_type=mime or "application/octet-stream", headers=output_headers)
        except (ValueError, httpx.HTTPError, UnicodeError, OSError):
            return Response(status_code=502)
        finally:
            if entered and not handed_off:
                await manager.__aexit__(None, None, None)


@asynccontextmanager
async def relay(http, byte_budget=None):
    server = Relay(http, byte_budget)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(64)
        listener.setblocking(False)
        server.base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        runner = uvicorn.Server(uvicorn.Config(server.app, log_config=None, access_log=False, lifespan="off", timeout_graceful_shutdown=1))
        # Uvicorn's application server normally installs process-wide signal handlers.
        runner.capture_signals = contextlib.nullcontext
        task = asyncio.create_task(runner.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(4):
                while not runner.started:
                    if task.done():
                        raise RuntimeError("Media relay could not start")
                    await asyncio.sleep(0.01)
            yield server
        finally:
            runner.should_exit = True
            try:
                await asyncio.wait_for(task, 3)
            except TimeoutError:
                pass
