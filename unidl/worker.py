import asyncio
import contextlib
import hashlib
import json
import logging
import os
import time
from pathlib import Path

from . import db
from .config import DATA, MEDIA
from .download import download, probe, source_format, verify
from .engines import Context, discover
from .fetch import client
from .media import SEGMENT, Candidate, is_ad_media
from .proc import ToolFailure, run
from .storage import StorageUnavailable, confined, filename, folder_path, require_storage, working_directory

logger = logging.getLogger("universaldl.worker")


class Stopped(Exception):
    def __init__(self, action):
        self.action = action


@contextlib.contextmanager
def singleton():
    DATA.mkdir(parents=True, exist_ok=True)
    with (DATA / "worker.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            if not lock.read(1):
                lock.seek(0)
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


async def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while data := await asyncio.to_thread(handle.read, 1024 * 1024):
            digest.update(data)
    return digest.hexdigest()


def cleanup(stem):
    for item in stem.parent.glob(stem.name + ".*"):
        if item.is_file():
            item.unlink(missing_ok=True)


def finish(job, path, staged, sha, info):
    with db.connect(True) as conn:
        current = conn.execute("SELECT command FROM jobs WHERE id=?", (job,)).fetchone()
        if current["command"]:
            raise Stopped(current["command"])
        existing = conn.execute("SELECT final_path FROM jobs WHERE fingerprint=? AND state='completed' AND id<>?", (sha, job)).fetchall()
        for row in existing:
            if row["final_path"] and confined(MEDIA, row["final_path"]).is_file():
                raise ToolFailure("Identical media was previously saved")
        if staged is not None:
            # Record the target before making the atomic filesystem change.
            conn.execute("UPDATE jobs SET planned_path=? WHERE id=?", (path.relative_to(MEDIA.resolve()).as_posix(), job))
    if staged is not None:
        if path.exists():
            raise ToolFailure("Output already exists")
        # Same filesystem and an atomic, non-overwriting publication.
        os.link(staged, path)
        if os.name != "nt":
            fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    db.update(job, state="completed", final_path=path.relative_to(MEDIA.resolve()).as_posix(),
              fingerprint=sha, metadata=json.dumps(info), progress=1, speed=None, eta=0, size=path.stat().st_size,
              planned_path=None, command=None, error=None)


async def versions():
    specs = {"FFmpeg": ["ffmpeg", "-version"], "FFprobe": ["ffprobe", "-version"],
             "yt-dlp": ["yt-dlp", "--version"], "Streamlink": ["streamlink", "--version"],
             "N_m3u8DL-RE": ["N_m3u8DL-RE", "--version"]}
    values = {}
    for key, args in specs.items():
        try:
            values[key] = (await run(args, 5)).decode(errors="replace").splitlines()[0][:120]
        except (IndexError, OSError, ToolFailure, TimeoutError):
            values[key] = "Unavailable"
    db.runtime("versions", values)


class Worker:
    def __init__(self):
        self.active = set()
        self.scanning = 0
        self.finalize_lock = asyncio.Lock()

    @contextlib.asynccontextmanager
    async def browser_slots(self):
        while self.scanning >= db.settings()["browser_sessions"]:
            await asyncio.sleep(0.25)
        self.scanning += 1
        try:
            yield
        finally:
            self.scanning -= 1

    async def process(self, job, settings):
        key = job["id"]
        options = json.loads(job["options"])
        writes_media = options["mode"] == "auto"
        threshold = settings["min_free_mib"] * 1024 * 1024
        working = None
        page_failures = []

        def note(stage, message):
            if stage == "static" and message.startswith("Page fetch failed: "):
                page_failures.append((0, message))
            elif stage == "browser" and message.startswith("Page navigation failed: "):
                priority = -1 if "outbound proxy" in message else 1
                page_failures.append((priority, message))
            db.event(key, stage, message)
            if settings["log_level"] == "debug":
                logger.info("job=%s stage=%s %s", key, stage, message)

        def stage(state, engine=None):
            db.update(key, state=state, engine=engine)

        def guard():
            command = db.get(key)["command"]
            if command:
                raise Stopped(command)
            if writes_media:
                require_storage(threshold)

        last_update = 0.0

        def progress(value, speed, eta, total):
            nonlocal last_update
            now = time.monotonic()
            if now - last_update > 0.5 or value == 1:
                db.update(key, progress=value, speed=speed, eta=eta, size=total)
                last_update = now

        async def body():
            nonlocal working
            guard()
            if writes_media:
                working = working_directory()
            if job["planned_path"] and working is not None:
                path = confined(MEDIA, job["planned_path"])
                if path.is_file():
                    info = verify(await probe(path))
                    sha = await file_digest(path)
                    async with self.finalize_lock:
                        finish(key, path, None, sha, info)
                    with contextlib.suppress(OSError):
                        cleanup(working / key)
                    note("completed", "Recovered a verified file after restart")
                    return
                db.update(key, planned_path=None)
            async with client() as http:
                ctx = Context(job["url"], http, options, settings, note)
                rows = [Candidate.load(row) for row in json.loads(job["candidates"])] if job["selected"] else await discover(ctx, stage, self.browser_slots)
                if not job["selected"]:
                    db.update(key, candidates=json.dumps([item.serialize() for item in rows]))
                if not writes_media:
                    guard()
                    issue = max(page_failures)[1] if page_failures and not any(item.status == "validated" for item in rows) else None
                    db.update(key, state="analyzed", error=issue, command=None)
                    return
                attempted = set()
                skipped_ads = set()
                failure = None

                async def try_candidates(pool):
                    nonlocal failure
                    validated = [item for item in pool if item.status == "validated" and item.id not in attempted
                                 and (not job["selected"] or job["selected"] == item.id)]
                    for item in validated[:8]:
                        if not job["selected"] and is_ad_media(item.url):
                            if item.id not in skipped_ads:
                                skipped_ads.add(item.id)
                                note("downloading", "Skipped a likely advertisement")
                            continue
                        if SEGMENT.search(item.url) and not job["selected"] and item.kind in {"ts", "mp4", "m4v"}:
                            continue
                        attempted.add(item.id)
                        guard()
                        stage("downloading", item.engine)
                        db.update(key, title=item.title or None, error=None, progress=None, speed=None, eta=None, size=item.size)
                        quality = f" {item.height}p" if item.height else ""
                        note("downloading", f"Trying validated {item.kind.upper()}{quality} from {item.engine}")
                        try:
                            async with asyncio.timeout(settings["download_timeout"]):
                                staged = await download(http, item, working / key, settings, options, stage, progress, guard,
                                                        lambda message: note("downloading", message))
                            stage("verifying", item.engine)
                            info = verify(await probe(staged))
                            if (item.audio_url or item.audio is True) and not info["audio"]:
                                raise ToolFailure("Completed file is missing the expected audio track")
                            info["format"] = source_format(item, options["container"])
                            info["width"] = info.get("width") or item.width
                            title = item.title or Path(item.url.split("?", 1)[0]).stem or "video"
                            target = folder_path(options["folder"])
                            target.mkdir(mode=0o750, parents=True, exist_ok=True)
                            label = filename(options["filename"] or settings["template"].format(
                                title=title, host=job["url"].split("/")[2], quality=info["height"] or "source", id=key[:10]))
                            path = target / f"{label} [{key[:10]}].{info['format']}"
                            sha = await file_digest(staged)
                            guard()
                            async with self.finalize_lock:
                                finish(key, path, staged, sha, info)
                            if settings["thumbnails"]:
                                await self.thumbnail(path, key)
                            with contextlib.suppress(OSError):
                                cleanup(working / key)
                            note("completed", "Verified and published the video")
                            return True
                        except (StorageUnavailable, Stopped):
                            raise
                        except Exception as exc:
                            failure = str(exc) if isinstance(exc, ToolFailure) else f"Candidate failed ({type(exc).__name__})"
                            note("downloading", failure)
                    return False

                if await try_candidates(rows):
                    return
                deferred = options["engine"] == "auto" and "browser" in settings["engines"] and not any(
                    item.engine == "browser" for item in rows
                )
                if (attempted or skipped_ads) and not job["selected"] and (deferred or ctx.browser_settled):
                    extended = options["deep"] or ctx.browser_settled
                    if ctx.browser_settled:
                        note("browser", "Retrying with the full scan window after the initial sources failed")
                    followup = Context(job["url"], http, options | {"engine": "browser", "deep": extended}, settings, note)
                    fallback = await discover(followup, stage, self.browser_slots)
                    unique = {item.id: item for item in rows}
                    unique.update({item.id: item for item in fallback})
                    db.update(key, candidates=json.dumps([item.serialize() for item in unique.values()]))
                    if await try_candidates(fallback):
                        return
                if failure:
                    raise ToolFailure(failure)
                if skipped_ads:
                    raise ToolFailure("Only likely advertisements were found. Automatic download skipped.")
                if any(item.drm for item in rows):
                    raise ToolFailure("Encrypted or DRM-protected media is unsupported")
                if page_failures and not any(item.status == "validated" for item in rows):
                    raise ToolFailure(max(page_failures)[1])
                raise ToolFailure("No complete, validated video source was found. See extraction details.")

        async def monitor():
            while True:
                await asyncio.sleep(0.45)
                if db.get(key)["state"] == "completed":
                    return
                guard()

        task = asyncio.create_task(body())
        watchdog = asyncio.create_task(monitor())
        try:
            async with asyncio.timeout(settings["job_timeout"]):
                done, _ = await asyncio.wait({task, watchdog}, return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    await task
                else:
                    await watchdog
                    await task
        except Stopped as exc:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            db.update(key, state={"pause": "paused", "cancel": "cancelled"}[exc.action], command=None, speed=None, eta=None)
            note("queue", "Paused by user" if exc.action == "pause" else "Cancelled by user")
        except StorageUnavailable as exc:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            db.update(key, state="waiting_storage", error=str(exc), speed=None, eta=None, next_run=time.time() + 5)
            note("storage", str(exc))
        except Exception as exc:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            message = str(exc) if isinstance(exc, ToolFailure) else f"Job stopped ({type(exc).__name__})"
            waiting = job["attempt"] <= settings["retries"] and not any(term in message for term in ("unsupported", "No complete", "Identical"))
            db.update(key, state="queued" if waiting else "failed", error=message, speed=None, eta=None,
                      next_run=time.time() + 5 * job["attempt"] if waiting else 0)
            note("retry" if waiting else "failed", message)
        finally:
            task.cancel()
            watchdog.cancel()
            await asyncio.gather(task, watchdog, return_exceptions=True)
            state = db.get(key)
            if working and state and state["state"] == "cancelled":
                with contextlib.suppress(OSError, StorageUnavailable):
                    require_storage()
                    cleanup(working / key)

    async def thumbnail(self, path, job):
        with contextlib.suppress(OSError, TimeoutError, ToolFailure, StorageUnavailable):
            require_storage()
            previews = confined(MEDIA, ".previews")
            previews.mkdir(mode=0o750, exist_ok=True)
            target = confined(previews, job + ".jpg")
            await run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-protocol_whitelist", "file", "-ss", "1", "-i", path,
                       "-frames:v", "1", "-vf", "scale=320:-2", target], 15)

    async def serve(self):
        db.init()
        db.recover()
        await versions()
        heartbeat = 0.0
        cleanup_at = 0.0
        while True:
            settings = db.settings()
            now = time.time()
            for task in tuple(self.active):
                if task.done():
                    self.active.remove(task)
                    if not task.cancelled() and task.exception():
                        logger.error("Worker task terminated unexpectedly (%s)", type(task.exception()).__name__)
            if now - heartbeat >= 2:
                db.runtime("worker", {"time": now, "active": len(self.active), "browser": self.scanning})
                heartbeat = now
            available = True
            try:
                require_storage(settings["min_free_mib"] * 1024 * 1024)
            except StorageUnavailable as exc:
                available = False
                db.defer_storage(str(exc))
            if available and now >= cleanup_at:
                partials = confined(MEDIA, ".partials")
                if partials.is_dir():
                    for partial in partials.iterdir():
                        try:
                            if partial.is_file() and time.time() - partial.stat().st_mtime > 86400 and not db.get(partial.name.split(".", 1)[0]):
                                partial.unlink()
                        except OSError:
                            continue
                cleanup_at = now + 3600
            if len(self.active) < settings["workers"]:
                row = db.claim(available)
                if row:
                    self.active.add(asyncio.create_task(self.process(row, settings)))
                    continue
            await asyncio.sleep(0.45)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    with singleton():
        asyncio.run(Worker().serve())


if __name__ == "__main__":
    main()
