import asyncio
import socket

import pytest

from unidl import egress
from unidl.net import resolve_public


def test_vpn_unavailable_blocks_egress_before_dns(monkeypatch):
    monkeypatch.setattr(egress, "resolve_public", lambda *args: pytest.fail("VPN failure reached DNS"))

    async def unhealthy(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    async def check():
        async with await asyncio.start_server(unhealthy, "127.0.0.1", 0) as server:
            monkeypatch.setenv("UDL_GLUETUN_HEALTH_PORT", str(server.sockets[0].getsockname()[1]))
            with pytest.raises(egress.UpstreamError, match="VPN Unavailable") as error:
                await egress.open_pinned("example.com", 443)
            assert error.value.status == 503

    asyncio.run(check())


def test_gluetun_dns_has_no_system_resolver_fallback(monkeypatch):
    dns = pytest.importorskip("dns.resolver")
    numeric = []

    class Resolver:
        def __init__(self, *, configure):
            assert configure is False

        def resolve(self, host, family, *, search):
            assert self.nameservers == ["127.0.0.1"]
            assert host == "example.com" and search is False
            return ["1.1.1.1"] if family == "A" else ["::1"]

    def getaddrinfo(address, port, *, type, flags):
        assert flags == socket.AI_NUMERICHOST
        numeric.append(address)
        return [(socket.AF_INET, type, 6, "", (address, port))]

    monkeypatch.setattr(dns, "Resolver", Resolver)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    with pytest.raises(ValueError, match="blocked"):
        resolve_public("example.com", 443, egress.gluetun_lookup)
    assert numeric == ["1.1.1.1", "::1"]


def test_bridge_does_not_bypass_egress_policy(monkeypatch):
    socket_path = "/run/udl-egress/proxy.sock"
    monkeypatch.setenv("UDL_PROXY_SOCKET", socket_path)
    monkeypatch.setattr(egress, "open_pinned", lambda *args: pytest.fail("Private destination reached outbound network"))

    async def check():
        async with await asyncio.start_server(egress.handle, "127.0.0.1", 0) as proxy:
            async def socket_connection(path):
                assert path == socket_path
                return await asyncio.open_connection("127.0.0.1", proxy.sockets[0].getsockname()[1])

            monkeypatch.setattr(asyncio, "open_unix_connection", socket_connection, raising=False)
            async with await asyncio.start_server(egress.bridge, "127.0.0.1", 0) as bridge:
                reader, writer = await asyncio.open_connection("127.0.0.1", bridge.sockets[0].getsockname()[1])
                writer.write(b"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                await writer.drain()
                assert (await reader.read()).startswith(b"HTTP/1.1 403 Destination Blocked")
                writer.close()

    asyncio.run(check())
