import shutil
import subprocess

import pytest


@pytest.fixture
def media_files(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe are required")
    directory = tmp_path / "fixtures"
    directory.mkdir()

    def ffmpeg(*args):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)], check=True, timeout=45, cwd=directory)

    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15", "-f", "lavfi", "-i", "sine=frequency=400",
           "-t", 3, "-c:v", "libx264", "-preset", "ultrafast", "-g", 15, "-c:a", "aac", "-movflags", "+faststart", "main.mp4")
    ffmpeg("-i", "main.mp4", "-t", 1, "-c", "copy", "ad.mp4")
    ffmpeg("-i", "main.mp4", "-vf", "scale=640:360", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "copy", "high.mp4")
    ffmpeg("-i", "main.mp4", "-map", "0:v", "-c", "copy", "silent.mp4")
    ffmpeg("-i", "main.mp4", "-map", "0:a", "-c", "copy", "audio.m4a")
    ffmpeg("-i", "main.mp4", "-c", "copy", "-hls_time", 1, "-hls_segment_filename", "hls_%d.ts", "playlist.m3u8")
    ffmpeg("-i", "main.mp4", "-vn", "-c:a", "copy", "-hls_time", 1, "-hls_segment_filename", "audio_%d.ts", "audio.m3u8")
    ffmpeg("-i", "main.mp4", "-an", "-c:v", "copy", "-hls_time", 1, "-hls_segment_filename", "video_%d.ts", "video.m3u8")
    (directory / "master.m3u8").write_text(
        '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Main",DEFAULT=YES,URI="audio.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=300000,RESOLUTION=320x180,AUDIO="audio"\nvideo.m3u8\n',
        encoding="utf-8",
    )
    ffmpeg("-i", "main.mp4", "-c", "copy", "-hls_time", 1, "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
           "-hls_segment_filename", "fmp4_%d.m4s", "fmp4.m3u8")
    ffmpeg("-i", "main.mp4", "-map", "0:v", "-map", "0:a", "-c", "copy", "-seg_duration", 1,
           "-adaptation_sets", "id=0,streams=v id=1,streams=a", "-f", "dash", "manifest.mpd")
    return directory
