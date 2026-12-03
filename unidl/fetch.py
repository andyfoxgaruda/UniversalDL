import re
from contextlib import asynccontextmanager
from urllib.parse import urljoin

import httpx

from .config import PROXY
from .net import origin, url

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/133.0.0.0 Safari/537.36"
MAX_BODY = 768 * 1024
CONTEXT_HEADERS = {"user-agent", "referer", "origin", "cookie", "authorization", "accept", "accept-language"}
EGRESS_REASONS = ("DNS Lookup Timed Out", "DNS Lookup Failed", "Upstream Connection Timed Out",
                  "Upstream Connection Failed", "Destination Blocked", "VPN Unavailable")


def fetch_failure(exc):
    response = getattr(exc, "response", None)
    if response is not None:
        if response.status_code in (403, 502, 503, 504) and response.reason_phrase in EGRESS_REASONS:
            return response.reason_phrase
        return f"HTTP {response.status_code}"
    if isinstance(exc, httpx.ProxyError):
        return next((reason for reason in EGRESS_REASONS if reason in str(exc)), "Outbound proxy connection failed")
    if isinstance(exc, httpx.ConnectError):
        message = str(exc).lower()
        if "certificate_verify_failed" in message:
            return "HTTPS certificate validation failed"
        return "Connection failed during HTTPS setup"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "Request timed out"
    return f"Probe failed ({type(exc).__name__})"


def context_headers(source):
    return {k.lower(): str(v) for k, v in (source or {}).items()
            if (k.lower() in CONTEXT_HEADERS or k.lower().startswith("x-"))
            and len(str(v)) <= 8192 and not re.search(r"[\r\n\x00]", str(v))
            and re.fullmatch(r"[a-zA-Z0-9-]{1,80}", k)}


def redirected_headers(headers):
    return {key: value for key, value in headers.items()
            if key.lower() in {"user-agent", "accept", "accept-language", "accept-encoding", "range", "if-range"}}


def client(timeout=15):
    return httpx.AsyncClient(proxy=PROXY, trust_env=False, timeout=timeout, headers={"User-Agent": UA})


@asynccontextmanager
async def stream(http, address, headers=None):
    current = url(address)
    headers = dict(headers or {})
    for _ in range(7):
        request = http.build_request("GET", current, headers=headers)
        if "cookie" not in {key.lower() for key in headers}:
            request.headers.pop("cookie", None)
        response = await http.send(request, stream=True)
        try:
            if response.status_code in (301, 302, 303, 307, 308) and "location" in response.headers:
                next_url = url(urljoin(current, response.headers["location"]))
                if origin(current) != origin(next_url):
                    headers = redirected_headers(headers)
                current = next_url
                continue
            yield current, response
            return
        finally:
            await response.aclose()
    raise ValueError("Redirect limit exceeded")


async def read_prefix(response, limit=MAX_BODY):
    data = bytearray()
    async for block in response.aiter_bytes(chunk_size=8192):
        data.extend(block[:limit - len(data)])
        if len(data) >= limit:
            break
    return bytes(data)
