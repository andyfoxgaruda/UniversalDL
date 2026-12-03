import pytest
from fastapi.testclient import TestClient

from unidl import api, db, storage

TOKEN = "fixture-api-token-123456"
PASSWORD = "fixture-password-12345"


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA", tmp_path / "state")
    monkeypatch.setattr(storage, "MEDIA", tmp_path)
    monkeypatch.setenv("UDL_ADMIN_PASSWORD", PASSWORD)
    monkeypatch.setenv("UDL_SESSION_SECRET", "a" * 40)
    monkeypatch.setenv("UDL_API_TOKEN", TOKEN)
    with TestClient(api.app) as client:
        yield client


def test_auth_csrf_and_api_contract(server):
    assert server.get("/health").json() == {"ok": True}
    assert server.get("/api/jobs").status_code == 401
    assert server.post("/api/login", json={"password": PASSWORD}).status_code == 403
    response = server.post("/api/login", json={"password": PASSWORD}, headers={"X-UDL-Client": "web"})
    assert response.status_code == 200 and "HttpOnly" in response.headers["set-cookie"]
    token = response.json()["csrf"]
    assert server.get("/api/session").json()["csrf"] == token
    assert server.post("/api/jobs", json={"urls": ["https://example.com"]}).status_code == 403
    headers = {"X-CSRF-Token": token}
    assert server.post("/api/jobs", json={"urls": ["https://example.com"], "folder": "../above"}, headers=headers).status_code == 422
    assert server.post("/api/jobs", json={"urls": ["http://127.0.0.1/"]}, headers=headers).status_code == 422
    received = server.post("/api/jobs", json={"urls": ["https://example.com/v#timestamp", "https://example.com/v"]}, headers=headers)
    assert received.status_code == 202 and len(received.json()["jobs"]) == 1
    job = received.json()["jobs"][0]["id"]
    action = f"/api/jobs/{job}/action"
    assert server.post(action, json={"action": "pause"}, headers=headers).status_code == 200
    assert server.get(f"/api/jobs/{job}").json()["state"] == "paused"
    assert server.post(action, json={"action": "resume"}, headers=headers).status_code == 200
    assert "paths" in server.get("/api/openapi.json").json()


def test_webhook_and_frontend_shell(server):
    assert server.post("/api/webhook", json={"url": "https://example.org/video"}).status_code == 401
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert server.post("/api/webhook", json={"url": "https://example.org/video"}, headers=headers).status_code == 202
    assert server.get("/api/jobs", headers=headers).json()["jobs"][0]["source"] == "example.org"
    assert server.get("/").status_code == 200
    assert "default-src 'self'" in server.get("/").headers["Content-Security-Policy"]
    assert server.get("/assets/app.js").status_code == 200
    assert server.get("/assets/app.webmanifest").json()["share_target"]["action"] == "/share"
    assert server.get("/sw.js").status_code == 200
