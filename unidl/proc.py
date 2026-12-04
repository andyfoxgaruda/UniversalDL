import asyncio
import contextlib
import os
import signal


class ToolFailure(Exception):
    pass


def tool_env(proxy=None):
    clean = {name: value for name, value in os.environ.items()
             if name.upper() in {"PATH", "HOME", "TMP", "TEMP", "TMPDIR", "SYSTEMROOT", "WINDIR", "LANG", "SSL_CERT_FILE"}}
    if proxy:
        clean |= {"http_proxy": proxy, "https_proxy": proxy, "HTTP_PROXY": proxy, "HTTPS_PROXY": proxy}
    return clean


async def run(args, timeout, *, proxy=None, line=None, output_limit=8 * 1024 * 1024, input_data=None, pass_fds=()):
    inherited = {"pass_fds": pass_fds} if pass_fds else {}
    process = await asyncio.create_subprocess_exec(
        *map(str, args), env=tool_env(proxy),
        stdin=asyncio.subprocess.PIPE if input_data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=os.name != "nt",
        **inherited,
    )

    async def read_output():
        result = bytearray()
        while block := await process.stdout.read(16384):
            if line:
                line(block.decode(errors="replace"))
            else:
                result.extend(block)
                if len(result) > output_limit:
                    raise ToolFailure("Tool output exceeded its limit")
        return bytes(result)

    async def drain_errors():
        while await process.stderr.read(16384):
            pass

    async def write_input():
        try:
            process.stdin.write(input_data)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()

    tasks = [asyncio.create_task(read_output()), asyncio.create_task(drain_errors())]
    if input_data is not None:
        tasks.append(asyncio.create_task(write_input()))
    try:
        async with asyncio.timeout(timeout):
            result, *_ = await asyncio.gather(*tasks)
            status = await process.wait()
        if status:
            raise ToolFailure(f"{os.path.basename(str(args[0]))} exited with status {status}")
        return result
    finally:
        if process.returncode is None or any(not task.done() for task in tasks):
            with contextlib.suppress(ProcessLookupError):
                if os.name == "nt":
                    process.kill()
                else:
                    os.killpg(process.pid, signal.SIGKILL)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await process.wait()
