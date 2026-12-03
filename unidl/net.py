import ipaddress
import re
import socket
from urllib.parse import urlsplit, urlunsplit

DNS_NAME = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def public_ip(value):
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            return public_ip(str(address.ipv4_mapped))
        if (address.sixtofour or address.teredo or address in ipaddress.ip_network("64:ff9b::/96")
                or address in ipaddress.ip_network("64:ff9b:1::/48")):
            return False
    return address.is_global and not address.is_multicast and not address.is_reserved


def url(value):
    if len(value) > 8192 or any(ord(c) <= 32 or ord(c) == 127 for c in value) or "\\" in value:
        raise ValueError("Invalid URL characters or length")
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
        raise ValueError("Use a public HTTP or HTTPS URL without embedded credentials")
    host = parsed.hostname.rstrip(".").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if port not in (80, 443) or parsed.port == 0 or "%" in host:
        raise ValueError("Only HTTP and HTTPS destination ports are supported")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        host = host.encode("idna").decode()
        if not DNS_NAME.fullmatch(host) or host.endswith((".localhost", ".local", ".internal", ".home.arpa")):
            raise ValueError("Public DNS hostname required")
        # Reject abbreviated, decimal and hexadecimal IPv4 spellings.
        if all(re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", piece) for piece in host.split(".")):
            raise ValueError("Ambiguous IP address")
    else:
        if not public_ip(host):
            raise ValueError("Private and special-use addresses are blocked")
    authority = f"[{host}]" if ":" in host else host
    if port != (443 if parsed.scheme == "https" else 80):
        authority += f":{port}"
    return urlunsplit((parsed.scheme, authority, parsed.path or "/", parsed.query, ""))


def origin(value):
    parsed = urlsplit(value)
    return parsed.scheme, parsed.netloc


def safe_url(value):
    try:
        parsed = urlsplit(value)
        return f"{parsed.scheme}://{parsed.hostname}" if parsed.hostname else "local media"
    except ValueError:
        return "invalid URL"


def resolve_public(host, port, lookup=None):
    records = (lookup or socket.getaddrinfo)(host, port, type=socket.SOCK_STREAM)
    if not records or any(not public_ip(record[4][0]) for record in records):
        raise ValueError("DNS resolved to a blocked address")
    return records
