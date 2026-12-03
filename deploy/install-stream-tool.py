"""Install the pinned upstream N_m3u8DL-RE executable for the target architecture."""
import hashlib
import io
import os
import pathlib
import shutil
import tarfile
import urllib.request

RELEASE = "v0.6.0-beta"
ASSETS = {
    "amd64": ("x64", "2ebcd450594a08c0de0bcd502a80c5d3f89a702a0fa6604199527bb8d6eee4db"),
    "arm64": ("arm64", "17f3c2c2372cbb859bf42e77bf59f7a049e5642fc4f6d234195e70bbea178299"),
}

arch, expected = ASSETS[os.environ["TARGETARCH"]]
asset = f"N_m3u8DL-RE_{RELEASE}_linux-{arch}_20260629.tar.gz"
address = f"https://github.com/nilaoda/N_m3u8DL-RE/releases/download/{RELEASE}/{asset}"
with urllib.request.urlopen(address, timeout=60) as response:
    payload = response.read(64 * 1024 * 1024 + 1)
if hashlib.sha256(payload).hexdigest() != expected:
    raise SystemExit("N_m3u8DL-RE archive checksum mismatch")
with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
    member = next(item for item in archive if item.isfile() and pathlib.PurePosixPath(item.name).name == "N_m3u8DL-RE")
    target = pathlib.Path("/usr/local/bin/N_m3u8DL-RE")
    with archive.extractfile(member) as source, target.open("wb") as destination:
        shutil.copyfileobj(source, destination)
    target.chmod(0o755)
