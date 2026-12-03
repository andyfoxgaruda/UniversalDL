"""Test-only proxy mapping and fixture app for the Compose verification."""
import asyncio
import os
import subprocess
import sys
from pathlib import Path


def run_proxy():
    from unidl import egress
    real = egress.open_pinned

    async def mapping(host, port):
        if host == "fixture.example" and port == 80:
            return await asyncio.open_connection("fixture", 8090)
        return await real(host, port)

    egress.open_pinned = mapping
    asyncio.run(egress.main())


def run_origin():
    import uvicorn
    from tests.fixtures import application
    root = Path("/tmp/fixture-data")
    root.mkdir(exist_ok=True)
    if not (root / "main.mp4").exists():
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15",
                        "-f", "lavfi", "-i", "sine=frequency=400", "-t", "3", "-c:v", "libx264", "-preset", "ultrafast",
                        "-c:a", "aac", "-movflags", "+faststart", str(root / "main.mp4")], check=True)
    uvicorn.run(application(root), host="0.0.0.0", port=8090, access_log=False)


if __name__ == "__main__":
    (run_proxy if sys.argv[1] == "proxy" else run_origin)()
