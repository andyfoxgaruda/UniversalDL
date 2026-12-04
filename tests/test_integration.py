import asyncio
import json
import os
import shutil
import httpx
from contextlib import asynccontextmanager
import pytest
from playwright.sync_api import sync_playwright

from tests.fixtures import application, listen
from unidl import api, db, egress, fetch, storage, worker
from unidl.browser import SETTLED_NOTE, scan
from unidl.config import DEFAULTS
from unidl import download as downloader
from unidl.download import direct, download, embed_cover, probe, verify
from unidl.media import Candidate, inspect
from unidl.proc import ToolFailure, run

pytestmark = pytest.mark.integration
SOURCE = "http://fixture.example"


@asynccontextmanager
async def proxy_for(port, monkeypatch):
    original = egress.open_pinned

    async def connect(host, target_port):
        if host == "fixture.example" and target_port == 80:
            return await asyncio.open_connection("127.0.0.1", port)
        return await original(host, target_port)

    monkeypatch.setattr(egress, "open_pinned", connect)
    async with await asyncio.start_server(egress.handle, "127.0.0.1", 0) as server:
        proxy = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        monkeypatch.setattr(fetch, "PROXY", proxy)
        yield proxy


@asynccontextmanager
async def slot():
    yield


def disk(tmp_path, monkeypatch):
    root = tmp_path / "downloads"
    root.mkdir()
    monkeypatch.setattr(storage, "MEDIA", root)
    monkeypatch.setattr(worker, "MEDIA", root)
    monkeypatch.setattr(storage, "MARKER", ".drive")
    monkeypatch.setattr(storage, "STORAGE_ID", "fixture")
    (root / ".drive").write_text("fixture")
    return root


def config():
    return DEFAULTS | {"min_free_mib": 0, "retries": 0, "download_timeout": 60, "job_timeout": 80}


def options(**values):
    return {"mode": "auto", "container": "source", "folder": "", "quality": 720, "engine": "auto",
            "deep": False, "filename": "", "live_seconds": 15} | values


def test_progressive_static_and_persistent_worker(tmp_path, monkeypatch, media_files):
    root = disk(tmp_path, monkeypatch)
    monkeypatch.setattr(db, "DATA", tmp_path / "config")
    db.init()
    key, _ = db.submit(SOURCE + "/static", options(engine="static", filename="Known title"))
    assert db.claim(True)["id"] == key
    db.recover()
    assert db.get(key)["state"] == "queued"

    async def task(port):
        async with proxy_for(port, monkeypatch):
            await worker.Worker().process(db.claim(True), config())

    with listen(application(media_files)) as port:
        asyncio.run(task(port))
    result = db.get(key)
    assert result["state"] == "completed", result["error"]
    assert result["final_path"].startswith("Known title")
    async def check_cover():
        saved = root / result["final_path"]
        streams = (await probe(saved))["streams"]
        assert any(stream["disposition"]["attached_pic"] for stream in streams)
        args = ["-map", "0:V", "-map", "0:a?", "-c", "copy", "-f", "streamhash", "pipe:1"]
        original = await run(["ffmpeg", "-v", "error", "-i", media_files / "main.mp4", *args], 15)
        assert await run(["ffmpeg", "-v", "error", "-i", saved, *args], 15) == original

    asyncio.run(check_cover())
    assert not list(root.rglob("*.jpg"))
    engine_rows = json.loads(result["candidates"])
    assert any(row["status"] == "rejected" for row in engine_rows)
    assert len([row for row in engine_rows if row["status"] == "validated"]) == 2
    db.init()
    assert db.get(key)["fingerprint"]


@pytest.mark.skipif(not hasattr(os, "memfd_create"), reason="MKV attachment requires a Linux memory file")
def test_mkv_cover_is_embedded_without_an_image_file(tmp_path, media_files):
    async def check():
        source = media_files / "main.mp4"
        original = await probe(source)
        info = verify(original) | {"format": "mkv"}
        output = await embed_cover(source, tmp_path / "job", info, original, 30, pytest.fail)
        assert output.suffix == ".mkv"
        embedded = next(track for track in (await probe(output))["streams"] if track["index"] == info["cover_stream"])
        assert embedded["tags"]["filename"] == "cover.jpg"
        assert embedded["disposition"]["attached_pic"]
        assert not list(tmp_path.rglob("*.jpg"))

    asyncio.run(check())


def test_interrupted_direct_download_resumes_same_source(tmp_path, monkeypatch):
    root = disk(tmp_path, monkeypatch)
    content = b"video-fixture" * 1000
    cutoff = 1700
    ranges = []
    messages = []

    class Interrupted(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield content[:cutoff]
            raise httpx.RemoteProtocolError("The connection dropped")

    def origin(request):
        ranges.append((request.headers.get("range"), request.headers.get("if-range")))
        headers = {"etag": '"same-version"'}
        if len(ranges) == 1:
            return httpx.Response(200, headers=headers | {"content-length": str(len(content))}, stream=Interrupted())
        return httpx.Response(206, headers=headers | {
            "content-range": f"bytes {cutoff}-{len(content)-1}/{len(content)}"
        }, stream=httpx.ByteStream(content[cutoff:]))

    async def task():
        async with httpx.AsyncClient(transport=httpx.MockTransport(origin)) as http:
            await direct(http, SOURCE + "/main.mp4", {}, root / "partial",
                         config() | {"retries": 1}, lambda *args: None, lambda: None, messages.append)

    asyncio.run(task())
    assert ranges == [(None, None), (f"bytes={cutoff}-", '"same-version"')]
    assert (root / "partial").read_bytes() == content
    assert any("Retrying the same quality" in message for message in messages)
    assert any("Resuming the same source" in message for message in messages)


@pytest.mark.parametrize("quality,height", [(0, 360), (180, 180)])
def test_progressive_variants_rank_by_measured_height(tmp_path, monkeypatch, media_files, quality, height):
    disk(tmp_path, monkeypatch)
    monkeypatch.setattr(db, "DATA", tmp_path / "config")
    db.init()
    key, _ = db.submit(SOURCE + "/qualities", options(engine="static", quality=quality))

    async def task(port):
        async with proxy_for(port, monkeypatch):
            await worker.Worker().process(db.claim(True), config())

    with listen(application(media_files)) as port:
        asyncio.run(task(port))
    result = db.get(key)
    assert result["state"] == "completed", result["error"]
    assert json.loads(result["metadata"])["height"] == height
    choices = json.loads(result["candidates"])
    assert {row["height"] for row in choices if row["status"] == "validated"} == {180, 360}


def test_automatic_worker_does_not_save_ad_only_result(tmp_path, monkeypatch, media_files):
    root = disk(tmp_path, monkeypatch)
    monkeypatch.setattr(db, "DATA", tmp_path / "config")
    db.init()
    key, _ = db.submit(SOURCE + "/ads-only", options(engine="static"))

    async def task(port):
        async with proxy_for(port, monkeypatch):
            await worker.Worker().process(db.claim(True), config())

    with listen(application(media_files)) as port:
        asyncio.run(task(port))
    result = db.get(key)
    assert result["state"] == "failed"
    assert "Only likely advertisements" in result["error"]
    assert not list(root.glob("*.mp4"))


@pytest.mark.parametrize("name,kind", [
    ("playlist.m3u8", "hls"), ("fmp4.m3u8", "hls"), ("manifest.mpd", "dash"), ("master.m3u8", "hls"),
])
def test_adaptive_downloads(tmp_path, monkeypatch, media_files, name, kind):
    directory = disk(tmp_path, monkeypatch)

    async def task(port):
        async with proxy_for(port, monkeypatch), fetch.client() as http:
            item = await inspect(http, Candidate(SOURCE + "/" + name, SOURCE, "direct"))
            assert item.kind == kind and item.status == "validated"
            path = await download(http, item, directory / "video", config(), options(),
                                  lambda *x: None, lambda *x: None, lambda: None)
            meta = verify(await probe(path))
            assert meta["audio"] and meta["height"] == 180 and meta["duration"] >= 2.9

    with listen(application(media_files)) as port:
        asyncio.run(task(port))


def test_adaptive_downloader_fallback(tmp_path, monkeypatch, media_files):
    if not shutil.which("N_m3u8DL-RE"):
        pytest.skip("N_m3u8DL-RE is required for the fallback integration test")
    directory = disk(tmp_path, monkeypatch)

    async def fail(*args):
        raise ToolFailure("Primary route stopped")

    monkeypatch.setattr(downloader, "mux", fail)

    async def task(port):
        async with proxy_for(port, monkeypatch), fetch.client() as http:
            item = await inspect(http, Candidate(SOURCE + "/playlist.m3u8", SOURCE, "direct"))
            path = await download(http, item, directory / "fallback", config(), options(),
                                  lambda *args: None, lambda *args: None, lambda: None)
            assert verify(await probe(path))["audio"]

    with listen(application(media_files)) as port:
        asyncio.run(task(port))


def test_split_tracks_and_protection(tmp_path, monkeypatch, media_files):
    directory = disk(tmp_path, monkeypatch)

    async def task(port):
        async with proxy_for(port, monkeypatch), fetch.client() as http:
            for route in ("drm", "widevine"):
                candidate = await inspect(http, Candidate(SOURCE + "/" + route, SOURCE, "direct"))
                assert candidate.status == "protected" and candidate.drm
            item = Candidate(SOURCE + "/silent.mp4", SOURCE, "fixture", kind="mp4", audio_url=SOURCE + "/audio.m4a")
            path = await download(http, item, directory / "video", config(), options(),
                                  lambda *x: None, lambda *x: None, lambda: None)
            assert verify(await probe(path))["audio"]

    with listen(application(media_files)) as port:
        asyncio.run(task(port))


def test_resume_after_partial_file(tmp_path, monkeypatch, media_files):
    directory = disk(tmp_path, monkeypatch)
    source = SOURCE + "/main.mp4"
    partial = directory / "resume.part"
    content = (media_files / "main.mp4").read_bytes()
    partial.write_bytes(content[:23456])
    import hashlib
    partial.with_suffix(".part.json").write_text(json.dumps({
        "source": hashlib.sha256(source.encode()).hexdigest(), "validator": '"fixture-v1"'
    }))

    async def task(port):
        async with proxy_for(port, monkeypatch), fetch.client() as http:
            await direct(http, source, {}, partial, config(), lambda *args: None, lambda: None)

    with listen(application(media_files)) as port:
        asyncio.run(task(port))
    assert partial.read_bytes() == content


def test_chromium_nested_delayed_and_session_headers(tmp_path, monkeypatch, media_files):
    if not os.getenv("PLAYWRIGHT_BROWSERS_PATH") and os.name == "nt":
        pytest.skip("Set PLAYWRIGHT_BROWSERS_PATH for local Chromium integration")
    root = disk(tmp_path, monkeypatch)
    if os.name == "nt":
        monkeypatch.setenv("UDL_CHROMIUM_SANDBOX", "0")

    async def task(port):
        async with proxy_for(port, monkeypatch) as proxy, fetch.client() as http:
            rows, notes, protected = await scan(SOURCE + "/dynamic", 15, False, proxy=proxy)
            assert any("Chromium launched" in note for note in notes)
            assert SETTLED_NOTE in notes
            assert "Blocked 1 likely ad request" in notes
            assert not any(row.url.endswith("/ad.mp4") for row in rows)
            assert not protected
            found = next(row for row in rows if row.url.endswith("/protected-endpoint"))
            assert found.headers["x-media-fixture"] == "required"
            assert "fixture=granted" in found.headers["cookie"]
            item = await inspect(http, found)
            assert item.status == "validated"
            path = await download(http, item, root / "browser", config(), options(),
                                  lambda *x: None, lambda *x: None, lambda: None)
            assert verify(await probe(path))["height"] == 180

    with listen(application(media_files)) as port:
        asyncio.run(task(port))


def test_frontend_first_run_wizard(tmp_path, monkeypatch):
    if not os.getenv("PLAYWRIGHT_BROWSERS_PATH") and os.name == "nt":
        pytest.skip("Set PLAYWRIGHT_BROWSERS_PATH for local Chromium integration")
    disk(tmp_path, monkeypatch)
    monkeypatch.setattr(db, "DATA", tmp_path / "config")
    monkeypatch.delenv("UDL_ADMIN_PASSWORD", raising=False)
    monkeypatch.setenv("UDL_SESSION_SECRET", "x" * 40)
    with listen(api.app) as port, sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(f"http://127.0.0.1:{port}")
        page.get_by_text("Download storage is ready.").wait_for()
        page.get_by_label("Choose a password").fill("simple1")
        page.get_by_role("button", name="Finish setup").click()
        page.get_by_role("heading", name="New download").wait_for()
        page.reload()
        page.get_by_role("heading", name="New download").wait_for()
        assert not page.get_by_role("heading", name="Set up UniversalDL").is_visible()
        browser.close()


def test_frontend_login_submit_and_mobile(tmp_path, monkeypatch):
    if not os.getenv("PLAYWRIGHT_BROWSERS_PATH") and os.name == "nt":
        pytest.skip("Set PLAYWRIGHT_BROWSERS_PATH for local Chromium integration")
    monkeypatch.setattr(db, "DATA", tmp_path / "config")
    monkeypatch.setenv("UDL_ADMIN_PASSWORD", "fixture-password-12345")
    monkeypatch.setenv("UDL_SESSION_SECRET", "x" * 40)
    with listen(api.app) as port, sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(f"http://127.0.0.1:{port}/")
        page.get_by_label("Admin password").fill("fixture-password-12345")
        page.get_by_role("button", name="Sign in").click()
        page.get_by_role("heading", name="New download").wait_for()
        page.get_by_label("Video or webpage URLs").fill(SOURCE + "/static")
        page.get_by_role("button", name="Download", exact=True).click()
        page.get_by_text("1 job queued").wait_for()
        page.locator('nav a[data-page="queue"]').click()
        page.get_by_role("heading", name="Download queue").wait_for(timeout=5000)
        page.locator("#queue").get_by_role("button", name="fixture.example").click(timeout=5000)
        page.get_by_role("heading", name="Extraction log").wait_for()
        assert not errors
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        browser.close()
