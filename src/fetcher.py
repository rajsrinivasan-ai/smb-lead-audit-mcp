"""SSRF-safe, memory-bounded async HTTP fetcher for local SMB websites."""

from __future__ import annotations

import time
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel

from src.url_guard import UnsafeUrlError, extract_domain, validate_public_url


class WebsiteFetchError(Exception):
    """Raised when an SMB website cannot be fetched or returns an unusable response."""


class FetchedPage(BaseModel):
    """Captured HTTP response and timing metadata for a single inspected webpage."""

    url: str
    final_url: str
    status_code: int
    html: str
    load_time_ms: int
    content_type: str = ""


_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_BINARY_CONTENT_PREFIXES = (
    "image/",
    "video/",
    "audio/",
    "font/",
    "application/pdf",
    "application/zip",
    "application/gzip",
    "application/octet-stream",
)
_NON_PAGE_EXTENSIONS = (
    ".pdf",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".css",
    ".js",
    ".json",
    ".xml",
    ".zip",
    ".mp4",
    ".mp3",
    ".woff",
    ".woff2",
)


def _canonical_page_key(url: str) -> str:
    """Normalize a URL for deduplicating homepage vs discovered secondary pages."""
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/") or "/"
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), path, parsed.query, ""))


def discover_secondary_contact_url(homepage_url: str, html: str) -> str | None:
    """Find the single best internal /contact or /about URL on the same host."""
    base_domain = extract_domain(homepage_url)
    if not base_domain or not html:
        return None

    home_key = _canonical_page_key(homepage_url)
    soup = BeautifulSoup(html, "lxml")

    best_score = -1
    best_url: str | None = None

    for anchor in soup.find_all("a", href=True):
        raw_href = str(anchor.get("href", "")).strip()
        if not raw_href or raw_href.startswith(("#", "mailto:", "tel:", "sms:", "javascript:")):
            continue

        resolved = urljoin(homepage_url, raw_href)
        parsed = urlsplit(resolved)
        if parsed.scheme.lower() not in {"http", "https"}:
            continue

        # Strip fragment
        clean_url = urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, parsed.query, ""))
        if _canonical_page_key(clean_url) == home_key:
            continue

        if extract_domain(clean_url) != base_domain:
            continue

        path_lower = parsed.path.lower()
        if any(path_lower.endswith(ext) for ext in _NON_PAGE_EXTENSIONS):
            continue

        text_lower = " ".join(anchor.get_text(" ", strip=True).lower().split())
        segments = [seg for seg in path_lower.split("/") if seg]
        depth = len(segments)

        score = -1
        if any(seg in {"contact", "contact-us", "contactus"} for seg in segments):
            score = 100
        elif "contact" in path_lower:
            score = 85
        elif any(phrase in text_lower for phrase in ("contact us", "contact")):
            score = 80
        elif any(token in path_lower for token in ("get-in-touch", "reach-us", "locations", "location")):
            score = 65
        elif any(seg in {"about", "about-us", "aboutus"} for seg in segments):
            score = 55
        elif "about" in path_lower or "about us" in text_lower:
            score = 45

        if score < 0:
            continue

        # Prefer cleaner, shallower paths without query strings
        score -= depth * 5
        if parsed.query:
            score -= 10

        if score > best_score:
            best_score = score
            best_url = clean_url

    return best_url


class WebsiteFetcher:
    """Async website fetcher with per-hop SSRF validation and streaming byte cap."""

    def __init__(
        self,
        timeout: float = 10.0,
        max_bytes: int = 2_000_000,
        max_redirects: int = 5,
        resolve_dns: bool = True,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.resolve_dns = resolve_dns
        self._headers = {
            "User-Agent": _DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        self._owns_client = client is None
        self._client = (
            client
            if client is not None
            else httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                headers=self._headers,
            )
        )

    async def aclose(self) -> None:
        """Close the underlying AsyncClient if created by this fetcher."""
        if self._owns_client:
            await self._client.aclose()

    async def fetch_page(self, url: str) -> FetchedPage:
        """Fetch a single URL with SSRF validation on the initial URL and every redirect hop."""
        initial_url = await validate_public_url(url, resolve_dns=self.resolve_dns)
        current_url = initial_url
        started = time.perf_counter()

        for hop in range(self.max_redirects + 1):
            try:
                async with self._client.stream(
                    "GET",
                    current_url,
                    follow_redirects=False,
                    headers=self._headers,
                    timeout=self.timeout,
                ) as response:
                    if response.status_code in _REDIRECT_STATUS_CODES:
                        location = response.headers.get("location", "").strip()
                        if not location:
                            raise WebsiteFetchError(
                                f"Redirect response ({response.status_code}) missing Location header at {current_url}"
                            )
                        if hop >= self.max_redirects:
                            raise WebsiteFetchError(
                                f"Exceeded maximum redirects ({self.max_redirects}) for {initial_url}"
                            )
                        next_candidate = urljoin(current_url, location)
                        current_url = await validate_public_url(
                            next_candidate, resolve_dns=self.resolve_dns
                        )
                        continue

                    content_type = response.headers.get("content-type", "")
                    content_type_lower = content_type.split(";", 1)[0].strip().lower()
                    if response.status_code >= 400:
                        raise WebsiteFetchError(
                            f"HTTP {response.status_code} fetching {current_url}"
                        )
                    if content_type_lower and any(
                        content_type_lower.startswith(prefix)
                        for prefix in _BINARY_CONTENT_PREFIXES
                    ):
                        raise WebsiteFetchError(
                            f"Non-HTML content type '{content_type_lower}' at {current_url}"
                        )

                    chunks: list[bytes] = []
                    total_bytes = 0
                    async for chunk in response.aiter_bytes():
                        if not chunk:
                            continue
                        remaining = self.max_bytes - total_bytes
                        if remaining <= 0:
                            break
                        if len(chunk) > remaining:
                            chunks.append(chunk[:remaining])
                            total_bytes += remaining
                            break
                        chunks.append(chunk)
                        total_bytes += len(chunk)

                    raw_body = b"".join(chunks)
                    encoding = response.encoding or "utf-8"
                    try:
                        html_text = raw_body.decode(encoding, errors="replace")
                    except LookupError:
                        html_text = raw_body.decode("utf-8", errors="replace")

                    load_time_ms = max(0, int((time.perf_counter() - started) * 1000))
                    return FetchedPage(
                        url=initial_url,
                        final_url=current_url,
                        status_code=response.status_code,
                        html=html_text,
                        load_time_ms=load_time_ms,
                        content_type=content_type,
                    )
            except UnsafeUrlError:
                raise
            except WebsiteFetchError:
                raise
            except httpx.HTTPError as exc:
                raise WebsiteFetchError(f"Network error fetching {current_url}: {exc}") from exc

        raise WebsiteFetchError(f"Exceeded maximum redirects ({self.max_redirects}) for {initial_url}")

    async def fetch_site_pages(
        self, url: str, inspect_contact_page: bool = True
    ) -> list[FetchedPage]:
        """Fetch homepage and optionally 1 best internal /contact or /about page."""
        homepage = await self.fetch_page(url)
        pages = [homepage]

        if inspect_contact_page:
            secondary_url = discover_secondary_contact_url(homepage.final_url, homepage.html)
            if secondary_url:
                try:
                    secondary_page = await self.fetch_page(secondary_url)
                    if _canonical_page_key(secondary_page.final_url) != _canonical_page_key(
                        homepage.final_url
                    ):
                        pages.append(secondary_page)
                except (UnsafeUrlError, WebsiteFetchError):
                    pass

        return pages
