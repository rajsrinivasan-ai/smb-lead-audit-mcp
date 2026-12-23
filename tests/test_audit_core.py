"""Comprehensive offline tests for SSRF URL guard, fetcher, analyzer, and SMB audit service."""

from __future__ import annotations

import socket
from unittest.mock import AsyncMock

import httpx
import pytest

from src.analyzer import analyze_smb_pages, build_pitch_brief, extract_contacts_from_pages
from src.fetcher import FetchedPage, WebsiteFetcher, WebsiteFetchError
from src.service import SmbAuditService
from src.url_guard import UnsafeUrlError, is_public_ip, normalize_url, validate_public_url


# ---------------------------------------------------------------------------
# Rich offline HTML fixtures
# ---------------------------------------------------------------------------

HVAC_HOME_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Lone Star HVAC &amp; Cooling | 24/7 Emergency AC Repair</title>
  <meta name="description" content="Trusted 24/7 emergency HVAC repair and installation in Austin.">
  <meta name="generator" content="WordPress 6.7">
  <link rel="stylesheet" href="/wp-content/themes/lonestar/style.css">
</head>
<body>
  <header>
    <h1>Lone Star HVAC &amp; Cooling</h1>
    <p>24/7 Emergency AC &amp; Heating Service — Call (512) 555-0199 today!</p>
    <a href="/contact-us">Contact Us</a>
    <a href="/services">Services</a>
  </header>
  <main>
    <p>Need fast repair? Request a Free Estimate for residential or commercial HVAC.</p>
    <p>Share this page:
      <a href="https://www.facebook.com/sharer/sharer.php?u=https://lonestarhvac.biz">Share FB</a>
      <a href="https://www.facebook.com/lonestarhvac">Facebook</a>
      <a href="https://www.instagram.com/lonestarhvac_tx/">Instagram</a>
      <a href="https://www.yelp.com/biz/lone-star-hvac-austin">Yelp</a>
    </p>
    <form role="search" action="/search">
      <input type="search" name="q" placeholder="Search site">
    </form>
  </main>
</body>
</html>
"""

HVAC_CONTACT_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Contact Us | Lone Star HVAC &amp; Cooling</title>
</head>
<body>
  <h1>Contact Our Dispatch Team</h1>
  <p>Email our office at <a href="mailto:Dispatch@LoneStarHVAC.biz?subject=AC">Dispatch@LoneStarHVAC.biz</a></p>
  <p>After-hours dispatch line: 512-555-0199</p>
  <p>Ignore noise: logo@2x.png, tracking@o99.ingest.sentry.io, demo@example.com</p>
</body>
</html>
"""

MEDSPA_HOME_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Radiance Aesthetics MedSpa | Austin Skin Clinic</title>
  <meta name="description" content="Premier medical spa offering laser, facials, and injectables.">
  <script async src="https://www.googletagmanager.com/gtag/js?id=G-ABC123456"></script>
  <script>
    window.dataLayer = window.dataLayer || [];
    function gtag(){dataLayer.push(arguments);}
    gtag('config', 'G-ABC123456');
  </script>
  <script src="https://connect.facebook.net/en_US/fbevents.js"></script>
  <script>fbq('init', '9876543210');</script>
  <script defer src="https://connect.podium.com/widget.js#API_TOKEN=test-token"></script>
  <script src="https://static1.squarespace.com/static/site.js"></script>
  <script type="application/ld+json">
  {
    "@context": "https://schema.org",
    "@type": "MedicalBusiness",
    "name": "Radiance Aesthetics MedSpa",
    "telephone": "+1-512-555-0144"
  }
  </script>
</head>
<body>
  <header>
    <a href="tel:+15125550144">Call (512) 555-0144</a>
    <a href="https://radiancemedspa.janeapp.com/" class="btn">Book Online Now</a>
    <a href="mailto:care@radiancemedspa.biz">care@radiancemedspa.biz</a>
  </header>
  <main>
    <form id="contact-form" action="/submit-inquiry" method="post">
      <input type="text" name="name" required>
      <input type="email" name="email" required>
      <textarea name="message"></textarea>
      <button type="submit">Send Inquiry</button>
    </form>
  </main>
</body>
</html>
"""

WARM_PLUMBER_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Apex Plumbing Co</title>
  <script async src="https://www.googletagmanager.com/gtag/js?id=G-99999"></script>
  <script src="https://embed.tawk.to/12345/default"></script>
</head>
<body>
  <a href="tel:3125550188">(312) 555-0188</a>
  <p>Text us for quick quotes! Free quote available.</p>
  <form id="quote-form" method="post">
    <input type="text" name="name">
    <input type="tel" name="phone">
    <textarea name="details"></textarea>
  </form>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 1. URL Guard & SSRF Tests
# ---------------------------------------------------------------------------


def test_normalize_url_valid_and_invalid() -> None:
    assert normalize_url("  acmehvac.com  ") == "https://acmehvac.com"
    assert normalize_url("https://AcmeHVAC.com:443/contact#form") == "https://acmehvac.com/contact"
    assert normalize_url("http://acmehvac.com:80/about?ref=1#top") == "http://acmehvac.com/about?ref=1"
    assert normalize_url("acmehvac.com:8443/book") == "https://acmehvac.com:8443/book"

    for bad in (
        "",
        "   ",
        "https://acme hvac.com",
        "ftp://acmehvac.com",
        "javascript:alert(1)",
        "file:///etc/passwd",
        "https://user:pass@acmehvac.com",
        "https://",
    ):
        with pytest.raises(UnsafeUrlError):
            normalize_url(bad)

    with pytest.raises(UnsafeUrlError):
        normalize_url(12345)  # type: ignore[arg-type]


def test_is_public_ip_classification() -> None:
    assert is_public_ip("8.8.8.8") is True
    assert is_public_ip("93.184.216.34") is True
    assert is_public_ip("2606:2800:220:1:248:1893:25c8:1946") is True

    for non_public in (
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fc00::1",
        "fe80::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "not-an-ip",
    ):
        assert is_public_ip(non_public) is False, f"Expected non-public for {non_public}"


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://localhost",
        "http://localhost:8000/secret",
        "https://api.localhost/v1",
        "http://printer.local",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://server.localdomain",
        "http://127.0.0.1",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/admin",
        "http://192.168.1.1",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://2130706433/",
    ],
)
async def test_validate_public_url_blocks_internal_hosts_before_dns(
    blocked_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ensure getaddrinfo is NEVER called for blocked literals/suffixes
    loop = pytest.importorskip("asyncio").get_running_loop()
    dns_spy = AsyncMock(side_effect=AssertionError("DNS should not be called for blocked host"))
    monkeypatch.setattr(loop, "getaddrinfo", dns_spy)

    with pytest.raises(UnsafeUrlError):
        await validate_public_url(blocked_url, resolve_dns=True)

    assert dns_spy.await_count == 0


async def test_validate_public_url_dns_resolution_enforcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = pytest.importorskip("asyncio").get_running_loop()

    # Case 1: resolves to private IP -> rejected
    monkeypatch.setattr(
        loop,
        "getaddrinfo",
        AsyncMock(
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.42", 443)),
            ]
        ),
    )
    with pytest.raises(UnsafeUrlError, match="non-public IP"):
        await validate_public_url("https://rebind.example.org", resolve_dns=True)

    # Case 2: DNS error -> rejected cleanly
    monkeypatch.setattr(
        loop, "getaddrinfo", AsyncMock(side_effect=socket.gaierror("NXDOMAIN"))
    )
    with pytest.raises(UnsafeUrlError, match="DNS resolution failed"):
        await validate_public_url("https://nonexistent.invalid", resolve_dns=True)

    # Case 3: resolves purely to public IP -> passes
    monkeypatch.setattr(
        loop,
        "getaddrinfo",
        AsyncMock(
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            ]
        ),
    )
    assert await validate_public_url("example.org", resolve_dns=True) == "https://example.org"


# ---------------------------------------------------------------------------
# 2. Fetcher SSRF Redirect Guard, Byte Cap & Secondary Page Discovery
# ---------------------------------------------------------------------------


async def test_fetcher_blocks_redirect_to_private_ip() -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.url.host == "redirect-trap.biz":
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )
        raise AssertionError(f"Should never request private target: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = WebsiteFetcher(resolve_dns=False, client=client)
        with pytest.raises(UnsafeUrlError):
            await fetcher.fetch_page("https://redirect-trap.biz")

    assert seen_urls == ["https://redirect-trap.biz"]


async def test_fetcher_respects_max_bytes_and_redirect_limit() -> None:
    big_html = "<html><body>" + ("A" * 50_000) + "</body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/loop":
            return httpx.Response(302, headers={"Location": "/loop"})
        return httpx.Response(200, text=big_html, headers={"content-type": "text/html"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = WebsiteFetcher(max_bytes=1024, max_redirects=2, resolve_dns=False, client=client)
        page = await fetcher.fetch_page("https://huge-smb.biz")
        assert len(page.html.encode("utf-8")) <= 1024

        with pytest.raises(WebsiteFetchError, match="maximum redirects"):
            await fetcher.fetch_page("https://huge-smb.biz/loop")


async def test_fetcher_discovers_contact_page_and_ignores_secondary_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "lonestarhvac.biz" and request.url.path in ("", "/"):
            return httpx.Response(200, text=HVAC_HOME_HTML, headers={"content-type": "text/html"})
        if request.url.host == "lonestarhvac.biz" and request.url.path == "/contact-us":
            return httpx.Response(200, text=HVAC_CONTACT_HTML, headers={"content-type": "text/html"})
        if request.url.host == "broken-contact.biz" and request.url.path in ("", "/"):
            return httpx.Response(200, text=HVAC_HOME_HTML, headers={"content-type": "text/html"})
        if request.url.host == "broken-contact.biz" and request.url.path == "/contact-us":
            return httpx.Response(500, text="Server Error")
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = WebsiteFetcher(resolve_dns=False, client=client)

        pages = await fetcher.fetch_site_pages("https://lonestarhvac.biz", inspect_contact_page=True)
        assert len(pages) == 2
        assert pages[1].final_url == "https://lonestarhvac.biz/contact-us"

        # Secondary page failure must not fail the whole site fetch
        fallback_pages = await fetcher.fetch_site_pages(
            "https://broken-contact.biz", inspect_contact_page=True
        )
        assert len(fallback_pages) == 1
        assert fallback_pages[0].final_url == "https://broken-contact.biz"


# ---------------------------------------------------------------------------
# 3. Analyzer Tests (HVAC Hot Lead, Automated MedSpa Low Lead, Email Noise)
# ---------------------------------------------------------------------------


def test_analyze_unautomated_hvac_shop_scores_hot() -> None:
    pages = [
        FetchedPage(
            url="https://lonestarhvac.biz",
            final_url="https://lonestarhvac.biz",
            status_code=200,
            html=HVAC_HOME_HTML,
            load_time_ms=420,
            content_type="text/html",
        ),
        FetchedPage(
            url="https://lonestarhvac.biz/contact-us",
            final_url="https://lonestarhvac.biz/contact-us",
            status_code=200,
            html=HVAC_CONTACT_HTML,
            load_time_ms=310,
            content_type="text/html",
        ),
    ]

    audit = analyze_smb_pages(
        input_url="lonestarhvac.biz",
        normalized_url="https://lonestarhvac.biz",
        pages=pages,
        industry="HVAC",
    )

    assert audit.domain == "lonestarhvac.biz"
    assert audit.business_name_guess == "Lone Star HVAC & Cooling"
    assert len(audit.pages_inspected) == 2
    assert audit.contacts.phones == ["(512) 555-0199"]
    assert audit.contacts.has_clickable_tel_link is False
    assert audit.contacts.emails == ["dispatch@lonestarhvac.biz"]
    assert audit.contacts.contact_form_detected is False
    assert audit.contacts.contact_page_url == "https://lonestarhvac.biz/contact-us"
    assert audit.contacts.social_links["facebook"] == "https://www.facebook.com/lonestarhvac"
    assert audit.contacts.social_links["instagram"] == "https://www.instagram.com/lonestarhvac_tx"
    assert audit.contacts.social_links["yelp"] == "https://www.yelp.com/biz/lone-star-hvac-austin"

    assert audit.conversion.has_online_booking is False
    assert audit.conversion.has_chat_widget is False
    assert audit.conversion.has_sms_or_text_cta is False
    assert audit.conversion.has_quote_or_estimate_cta is True
    assert audit.conversion.has_after_hours_or_24_7_mention is True

    assert "WordPress" in audit.tech_seo.cms_or_platform
    assert audit.tech_seo.analytics_and_pixels == []
    assert audit.tech_seo.has_mobile_viewport is False

    assert audit.scores.overall_priority_tier == "hot"
    assert audit.scores.ai_voice_fit_score >= 85
    assert audit.scores.automation_gap_score >= 80

    gap_codes = {gap.code for gap in audit.detected_gaps}
    assert {
        "AFTER_HOURS_CALL_LEAKAGE",
        "PHONE_FIRST_NO_AUTOMATION",
        "NO_ONLINE_BOOKING",
        "NO_CHAT_WIDGET",
        "NO_CONTACT_FORM",
        "NON_CLICKABLE_PHONE",
        "NO_ANALYTICS_OR_PIXELS",
    }.issubset(gap_codes)
    assert len(audit.factual_outreach_hooks) >= 3
    assert any("512" in hook or "24/7" in hook for hook in audit.factual_outreach_hooks)


def test_analyze_automated_medspa_scores_low() -> None:
    pages = [
        FetchedPage(
            url="https://radiancemedspa.biz",
            final_url="https://radiancemedspa.biz",
            status_code=200,
            html=MEDSPA_HOME_HTML,
            load_time_ms=250,
            content_type="text/html",
        )
    ]

    audit = analyze_smb_pages(
        input_url="https://radiancemedspa.biz",
        normalized_url="https://radiancemedspa.biz",
        pages=pages,
        industry="MedSpa",
    )

    assert audit.business_name_guess == "Radiance Aesthetics MedSpa"
    assert audit.contacts.phones == ["(512) 555-0144"]
    assert audit.contacts.has_clickable_tel_link is True
    assert audit.contacts.contact_form_detected is True
    assert audit.contacts.emails == ["care@radiancemedspa.biz"]

    assert audit.conversion.has_online_booking is True
    assert "JaneApp" in audit.conversion.booking_providers
    assert audit.conversion.has_chat_widget is True
    assert "Podium" in audit.conversion.chat_providers
    assert audit.conversion.has_sms_or_text_cta is True

    assert "Squarespace" in audit.tech_seo.cms_or_platform
    assert "Google Analytics / GA4" in audit.tech_seo.analytics_and_pixels
    assert "Meta Pixel" in audit.tech_seo.analytics_and_pixels
    assert audit.tech_seo.has_schema_org_local_business is True
    assert audit.tech_seo.has_mobile_viewport is True
    assert audit.tech_seo.uses_https is True

    assert audit.scores.automation_gap_score == 0
    assert audit.scores.ai_voice_fit_score < 40
    assert audit.scores.overall_priority_tier == "low"


def test_email_noise_filtering_excludes_assets_and_noise_domains() -> None:
    noisy_html = """<!doctype html>
    <html><body>
      <p>Valid: Hello@RealPlumber.biz, BOOK@realplumber.biz, hello@realplumber.biz</p>
      <p>Asset noise: hero@2x.png, badge@3x.jpg, icon@2x.svg, banner@2x.webp, main@1.css, app@2.js</p>
      <p>Domain noise:
        e1@o12345.ingest.sentry.io,
        e2@sentry-next.wixpress.com,
        e3@example.com,
        e4@domain.com,
        e5@email.com,
        e6@schema.org,
        e7@w3.org,
        e8@lh3.googleusercontent.com
      </p>
      <a href="mailto:Support@RealPlumber.biz?subject=Hi">Email</a>
      <a href="mailto:test@example.com">Fake</a>
    </body></html>
    """
    page = FetchedPage(
        url="https://realplumber.biz",
        final_url="https://realplumber.biz",
        status_code=200,
        html=noisy_html,
        load_time_ms=100,
    )
    result = extract_contacts_from_pages("realplumber.biz", "https://realplumber.biz", [page])
    assert result.contacts.emails == [
        "support@realplumber.biz",
        "hello@realplumber.biz",
        "book@realplumber.biz",
    ]


# ---------------------------------------------------------------------------
# 4. Service Batch Ranking, Partial Failure Resilience & Pitch Brief
# ---------------------------------------------------------------------------


async def test_service_batch_ranking_dedup_and_partial_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        if host == "lonestarhvac.biz" and path in ("", "/"):
            return httpx.Response(200, text=HVAC_HOME_HTML, headers={"content-type": "text/html"})
        if host == "lonestarhvac.biz" and path == "/contact-us":
            return httpx.Response(200, text=HVAC_CONTACT_HTML, headers={"content-type": "text/html"})
        if host == "radiancemedspa.biz":
            return httpx.Response(200, text=MEDSPA_HOME_HTML, headers={"content-type": "text/html"})
        if host == "apexplumbing.biz":
            return httpx.Response(200, text=WARM_PLUMBER_HTML, headers={"content-type": "text/html"})
        if host == "down-site.biz":
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = WebsiteFetcher(resolve_dns=False, client=client)
        service = SmbAuditService(fetcher=fetcher)

        batch = await service.batch_audit_leads(
            urls=[
                "https://radiancemedspa.biz",
                "lonestarhvac.biz",
                "https://lonestarhvac.biz#duplicate",
                "https://apexplumbing.biz",
                "http://127.0.0.1/admin",
                "https://down-site.biz",
            ],
            industry="Home Services",
            max_concurrency=4,
        )

        assert batch["total_submitted"] == 6
        assert batch["succeeded_count"] == 3
        assert batch["failed_count"] == 2
        assert len(batch["audits"]) == 3
        assert len(batch["failed"]) == 2

        # Verify descending ranking by (ai_voice_fit_score + automation_gap_score)
        domains_in_order = [a["domain"] for a in batch["audits"]]
        assert domains_in_order[0] == "lonestarhvac.biz"
        assert domains_in_order[-1] == "radiancemedspa.biz"

        totals = [
            a["scores"]["ai_voice_fit_score"] + a["scores"]["automation_gap_score"]
            for a in batch["audits"]
        ]
        assert totals == sorted(totals, reverse=True)

        # Verify failure records captured both UnsafeUrlError and WebsiteFetchError cleanly
        error_types = {f["error_type"] for f in batch["failed"]}
        assert error_types == {"UnsafeUrlError", "WebsiteFetchError"}

        # Verify batch limits
        with pytest.raises(ValueError):
            await service.batch_audit_leads([])
        with pytest.raises(ValueError):
            await service.batch_audit_leads([f"https://site{i}.biz" for i in range(51)])


async def test_service_generate_pitch_brief_and_extract_contacts() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("", "/"):
            return httpx.Response(200, text=HVAC_HOME_HTML, headers={"content-type": "text/html"})
        if request.url.path == "/contact-us":
            return httpx.Response(200, text=HVAC_CONTACT_HTML, headers={"content-type": "text/html"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = WebsiteFetcher(resolve_dns=False, client=client)
        service = SmbAuditService(fetcher=fetcher)

        contacts_res = await service.extract_contacts("lonestarhvac.biz")
        assert contacts_res.contacts.emails == ["dispatch@lonestarhvac.biz"]
        assert contacts_res.contacts.phones == ["(512) 555-0199"]

        brief = await service.generate_pitch_brief("lonestarhvac.biz", industry="HVAC")
        assert brief.domain == "lonestarhvac.biz"
        assert brief.business_name == "Lone Star HVAC & Cooling"
        assert brief.priority_tier == "hot"
        assert brief.ai_voice_fit_score >= 85
        assert brief.automation_gap_score >= 80
        assert len(brief.top_verified_gaps) >= 3
        assert len(brief.cold_email_subject_options) == 3
        assert len(brief.loom_video_talking_points) >= 4
        assert len(brief.outreach_opening_lines) >= 2
        assert brief.audit_summary["industry"] == "HVAC"
        assert brief.audit_summary["has_online_booking"] is False
        assert any("Lone Star HVAC & Cooling" in s for s in brief.cold_email_subject_options)
        assert any("lonestarhvac.biz" in line for line in brief.loom_video_talking_points)

        # Verify determinism: calling build_pitch_brief on same audit returns identical brief
        audit = await service.audit_website("lonestarhvac.biz", industry="HVAC")
        brief_a = build_pitch_brief(audit, industry="HVAC")
        brief_b = build_pitch_brief(audit, industry="HVAC")
        assert brief_a.model_dump() == brief_b.model_dump()
