"""Address rules for the quota aggregator and its push clients."""

import re
from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit

from corral.quota.schema import QuotaError

_TAILNET = ip_network("100.64.0.0/10")
_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_AUTHORITY = re.compile(r"(?:\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+)(?::[0-9]{1,5})?")


def bind_host(value: object) -> str:
    if isinstance(value, str) and 0 < len(value) <= 253 and "%" not in value:
        if value.lower() == "localhost":
            return "127.0.0.1"
        try:
            return str(ip_address(value))
        except ValueError:
            if all(_LABEL.fullmatch(label) for label in value.removesuffix(".").split(".")):
                return value
    raise QuotaError("invalid aggregator host")


def bind_port(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 65535:
        raise QuotaError("invalid aggregator port")
    return value


def loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def aggregator_url(value: object) -> str:
    """Validate an origin and pin plaintext destinations to an allowed literal IP."""
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,2048}", value):
        raise QuotaError("invalid aggregator URL")
    try:
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"} or not _AUTHORITY.fullmatch(url.netloc)
            or url.path not in {"", "/"} or "?" in value or "#" in value
            or url.port == 0
        ):
            raise ValueError
        host = bind_host(url.hostname) if url.hostname != "localhost" or url.scheme == "http" else "localhost"
        if url.scheme == "http" and not (loopback(host) or ip_address(host) in _TAILNET):
            raise ValueError
        authority = f"[{host}]" if ":" in host else host
        if url.port is not None:
            authority += f":{url.port}"
    except ValueError:
        raise QuotaError("expected an HTTPS or loopback/tailnet HTTP aggregator origin") from None
    return f"{url.scheme}://{authority}"
