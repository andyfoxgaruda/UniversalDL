"""Build reproducible unpacked and ZIP extension packages using Python."""
import json
import shutil
import struct
import zlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

SOURCE = Path(__file__).resolve().parent
FILES = ("background.js", "client.js", "options.html", "options.js", "popup.html", "popup.js", "style.css")


def icon():
    def chunk(name, value):
        return struct.pack(">I", len(value)) + name + value + struct.pack(">I", zlib.crc32(name + value))

    def pixel(x, y):
        arrow = (22 <= x <= 25 and 9 <= y <= 27) or (21 <= y <= 30 and abs(abs(x - 24) - (30 - y)) <= 2)
        tray = (11 <= x <= 36 and 34 <= y <= 37) or (31 <= y <= 37 and (11 <= x <= 14 or 33 <= x <= 36))
        return bytes((24, 39, 12) if arrow or tray else (201, 241, 117))

    image = b"".join(b"\x00" + b"".join(pixel(x, y) for x in range(48)) for y in range(48))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 48, 48, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(image)) + chunk(b"IEND", b"")


def build(output):
    for browser in ("chromium", "firefox"):
        manifest = json.loads((SOURCE / f"manifest.{browser}.json").read_text())
        unpacked = output / f"universaldl-{browser}"
        unpacked.mkdir(parents=True, exist_ok=True)
        files = FILES + (("chromium-worker.js",) if browser == "chromium" else ())
        for name in files:
            shutil.copyfile(SOURCE / name, unpacked / name)
        (unpacked / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        (unpacked / "icon.png").write_bytes(icon())
        with ZipFile(unpacked.with_suffix(".zip"), "w", ZIP_DEFLATED) as archive:
            for name in sorted((*files, "manifest.json", "icon.png")):
                archive.writestr(ZipInfo(name), (unpacked / name).read_bytes(), ZIP_DEFLATED)


if __name__ == "__main__":
    build(SOURCE.parent / "dist")
