"""SSRF-safe URL normalization, IP validation, and public-host enforcement.

Blocks loopback, private RFC1918, link-local/cloud metadata (169.254.169.254),
CGNAT/reserved/multicast IP ranges, IPv4-mapped IPv6 bypasses, and internal hostnames.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from urllib.parse import urlsplit, urlunsplit


class UnsafeUrlError(ValueError):
    """Raised when a URL is malformed or targets a non-public / disallowed host."""


_BLOCKED_EXACT_HOSTS = frozenset({"localhost", "localhost.localdomain", "broadcasthost"})
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain")
_SCHEME_PREFIX_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _is_host_port_without_scheme(value: str) -> bool:
    """Return True if value looks like 'host:port/...' or '[ipv6]:port/...' without a scheme."""
    if value.startswith("["):
        return True
    first_segment = re.split(r"[/?#]", value, maxsplit=1)[0]
    if ":" not in first_segment:
        return False
    host_part, port_part = first_segment.rsplit(":", 1)
    return bool(host_part) and port_part.isdigit()


def normalize_url(raw_url: str) -> str:
    """Normalize and validate an HTTP(S) URL string.

    - Rejects non-string, empty, control-character, or whitespace-containing inputs.
    - Prepends ``https://`` when no scheme is provided.
    - Enforces scheme is strictly ``http`` or ``https``.
    - Rejects embedded credentials (userinfo) and missing/invalid hostnames or ports.
    - Strips URL fragments.
    """
    if not isinstance(raw_url, str):
        raise UnsafeUrlError("URL must be a string.")

    cleaned = raw_url.strip()
    if not cleaned:
        raise UnsafeUrlError("URL must not be empty.")

    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise UnsafeUrlError("URL must not contain whitespace or control characters.")

    if "://" in cleaned:
        candidate = cleaned
    elif _is_host_port_without_scheme(cleaned):
        candidate = f"https://{cleaned}"
    elif _SCHEME_PREFIX_RE.match(cleaned):
        # Explicit non-http scheme like javascript:, file:, data:, mailto:
        candidate = cleaned
    else:
        candidate = f"https://{cleaned}"

    try:
        parsed = urlsplit(candidate)
    except ValueError as exc:
        raise UnsafeUrlError(f"Malformed URL: {exc}") from exc

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise UnsafeUrlError(f"Unsupported URL scheme '{parsed.scheme}'. Only http and https are allowed.")

    if parsed.username is not None or parsed.password is not None:
        raise UnsafeUrlError("URLs containing embedded credentials are not allowed.")

    hostname = parsed.hostname
    if not hostname:
        raise UnsafeUrlError("URL must include a non-empty hostname.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeUrlError(f"Invalid URL port: {exc}") from exc

    norm_host = hostname.lower()
    host_display = f"[{norm_host}]" if ":" in norm_host else norm_host
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{host_display}:{port}"
    else:
        netloc = host_display

    return urlunsplit((scheme, netloc, parsed.path, parsed.query, ""))


def extract_domain(url: str) -> str:
    """Return lowercase hostname from a URL with any leading 'www.' stripped."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def is_public_ip(ip_str: str) -> bool:
    """Return True strictly when ip_str is a globally routable public IP address."""
    if not isinstance(ip_str, str):
        return False

    cleaned = ip_str.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]

    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _try_parse_ip_literal(hostname: str) -> str | None:
    """Parse standard or alternative (decimal/hex/octal) IP literals into canonical IP strings."""
    try:
        ip = ipaddress.ip_address(hostname)
        return str(ip)
    except ValueError:
        pass

    # Detect non-standard IPv4 literals (e.g. 2130706433, 0x7f000001, 0177.0.0.1)
    # Only consider strings made purely of hex/digits/dots/x to avoid matching normal domains.
    if re.fullmatch(r"[0-9a-fA-FxX.]+", hostname):
        try:
            packed = socket.inet_aton(hostname)
            return socket.inet_ntoa(packed)
        except OSError:
            pass

    return None


def _validate_hostname_syntax(hostname: str) -> tuple[str, bool]:
    """Validate hostname against blocked suffixes and IP literals before any DNS lookup.

    Returns (clean_hostname, is_ip_literal).
    """
    clean_host = hostname.rstrip(".").lower()
    if not clean_host:
        raise UnsafeUrlError("URL hostname is empty.")

    if clean_host in _BLOCKED_EXACT_HOSTS or any(
        clean_host.endswith(suffix) for suffix in _BLOCKED_SUFFIXES
    ):
        raise UnsafeUrlError(f"Host '{clean_host}' is not a public host.")

    ip_literal = _try_parse_ip_literal(clean_host)
    if ip_literal is not None:
        if not is_public_ip(ip_literal):
            raise UnsafeUrlError(f"IP address '{ip_literal}' is not publicly routable.")
        return ip_literal, True

    return clean_host, False


async def validate_public_url(raw_url: str, *, resolve_dns: bool = True) -> str:
    """Normalize raw_url and verify it targets a publicly routable HTTP(S) host.

    Always rejects blocked local/internal hostnames and non-public IP literals
    before performing DNS resolution. When ``resolve_dns=True``, resolves the
    hostname via the event loop's ``getaddrinfo`` and rejects the URL if DNS
    fails or if ANY resolved address is non-public.
    """
    normalized = normalize_url(raw_url)
    parsed = urlsplit(normalized)
    hostname = parsed.hostname or ""

    clean_host, is_ip_literal = _validate_hostname_syntax(hostname)

    if resolve_dns and not is_ip_literal:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        loop = asyncio.get_running_loop()
        try:
            addr_infos = await loop.getaddrinfo(
                clean_host,
                port,
                type=socket.SOCK_STREAM,
            )
        except OSError as exc:
            raise UnsafeUrlError(
                f"DNS resolution failed for host '{clean_host}': {exc}"
            ) from exc

        if not addr_infos:
            raise UnsafeUrlError(f"DNS resolution returned no addresses for host '{clean_host}'.")

        for info in addr_infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            resolved_ip = sockaddr[0]
            if not is_public_ip(resolved_ip):
                raise UnsafeUrlError(
                    f"Host '{clean_host}' resolves to non-public IP '{resolved_ip}'."
                )

    return normalized
