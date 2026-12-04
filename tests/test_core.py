import asyncio
import socket
import time

import pytest
import httpx

from unidl import db, egress, storage
from unidl.browser import navigation_failure
from unidl.fetch import fetch_failure
from unidl.media import Candidate, detect, parse_dash, parse_hls, rank, selection_key
from unidl.net import resolve_public, url
from unidl.suggest import address, extract_refs


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    root = tmp_path / "nas"
    root.mkdir()
    (root / ".marker").write_text("disk-id")
    monkeypatch.setattr(db, "DATA", tmp_path / "data")
    monkeypatch.setattr(storage, "MEDIA", root)
    monkeypatch.setattr(storage, "MARKER", ".marker")
    monkeypatch.setattr(storage, "STORAGE_ID", "disk-id")
    db.init()
    return root


@pytest.mark.parametrize("source", [
    "http://localhost/", "https://127.0.0.1/", "https://10.0.0.2/", "http://169.254.169.254/",
    "http://[::ffff:127.0.0.1]/", "http://[64:ff9b::a00:1]/", "http://0x7f.0.0.1/", "http://127.1",
    "file:///etc/passwd", "http://example.org:1337/", "https://example.org@127.0.0.1",
    "http://service.internal", "http://example.org\\@localhost", "http://example.org:0/",
])
def test_blocked_address(source):
    with pytest.raises(ValueError):
        url(source)


def test_dns_fails_closed_on_mixed_answers(monkeypatch):
    answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 80)),
               (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.1", 80))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: answers)
    with pytest.raises(ValueError, match="blocked"):
        resolve_public("example.com", 80)


def test_transport_errors_are_specific_without_leaking_urls():
    assert fetch_failure(httpx.ProxyError("504 Upstream Connection Timed Out")) == "Upstream Connection Timed Out"
    error = RuntimeError("Page.goto: net::ERR_CONNECTION_RESET at https://example.com/?token=private")
    assert navigation_failure(error) == "the HTTPS connection was reset"


def test_proxy_rejects_private_destination_before_resolution(monkeypatch):
    async def fail(*_):
        pytest.fail("Blocked destination reached outbound connection")
    monkeypatch.setattr(egress, "open_pinned", fail)

    async def try_request():
        async with await asyncio.start_server(egress.handle, "127.0.0.1", 0) as server:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
            writer.write(b"CONNECT 169.254.169.254:443 HTTP/1.1\r\nHost: 169.254.169.254\r\n\r\n")
            assert (await reader.read()).startswith(b"HTTP/1.1 403")
            writer.close()
            await writer.wait_closed()
    asyncio.run(try_request())


def test_proxy_keeps_one_way_download_alive_past_its_idle_timeout():
    class Writer:
        def __init__(self):
            self.received = bytearray()

        def write(self, data):
            self.received.extend(data)

        async def drain(self):
            pass

    async def check():
        client, server = asyncio.StreamReader(), asyncio.StreamReader()
        output, upstream = Writer(), Writer()
        task = asyncio.create_task(egress.tunnel(client, output, server, upstream, idle_timeout=0.15))
        for _ in range(8):
            server.feed_data(b"media")
            await asyncio.sleep(0.035)
        assert not task.done()
        server.feed_eof()
        await asyncio.wait_for(task, 1)
        assert output.received == b"media" * 8
        assert not upstream.received

    asyncio.run(check())


def test_proxy_closes_a_fully_idle_tunnel():
    async def check():
        # A fully idle tunnel never writes in either direction.
        await asyncio.wait_for(egress.tunnel(asyncio.StreamReader(), None, asyncio.StreamReader(), None,
                                           idle_timeout=0.02), 1)

    asyncio.run(check())


def test_signatures_encryption_and_ranking():
    assert detect(b"\x00\x00\x00\x18ftypisom") == "mp4"
    assert detect(b"<html>invalid</html>", "video/mp4", "https://example.com/fake.mp4") == ""
    protected, live, variants, duration = parse_hls('#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key"\n#EXTINF:5.5,\ns.ts\n', "https://example.com/p")
    assert protected and live and variants == [] and duration == 5.5
    assert parse_dash(b'<MPD type="dynamic"><ContentProtection/><Representation height="720"/></MPD>') == (True, True, [720], False)
    page = "https://example.com/"
    main = Candidate(page + "main.mp4", page, "direct", height=720, audio=True, duration=90)
    ad = Candidate(page + "ad.mp4", page, "browser", height=1080, audio=True, duration=8, confidence=0.99)
    assert rank(main, 1080) > rank(ad, 1080)


def test_embedded_refs():
    assert "/cdn/v" in extract_refs('{"nested":{"contentUrl":"/cdn/v"}}')
    assert address("https://example.com/embed/frame", r"..\/asset.mp4?token=1\u0026x=2") == "https://example.com/asset.mp4?token=1&x=2"


def test_best_quality_prefers_full_video_and_honors_cap():
    page = "https://example.com/"
    low = Candidate(page + "low.mp4", page, "browser", height=360, duration=100, audio=True, status="validated", confidence=0.97)
    high = Candidate(page + "high.mp4", page, "browser", height=1080, duration=100, audio=True, status="validated")
    ad = Candidate(page + "preroll.mp4", page, "browser", height=2160, duration=8, audio=True, status="validated")
    assert max([low, ad, high], key=lambda item: selection_key(item, 0)) == high
    assert max([low, ad, high], key=lambda item: selection_key(item, 720)) == low


def test_storage_and_traversal(isolated):
    assert storage.storage_status()["available"]
    for path in ["../escaped", "C:/elsewhere", "a/../../escaped", "a\\elsewhere", ".partials", "a//b"]:
        with pytest.raises(ValueError):
            storage.folder_path(path)
    (isolated / ".marker").write_text("wrong-value")
    with pytest.raises(storage.StorageUnavailable, match="does not match"):
        storage.require_storage()
    (isolated / ".marker").unlink()
    with pytest.raises(storage.StorageUnavailable, match="missing"):
        storage.require_storage()


def test_queue_dedup_order_and_restart(isolated):
    a, duplicate = db.submit("https://example.com/foo", {"mode": "auto"})
    assert not duplicate
    assert db.submit("https://example.com/foo", {"mode": "auto"}) == (a, True)
    b, _ = db.submit("https://example.com/bar", {"mode": "auto"})
    c, _ = db.submit("https://example.com/manual", {"mode": "analyze"})
    db.defer_storage("HDD missing")
    assert db.get(a)["state"] == "waiting_storage"
    assert db.claim(False)["id"] == c
    with db.connect(True) as conn:
        conn.execute("UPDATE jobs SET priority=10 WHERE id=?", (b,))
    assert db.claim(True)["id"] == b
    db.update(b, command="pause")
    db.recover()
    assert db.get(b)["state"] == "paused"
    assert db.get(c)["state"] == "queued"
    assert db.get(a)["state"] == "waiting_storage"
