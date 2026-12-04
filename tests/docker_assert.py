"""Exercise the running stack through its published API using only the Python standard library."""
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

base = f"http://127.0.0.1:{os.environ['UDL_PORT']}"
disk = Path(os.environ["UDL_DOWNLOAD_PATH"])


def api(path, data=None, method=None):
    request = urllib.request.Request(base + path, method=method,
                                     data=json.dumps(data).encode() if data is not None else None,
                                     headers={"Authorization": "Bearer " + os.environ["UDL_API_TOKEN"],
                                              "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=15) as response:
        content = response.read()
        return json.loads(content) if response.headers.get_content_type() == "application/json" else content


def wait_for(job, expected, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        record = api(f"/api/jobs/{job}")
        if record["state"] == expected:
            return record
        if record["state"] in {"failed", "cancelled"}:
            raise AssertionError(api(f"/api/jobs/{job}/events"))
        time.sleep(1)
    raise AssertionError(api(f"/api/jobs/{job}/events"))


if sys.argv[1] == "extract":
    assert api("/health")["ok"]
    assert b"New download" in api("/")
    settings = api("/api/settings")
    api("/api/settings", settings | {"min_free_mib": 0, "browser_timeout": 10, "retries": 0, "thumbnails": True}, "PUT")
    key = api("/api/jobs", {"urls": ["http://fixture.example/dynamic"], "engine": "browser", "container": "mkv"})["jobs"][0]["id"]
    job = wait_for(key, "completed", 120)
    assert job["metadata"]["height"] == 180
    assert (disk / job["final_path"]).stat().st_size > 1000
    assert job["final_path"].endswith(".mkv")
    assert isinstance(job["metadata"].get("cover_stream"), int), api(f"/api/jobs/{key}/events")
    assert api(f"/api/jobs/{key}/thumbnail").startswith(b"\xff\xd8")
    assert not list(disk.rglob("*.jpg"))
    assert any(event["message"].startswith("Chromium launched") for event in api(f"/api/jobs/{key}/events")["events"])
elif sys.argv[1] == "verify":
    records = api("/api/history")["jobs"]
    assert any(row["state"] == "completed" and (disk / row["final_path"]).is_file() for row in records)
    assert api("/api/diagnostics")["database"] == "ok"
elif sys.argv[1] == "storage":
    assert not api("/api/storage")["available"]
    key = api("/api/jobs", {"urls": ["http://fixture.example/main.mp4"]})["jobs"][0]["id"]
    wait_for(key, "waiting_storage", 20)
print("Docker phase passed:", sys.argv[1])
