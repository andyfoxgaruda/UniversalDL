"""Run the standalone image's local services and persist generated credentials."""
import asyncio
import os
import secrets
import signal
import sys

from . import db
from .config import DATA


def web_environment(shared):
    env = shared.copy()
    legacy = DATA / "admin-password"
    if not (env.get("UDL_ADMIN_PASSWORD") or env.get("UDL_ADMIN_PASSWORD_FILE")) and legacy.is_file():
        env["UDL_ADMIN_PASSWORD_FILE"] = str(legacy)
    if not (env.get("UDL_SESSION_SECRET") or env.get("UDL_SESSION_SECRET_FILE")):
        path = DATA / "session-secret"
        try:
            with path.open("x") as file:
                file.write(secrets.token_urlsafe(32) + "\n")
        except FileExistsError:
            pass
        env["UDL_SESSION_SECRET_FILE"] = str(path)
    return env


async def main():
    os.umask(0o077)
    db.init()
    shared = os.environ.copy()
    web = web_environment(shared)
    for key in ("UDL_ADMIN_PASSWORD", "UDL_SESSION_SECRET", "UDL_API_TOKEN", "UDL_TELEGRAM_TOKEN"):
        shared.pop(key, None)
        shared.pop(key + "_FILE", None)
    shared.update(UDL_PROXY_BIND="127.0.0.1", UDL_EGRESS_PROXY="http://127.0.0.1:3128")
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    commands = [
        (shared, ["-m", "unidl.egress"]),
        (shared, ["-m", "unidl.worker"]),
        (web, ["-m", "uvicorn", "unidl.api:app", "--host", "0.0.0.0", "--port", "8787",
               "--no-access-log", "--proxy-headers", "--forwarded-allow-ips", web.get("UDL_TRUSTED_PROXIES", "")]),
    ]
    procs = []
    try:
        for env, args in commands:
            procs.append(await asyncio.create_subprocess_exec(sys.executable, *args, env=env))
        tasks = [asyncio.create_task(proc.wait()) for proc in procs]
        shutdown = asyncio.create_task(stop.wait())
        done, _ = await asyncio.wait([shutdown, *tasks], return_when=asyncio.FIRST_COMPLETED)
        return 0 if shutdown in done else 1
    finally:
        for proc in procs:
            if proc.returncode is None:
                proc.terminate()
        try:
            await asyncio.wait_for(asyncio.gather(*(proc.wait() for proc in procs)), 6)
        except TimeoutError:
            for proc in procs:
                if proc.returncode is None:
                    proc.kill()
            await asyncio.gather(*(proc.wait() for proc in procs))


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
