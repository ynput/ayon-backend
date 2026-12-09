import contextlib
import ipaddress
from urllib.parse import urlparse

from fastapi import Request

from ayon_server.config import ayonconfig

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def is_internal_ip(ip: str) -> bool:
    """Check if the given IP address is internal (private)"""
    with contextlib.suppress(ValueError):
        if ipaddress.IPv4Address(ip).is_private:
            return True

    with contextlib.suppress(ValueError):
        if ipaddress.IPv6Address(ip).is_private:
            return True
    return False


def parse_ip_ranges(value: str | None) -> list[IPNetwork]:
    """Parse a comma separated list of CIDR ranges

    Invalid entries are skipped. The server config rejects them at startup.
    """
    ranges: list[IPNetwork] = []
    for item in (value or "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            ranges.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return ranges


def is_same_ip_range(ip1: str, ip2: str, ranges: list[IPNetwork]) -> bool:
    """Check if both IP addresses are inside the same range"""
    try:
        addr1 = ipaddress.ip_address(ip1)
        addr2 = ipaddress.ip_address(ip2)
    except ValueError:
        return False
    return any(addr1 in r and addr2 in r for r in ranges)


def get_real_ip_from_request(request: Request) -> str:
    """Get the real client IP address from the request, considering possible proxies."""
    if request.client is None:
        return "0.0.0.0"
    hops = ayonconfig.trusted_proxy_hops
    xff = request.headers.get("x-forwarded-for")
    if not hops or not xff:
        return request.client.host
    # Each proxy appends the address it got the request from, so only the
    # last `hops` entries are trustworthy. Anything before is set by the client.
    entries = [ip.strip() for ip in xff.split(",")]
    return entries[-hops] if hops <= len(entries) else entries[0]


def server_url_from_request(request: Request) -> str:
    """Constructs the server URL from the request object."""
    if referer := request.headers.get("referer"):
        parsed_url = urlparse(referer)
        return f"{parsed_url.scheme}://{parsed_url.netloc}"

    elif request.client:
        scheme = request.headers.get("X-Forwarded-Proto", request.url.scheme)
        host = request.headers.get("X-Forwarded-Host", request.client.host)
        port = request.headers.get("X-Forwarded-Port", request.url.port)

        if port and port not in ("80", "443"):
            return f"{scheme}://{host}"

        return f"{scheme}://{host}"

    else:
        return "http://localhost:5000"
