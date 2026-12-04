import asyncio
import json
import os
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from extension.package import build
from tests.fixtures import listen
from unidl import api, db


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA", tmp_path / "data")
    monkeypatch.setenv("UDL_ADMIN_PASSWORD", "test-password-for-extension")
    monkeypatch.setenv("UDL_SESSION_SECRET", "test-session-secret-for-extension-000")
    monkeypatch.setenv("UDL_SECURE_COOKIE", "0")


def test_extension_token_lifecycle(configured, monkeypatch):
    with TestClient(api.app) as client:
        csrf = client.post("/api/login", json={"password": "test-password-for-extension"},
                           headers={"X-UDL-Client": "web"}).json()["csrf"]
        assert client.post("/api/extension/tokens", json={"name": "Browser"}).status_code == 403
        session = {"X-CSRF-Token": csrf}
        token = client.post("/api/extension/tokens", json={"name": "Browser"}, headers=session).json()["token"]
        access = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/extension/status", headers=access).json() == {"ok": True, "jobs": []}
        monkeypatch.setenv("UDL_PUBLIC_URL", "https://downloads.example.com")
        assert client.get("/api/extension/status", headers=access).json()["dashboard_url"] == "https://downloads.example.com"
        assert client.get("/api/history", headers=access).status_code == 403
        data = {"urls": ["https://example.com/a", "https://example.com/b"], "quality": 720}
        jobs = client.post("/api/jobs", json=data, headers=access).json()["jobs"]
        assert len(jobs) == 2 and not any(job["duplicate"] for job in jobs)
        assert all(job["duplicate"] for job in client.post("/api/jobs", json=data, headers=access).json()["jobs"])
        db.update(jobs[0]["id"], state="downloading", progress=0.5)
        rows = client.get("/api/extension/status", headers=access).json()["jobs"]
        assert rows[0]["progress"] == 0.5 and "url" not in rows[0]
        record = client.get("/api/extension/tokens").json()["tokens"][0]
        assert "digest" not in record and "token" not in record
        assert client.delete("/api/extension/tokens/" + record["id"], headers=session).status_code == 204
        assert client.get("/api/extension/status", headers=access).status_code == 401


def test_reverse_proxy_trust_and_secure_cookie(configured):
    async def run():
        db.init()
        proxy = ProxyHeadersMiddleware(api.app, trusted_hosts="192.0.2.10")
        for peer, secure in (("192.0.2.10", True), ("192.0.2.11", False)):
            transport = httpx.ASGITransport(app=proxy, client=(peer, 2345))
            async with httpx.AsyncClient(transport=transport, base_url="http://downloads.example.com") as client:
                result = await client.post("/api/login", json={"password": "test-password-for-extension"},
                                           headers={"X-UDL-Client": "web", "X-Forwarded-Proto": "https",
                                                    "X-Forwarded-For": "203.0.113.1"})
                assert result.status_code == 200
                assert ("; Secure" in result.headers["set-cookie"]) is secure
    asyncio.run(run())


@pytest.mark.integration
def test_forwarded_https_sse_headers(configured, monkeypatch):
    monkeypatch.setenv("UDL_API_TOKEN", "fixture-sse-token")
    upstream = ProxyHeadersMiddleware(api.app, trusted_hosts="127.0.0.1")
    with listen(upstream) as port, httpx.Client(trust_env=False) as client:
        headers = {"Host": "downloads.example.com", "X-Forwarded-Proto": "https",
                   "Authorization": "Bearer fixture-sse-token"}
        with client.stream("GET", f"http://127.0.0.1:{port}/api/stream", headers=headers) as response:
            response.raise_for_status()
            assert response.headers["x-accel-buffering"] == "no"
            assert response.headers["cache-control"] == "no-store"
            assert next(response.iter_lines()) == "event: change"


def test_package_content(tmp_path):
    build(tmp_path)
    for browser in ("chromium", "firefox"):
        with ZipFile(tmp_path / f"universaldl-{browser}.zip") as archive:
            manifest = json.loads(archive.read("manifest.json"))
            assert manifest["manifest_version"] == 3
            assert not {"cookies", "history", "tabs"} & set(manifest["permissions"])
            assert "tabs" in manifest["optional_permissions"]
            assert archive.read("icon.png").startswith(b"\x89PNG")
            scripts = manifest["background"].get("scripts", [manifest["background"].get("service_worker")])
            assert all(script in archive.namelist() for script in scripts)


def test_extension_package_download_requires_sign_in(configured, monkeypatch, tmp_path):
    build(tmp_path)
    monkeypatch.setattr(api, "EXTENSION_PACKAGES", tmp_path)
    with TestClient(api.app) as client:
        path = "/api/extension/package/chromium"
        assert client.get(path).status_code == 401
        client.post("/api/login", json={"password": "test-password-for-extension"},
                    headers={"X-UDL-Client": "web"}).raise_for_status()
        response = client.get(path)
        assert response.status_code == 200 and response.content.startswith(b"PK")
        assert "universaldl-chromium.zip" in response.headers["content-disposition"]


@pytest.mark.integration
def test_chromium_extension_submits_to_real_api(configured, tmp_path):
    if not os.getenv("PLAYWRIGHT_BROWSERS_PATH") and os.name == "nt":
        pytest.skip("Set PLAYWRIGHT_BROWSERS_PATH to test a real Chromium extension")
    build(tmp_path)
    source = tmp_path / "universaldl-chromium"
    manifest_file = source / "manifest.json"
    manifest = json.loads(manifest_file.read_text())
    manifest["host_permissions"] = ["http://127.0.0.1/*"]
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
    with listen(api.app) as port, sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Install full Chromium with playwright install chromium")
        server = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=server, trust_env=False) as client:
            signed = client.post("/api/login", json={"password": "test-password-for-extension"},
                                 headers={"X-UDL-Client": "web"}).json()["csrf"]
            token = client.post("/api/extension/tokens", json={"name": "Browser"},
                                headers={"X-CSRF-Token": signed}).json()["token"]
        context = pw.chromium.launch_persistent_context(str(tmp_path / "profile"), channel="chromium", headless=True,
                args=[f"--disable-extensions-except={source}", f"--load-extension={source}"])
        try:
            worker = context.service_workers[0] if context.service_workers else context.wait_for_event("serviceworker")
            origin = worker.url.split("/chromium-worker.js")[0]
            options = context.new_page()
            options.goto(origin + "/options.html")
            options.get_by_label("Server URL").fill(server)
            options.get_by_label("API token").fill(token)
            options.get_by_role("button", name="Test connection").click()
            options.get_by_text("Connection successful").wait_for(timeout=10000)
            options.get_by_role("button", name="Save settings").click()
            options.get_by_text("Settings saved").wait_for(timeout=10000)
            popup = context.new_page()
            popup.goto(origin + "/popup.html")
            result = popup.evaluate("chrome.runtime.sendMessage({type:'submit',urls:['https://example.com/video']})")
            assert result["ok"] and "1 download queued" in result["message"]
            duplicate = popup.evaluate("chrome.runtime.sendMessage({type:'submit',urls:['https://example.com/video']})")
            assert duplicate["ok"] and "already in the queue" in duplicate["message"]
            popup.get_by_text("queued", exact=True).wait_for(timeout=10000)
            with db.connect() as conn:
                job = conn.execute("SELECT id FROM jobs").fetchone()[0]
            db.update(job, state="downloading", progress=0.5)
            popup.get_by_text("50%", exact=True).wait_for(timeout=10000)
        finally:
            context.close()
