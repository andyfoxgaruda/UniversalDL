"""Controlled webpage and media fixtures used by native and browser tests."""
import asyncio
import re
import socket
import threading
import time
from contextlib import contextmanager

import uvicorn
from starlette.applications import Starlette
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route


@contextmanager
def listen(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            until = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < until:
                time.sleep(0.04)
            if not server.started:
                raise RuntimeError("Test server could not start")
            yield listener.getsockname()[1]
        finally:
            server.should_exit = True
            thread.join(timeout=5)


def application(directory):
    async def routes(request):
        path = request.path_params["path"]
        if path == "static":
            return HTMLResponse('<title>Fixture video</title><a href="/ad.mp4" download>Ad</a>'
                                '<video><source src="/main.mp4"></video><iframe src="/frame"></iframe>'
                                '<script type="application/ld+json">{"contentUrl":"/invalid.mp4"}</script>')
        if path == "dynamic":
            return HTMLResponse('<title>Browser fixture</title><iframe src="/frame"></iframe>'
                                "<script>fetch('/ad.mp4').catch(() => {});</script>")
        if path == "ads-only":
            return HTMLResponse('<video src="/ad.mp4"></video>')
        if path == "qualities":
            return HTMLResponse('<title>Quality fixture</title><video><source src="/main.mp4">'
                                '<source src="/high.mp4"></video>')
        if path == "frame":
            return HTMLResponse('<iframe src="/inner"></iframe>')
        if path == "inner":
            return HTMLResponse("""
                <script>
                setTimeout(async () => {
                  const json = await fetch('/api/media').then(response=>response.json());
                  const video = document.createElement('video');
                  const body = await fetch(json.streamUrl, {headers: {'X-Media-Fixture':'required'}}).then(r=>r.blob());
                  video.src=URL.createObjectURL(body);
                  video.autoplay=true;
                  video.muted=true;
                  document.body.appendChild(video);
                }, 1350);
                </script>""")
        if path == "api/media":
            return JSONResponse({"streamUrl": "/protected-endpoint"},
                                headers={"Set-Cookie": "fixture=granted; Path=/; HttpOnly"})
        if path == "protected-endpoint":
            if request.cookies.get("fixture") != "granted" or request.headers.get("X-Media-Fixture") != "required":
                return Response("Header context required", status_code=403)
            return FileResponse(directory / "main.mp4", media_type="video/mp4")
        if path == "drm":
            return Response('#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="missing"\n#EXTINF:3,\nhls_0.ts\n#EXT-X-ENDLIST\n')
        if path == "widevine":
            return Response('<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet><ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/></AdaptationSet></Period></MPD>')
        if path == "invalid.mp4":
            return HTMLResponse("<title>Not a video</title>")
        if path == "master":
            return Response("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=550000,RESOLUTION=320x180\nextless-hls\n")
        if path == "master-drm":
            return Response("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=550000,RESOLUTION=320x180\ndrm\n")
        mapping = {"extless-hls": "playlist.m3u8", "extless-dash": "manifest.mpd", "extless": "main.mp4"}
        name = mapping.get(path, path)
        if not re.fullmatch(r"[\w.-]+", name) or not (directory / name).is_file():
            return Response(status_code=404)
        return FileResponse(directory / name, media_type="application/octet-stream", headers={"ETag": '"fixture-v1"'})

    return Starlette(routes=[Route("/{path:path}", routes)])
