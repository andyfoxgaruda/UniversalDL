"""Small forward proxy. Only this service has an external network route."""
import asyncio
import contextlib
import ipaddress
import os
import re
import socket
import sys
from urllib.parse import urlsplit

from .net import resolve_public, url

HEADERS = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
HOP = {b"connection", b"proxy-connection", b"proxy-authorization", b"proxy-authenticate",
       b"keep-alive", b"te", b"trailer", b"transfer-encoding", b"upgrade", b"host", b"content-length"}
LIMIT = asyncio.Semaphore(96)


class UpstreamError(OSError):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def gluetun_lookup(host, port, *, type):
    import dns.exception
    import dns.resolver

    try:
        addresses = [str(ipaddress.ip_address(host))]
    except ValueError:
        resolver = dns.resolver.Resolver(configure=False)
        resolver.nameservers = ["127.0.0.1"]
        resolver.lifetime = 2
        addresses = []
        for family in ("A", "AAAA"):
            try:
                addresses.extend(str(answer) for answer in resolver.resolve(host, family, search=False))
            except dns.resolver.NoAnswer:
                continue
            except dns.resolver.NXDOMAIN:
                raise socket.gaierror("Gluetun DNS name lookup failed") from None
            except dns.exception.Timeout:
                raise TimeoutError("Gluetun DNS timed out") from None
            except dns.exception.DNSException:
                raise socket.gaierror("Gluetun DNS lookup failed") from None
        if not addresses:
            raise socket.gaierror("Gluetun DNS returned no addresses")
    return [record for address in addresses for record in
            socket.getaddrinfo(address, port, type=type, flags=socket.AI_NUMERICHOST)]


async def require_vpn():
    port = int(os.environ["UDL_GLUETUN_HEALTH_PORT"])
    try:
        async with asyncio.timeout(2):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                await writer.drain()
                status = (await reader.readline()).split()
                if len(status) < 2 or status[1] != b"200":
                    raise OSError("VPN health check is not ready")
            finally:
                writer.close()
    except (OSError, TimeoutError, ValueError):
        raise UpstreamError(503, "VPN Unavailable") from None


async def open_pinned(host, port):
    vpn = bool(os.getenv("UDL_GLUETUN_HEALTH_PORT"))
    if vpn:
        await require_vpn()
    try:
        records = await asyncio.wait_for(asyncio.to_thread(resolve_public, host, port,
                                                           gluetun_lookup if vpn else None), 6)
    except TimeoutError:
        raise UpstreamError(504, "DNS Lookup Timed Out") from None
    except socket.gaierror:
        raise UpstreamError(502, "DNS Lookup Failed") from None

    async def dial(record, delay):
        family, kind, protocol, _, address = record
        await asyncio.sleep(delay)
        sock = socket.socket(family, kind, protocol)
        sock.setblocking(False)
        try:
            await asyncio.wait_for(asyncio.get_running_loop().sock_connect(sock, address), 5)
            return await asyncio.open_connection(sock=sock)
        except BaseException:
            sock.close()
            raise

    # Give both address families a chance without waiting for an unreachable IPv6 route.
    first_family = records[0][0]
    groups = [[r for r in records if r[0] == family][:2] for family in
              (first_family, socket.AF_INET6 if first_family == socket.AF_INET else socket.AF_INET)]
    ordered = [group[i] for i in range(2) for group in groups if i < len(group)]
    tasks = [asyncio.create_task(dial(record, i * 0.25)) for i, record in enumerate(ordered)]
    winner = None
    timed_out = False
    try:
        for attempt in asyncio.as_completed(tasks):
            try:
                winner = await attempt
                return winner
            except TimeoutError:
                timed_out = True
            except OSError:
                continue
        if timed_out:
            raise UpstreamError(504, "Upstream Connection Timed Out")
        raise UpstreamError(502, "Upstream Connection Failed")
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(result, tuple) and result is not winner:
                result[1].close()


async def transfer(reader, writer):
    while data := await asyncio.wait_for(reader.read(65536), 120):
        writer.write(data)
        await writer.drain()


async def tunnel(reader, writer, remote, upstream, idle_timeout=120):
    clock = asyncio.get_running_loop().time
    last_activity = clock()

    async def pump(source, target):
        nonlocal last_activity
        while data := await source.read(65536):
            target.write(data)
            await target.drain()
            last_activity = clock()

    async def wait_for_idle():
        while (remaining := idle_timeout - (clock() - last_activity)) > 0:
            await asyncio.sleep(remaining)

    tasks = [asyncio.create_task(pump(reader, upstream)), asyncio.create_task(pump(remote, writer)),
             asyncio.create_task(wait_for_idle())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def handle(reader, writer):
    upstream = None
    forwarded = False
    if LIMIT.locked():
        writer.close()
        return
    async with LIMIT:
        try:
            block = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 8)
            lines = block[:-4].split(b"\r\n")
            method, target, version = lines[0].decode("ascii").split(" ")
            if method not in {"CONNECT", "GET", "HEAD", "POST", "OPTIONS"} or version not in ("HTTP/1.1", "HTTP/1.0"):
                raise ValueError("Unsupported proxy request")
            fields = {}
            for line in lines[1:]:
                name, sep, value = line.partition(b":")
                if not sep or not HEADERS.fullmatch(name) or any(c < 32 and c != 9 or c == 127 for c in value):
                    raise ValueError("Invalid proxy header")
                fields.setdefault(name.lower(), []).append(value.strip())
            if b"transfer-encoding" in fields or len(fields.get(b"content-length", [])) > 1:
                raise ValueError("Unsupported request framing")
            length = fields.get(b"content-length", [b"0"])[0]
            if not length.isdigit() or int(length) > 1024 * 1024:
                raise ValueError("Invalid request length")
            if method == "CONNECT":
                parsed = urlsplit(url("https://" + target))
                if parsed.path != "/" or parsed.query or any(c in target for c in "/?#") or int(length):
                    raise ValueError("Invalid tunnel request")
                remote, upstream = await open_pinned(parsed.hostname, parsed.port or 443)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                forwarded = True
                await writer.drain()
                await tunnel(reader, writer, remote, upstream)
            else:
                parsed = urlsplit(url(target))
                if parsed.scheme != "http":
                    raise ValueError("HTTPS requires CONNECT")
                body = await asyncio.wait_for(reader.readexactly(int(length)), 8)
                remote, upstream = await open_pinned(parsed.hostname, parsed.port or 80)
                path = parsed.path + ("?" + parsed.query if parsed.query else "")
                request = f"{method} {path} HTTP/1.1\r\nHost: {parsed.netloc}\r\nConnection: close\r\n".encode("ascii")
                declared_hop = {name.strip().lower() for val in fields.get(b"connection", []) for name in val.split(b",")}
                for name in fields.keys() - HOP - declared_hop:
                    for value in fields[name]:
                        request += name + b": " + value + b"\r\n"
                if body or method == "POST":
                    request += b"Content-Length: " + length + b"\r\n"
                upstream.write(request + b"\r\n" + body)
                await upstream.drain()
                forwarded = True
                await transfer(remote, writer)
        except (OSError, ValueError, UnicodeError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            if not forwarded:
                status, reason = (exc.status, exc.reason) if isinstance(exc, UpstreamError) else (403, "Destination Blocked")
                writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii"))
                with contextlib.suppress(OSError):
                    await writer.drain()
        finally:
            if upstream:
                upstream.close()
            writer.close()


async def bridge(reader, writer):
    if LIMIT.locked():
        writer.close()
        return
    async with LIMIT:
        try:
            remote, upstream = await asyncio.wait_for(asyncio.open_unix_connection(os.environ["UDL_PROXY_SOCKET"]), 2)
            try:
                await tunnel(reader, writer, remote, upstream)
            finally:
                upstream.close()
        except (OSError, TimeoutError):
            writer.write(b"HTTP/1.1 503 VPN Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            with contextlib.suppress(OSError):
                await writer.drain()
        finally:
            writer.close()


async def main():
    if sys.argv[1:] == ["bridge"]:
        server = await asyncio.start_server(bridge, "0.0.0.0", 3128, limit=32768)
    elif path := os.getenv("UDL_PROXY_SOCKET"):
        os.umask(0o077)
        server = await asyncio.start_unix_server(handle, path, limit=32768)
    else:
        server = await asyncio.start_server(handle, os.environ.get("UDL_PROXY_BIND", "0.0.0.0"), 3128, limit=32768)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    if sys.argv[1:] == ["check-vpn"]:
        try:
            asyncio.run(require_vpn())
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(2)
                client.connect(os.environ["UDL_PROXY_SOCKET"])
        except OSError as exc:
            sys.exit(str(exc))
    else:
        asyncio.run(main())
