"""Deterministic HTML/HTTP signal extraction, opportunity scoring, and pitch brief generation."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Tag

from src.fetcher import FetchedPage, discover_secondary_contact_url
from src.models import (
    AgencyPitchBrief,
    ContactExtractionResult,
    ContactInfo,
    ConversionCapabilities,
    GapEvidence,
    OpportunityScores,
    SmbWebsiteAudit,
    TechAndSeoSignals,
)
from src.url_guard import extract_domain

# --- Email filtering ---
_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,24}\b")
_DISALLOWED_EMAIL_SUFFIXES = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".css",
    ".js",
    ".woff",
    ".woff2",
    ".ttf",
    ".map",
    ".avif",
)
_NOISE_EMAIL_DOMAINS = frozenset(
    {
        "sentry.io",
        "wixpress.com",
        "example.com",
        "example.org",
        "example.net",
        "domain.com",
        "email.com",
        "yourdomain.com",
        "yoursite.com",
        "schema.org",
        "w3.org",
        "googleusercontent.com",
        "mysite.com",
        "test.com",
        "localhost",
    }
)

# --- Phone extraction ---
_US_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?1[\s.\-]?)?(?:\(\s*[2-9]\d{2}\s*\)|[2-9]\d{2})[\s.\-]\d{3}[\s.\-]\d{4}(?!\d)"
)
_INTL_PHONE_RE = re.compile(
    r"(?<!\d)\+[2-9]\d{0,2}[\s.\-]?\(?\d{1,4}\)?(?:[\s.\-]?\d{2,4}){2,4}(?!\d)"
)

# --- CTA / Copy signals ---
_SMS_CTA_RE = re.compile(
    r"\b(?:text\s+us|text\s+now|send\s+us\s+a\s+text|sms\s+us|text\s+for\s+a\s+quote|"
    r"text\s+to\s+book|text\s+or\s+call|call\s+or\s+text|message\s+us\s+via\s+text)\b",
    re.IGNORECASE,
)
_QUOTE_CTA_RE = re.compile(
    r"\b(?:free\s+quote|free\s+estimate|request\s+(?:a\s+)?quote|get\s+(?:a\s+)?quote|"
    r"request\s+(?:an?\s+)?estimate|get\s+(?:an?\s+)?estimate|schedule\s+(?:an?\s+)?estimate|"
    r"free\s+consultation|book\s+(?:a\s+)?consultation|request\s+service)\b",
    re.IGNORECASE,
)
_AFTER_HOURS_RE = re.compile(
    r"\b(?:24\s*/\s*7|24\s*hours|24-hour|after[\s-]?hours|emergency\s+(?:service|repair|call|hvac|plumbing|dispatch)|"
    r"same[\s-]?day\s+service|on[\s-]?call|nights\s+and\s+weekends|available\s+24)\b",
    re.IGNORECASE,
)

# --- 25+ Booking Providers (provider_name -> tuple of lowercase signature tokens) ---
_BOOKING_PROVIDERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Calendly", ("//calendly.com", "assets.calendly.com")),
    ("Acuity Scheduling", ("acuityscheduling.com", "squarespacescheduling.com")),
    (
        "Square Appointments",
        ("squareup.com/appointments", "square.site/book", "book.squareup.com"),
    ),
    (
        "Housecall Pro",
        ("book.housecallpro.com", "housecallpro.com/book", "pro.housecallpro.com/book"),
    ),
    (
        "ServiceTitan",
        ("scheduler.servicetitan.com", "go.servicetitan.com", "servicetitan.com/book", "st-booking"),
    ),
    (
        "Jobber",
        ("clienthub.getjobber.com", "getjobber.com/booking", "getjobber.com/work_requests"),
    ),
    ("Vagaro", ("vagaro.com/", "www.vagaro.com")),
    (
        "Mindbody",
        ("mindbodyonline.com", "widgets.mindbodyonline.com", "healcode.com"),
    ),
    ("JaneApp", ("janeapp.com",)),
    ("Zocdoc", ("zocdoc.com",)),
    ("OpenTable", ("opentable.com", "otstatic.com")),
    ("Resy", ("resy.com/", "widgets.resy.com")),
    ("Booksy", ("booksy.com",)),
    ("Fresha", ("fresha.com",)),
    ("Setmore", ("setmore.com",)),
    ("SimplyBook.me", ("simplybook.me", "simplybook.it")),
    ("Toast", ("toasttab.com",)),
    ("Boulevard", ("joinblvd.com", "blvd.co", "boulevard.io")),
    ("Zenoti", ("zenoti.com",)),
    ("Schedulicity", ("schedulicity.com",)),
    ("Cal.com", ("//cal.com/", "//app.cal.com", "//embed.cal.com")),
    (
        "HubSpot Meetings",
        ("meetings.hubspot.com", "meetings-eu1.hubspot.com", "meetings-na2.hubspot.com"),
    ),
    (
        "GoHighLevel / LeadConnector Booking",
        (
            "api.leadconnectorhq.com/widget/booking",
            "msgsndr.com/widget/booking",
            "link.msgsndr.com/widget/booking",
            "gohighlevel.com/widget/booking",
        ),
    ),
    ("GlossGenius", ("glossgenius.com",)),
    ("Mangomint", ("mangomint.com",)),
    ("NexHealth", ("nexhealth.com",)),
    ("LocalMed", ("localmed.com",)),
    ("FareHarbor", ("fareharbor.com",)),
    (
        "WordPress Booking Plugin",
        (
            "wp-content/plugins/ameliabooking",
            "wp-content/plugins/bookly",
            "wp-content/plugins/simply-schedule-appointments",
        ),
    ),
)

# --- 20+ Chat & SMS Widgets ---
_CHAT_PROVIDERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Podium", ("connect.podium.com", "podium.com/widget", "podium-widget")),
    ("Birdeye", ("birdeye.com/embed", "birdeye.com/widget", "widgets.birdeye.com", "be-webchat")),
    ("Intercom", ("widget.intercom.io", "intercomcdn.com", "intercomsettings")),
    ("Drift", ("js.driftt.com", "drift.com/include", "driftt.com")),
    ("Tidio", ("code.tidio.co", "tidiochat", "tidio.co")),
    ("Crisp", ("client.crisp.chat", "$crisp", "crisp.chat")),
    ("Zendesk", ("static.zdassets.com", "ekr.zdassets.com", "zopim.com", "zendesk.com/embeddable")),
    ("LiveChat", ("cdn.livechatinc.com", "livechatinc.com")),
    ("HubSpot Chat", ("js.usemessages.com", "hs-conversations", "hubspotconversations")),
    (
        "GoHighLevel / LeadConnector Chat",
        (
            "widgets.leadconnectorhq.com",
            "leadconnectorhq.com/chat-widget",
            "chat-widget.leadconnectorhq.com",
            "msgsndr.com/chat-widget",
        ),
    ),
    ("Tawk.to", ("embed.tawk.to", "tawk.to/")),
    ("Freshchat", ("wchat.freshchat.com", "fw-cdn.com", "freshworks.com/widgets")),
    ("Olark", ("static.olark.com", "olark.com")),
    ("ManyChat", ("widget.manychat.com", "manychat.com")),
    ("Voiceflow", ("cdn.voiceflow.com", "voiceflow.com/widget")),
    ("Botpress", ("cdn.botpress.cloud", "botpress.cloud/webchat")),
    ("Chatbase", ("chatbase.co/embed", "www.chatbase.co")),
    ("Smith.ai", ("app.smith.ai/chat", "smith.ai/chat", "smith-ai-chat")),
    ("Ruby", ("chat.ruby.com", "ruby.com/chat", "purechat.com")),
    ("Chatra", ("call.chatra.io", "chatra.io")),
    ("ApexChat", ("apexchat.com", "apex.live")),
    ("Gorgias", ("config.gorgias.chat", "gorgias.chat")),
)
_SMS_ENABLED_CHAT_PROVIDERS = frozenset({"Podium", "Birdeye", "GoHighLevel / LeadConnector Chat"})

# --- CMS & Website Platforms ---
_CMS_SIGNATURES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("WordPress", ("wp-content/", "wp-includes/")),
    ("Wix", ("wixstatic.com", "parastorage.com", "x-wix")),
    ("Squarespace", ("static1.squarespace.com", "squarespace-cdn.com", "squarespace_context")),
    ("Shopify", ("cdn.shopify.com", "shopify.theme", "myshopify.com")),
    ("Webflow", ("website-files.com", "data-wf-site", "webflow.com")),
    ("GoDaddy", ("wsimg.com", "godaddysites.com", "secureserver.net")),
    ("Weebly", ("editmysite.com", "weebly.com", "weeblycloud.com")),
    ("Framer", ("framerusercontent.com", "framer.com/")),
    ("Next.js", ("/_next/static/", "__next_data__")),
)

# --- Analytics & Tracking Pixels ---
_ANALYTICS_SIGNATURES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Google Analytics / GA4",
        (
            "googletagmanager.com/gtag/js",
            "google-analytics.com/analytics.js",
            "google-analytics.com/g/collect",
            "gtag('config'",
            'gtag("config"',
        ),
    ),
    ("Google Tag Manager", ("googletagmanager.com/gtm.js", "'gtm-", '"gtm-')),
    (
        "Meta Pixel",
        (
            "connect.facebook.net/",
            "fbevents.js",
            "fbq('init'",
            'fbq("init"',
            "facebook.com/tr?id=",
        ),
    ),
    ("TikTok Pixel", ("analytics.tiktok.com", "ttq.load")),
    ("LinkedIn Insight Tag", ("snap.licdn.com", "_linkedin_partner_id")),
    ("Microsoft Clarity", ("clarity.ms/tag/", "www.clarity.ms")),
    ("Hotjar", ("static.hotjar.com", "hotjar.com/c/hotjar-")),
)

# --- Embedded third-party form markers ---
_FORM_EMBED_MARKERS = (
    "jotform.com",
    "typeform.com",
    "tally.so",
    "cognitoforms.com",
    "hsforms.net",
    "leadconnectorhq.com/widget/form",
    "wpcf7-form",
    "wpforms-form",
    "gform_wrapper",
)

# --- Schema.org LocalBusiness & common SMB subtypes ---
_LOCAL_BUSINESS_SCHEMA_TYPES = frozenset(
    {
        "localbusiness",
        "homeandconstructionbusiness",
        "hvacbusiness",
        "plumber",
        "electrician",
        "roofingcontractor",
        "locksmith",
        "movingcompany",
        "housepainter",
        "generalcontractor",
        "autorepair",
        "autobodyshop",
        "autodealer",
        "autowash",
        "dentist",
        "medicalbusiness",
        "medicalclinic",
        "physician",
        "optician",
        "pharmacy",
        "veterinarycare",
        "healthandbeautybusiness",
        "beautysalon",
        "dayspa",
        "hairsalon",
        "nailsalon",
        "healthclub",
        "legalservice",
        "attorney",
        "notary",
        "accountingservice",
        "financialservice",
        "insuranceagency",
        "realestateagent",
        "foodestablishment",
        "restaurant",
        "bakery",
        "barorpub",
        "cafeorcoffeeshop",
        "drycleaningorlaundry",
        "selfstorage",
        "professionalservice",
        "store",
        "lodgingbusiness",
        "hotel",
        "travelagency",
        "animalshelter",
        "childcare",
        "emergencyservice",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _extract_visible_text(soup: BeautifulSoup) -> str:
    """Extract clean visible text ignoring script/style/noscript/svg tags."""
    clone = BeautifulSoup(str(soup), "lxml")
    for tag in clone(["script", "style", "noscript", "svg"]):
        tag.decompose()
    return " ".join(clone.get_text(" ", strip=True).split())


def _is_valid_business_email(email: str) -> bool:
    cleaned = email.strip().lower().strip(".,;:!?\"'<>()[]{}")
    if not cleaned or "@" not in cleaned or ".." in cleaned:
        return False
    if any(cleaned.endswith(ext) for ext in _DISALLOWED_EMAIL_SUFFIXES):
        return False
    local, domain = cleaned.rsplit("@", 1)
    if not local or not domain or "." not in domain:
        return False
    if any(domain == noise or domain.endswith(f".{noise}") for noise in _NOISE_EMAIL_DOMAINS):
        return False
    return True


def _extract_emails(soups: list[BeautifulSoup], visible_texts: list[str]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        cleaned = unquote(candidate).strip().lower().strip(".,;:!?\"'<>()[]{}")
        if "?" in cleaned:
            cleaned = cleaned.split("?", 1)[0]
        if _is_valid_business_email(cleaned) and cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)

    for soup in soups:
        for anchor in soup.find_all("a", href=True):
            href = str(anchor.get("href", "")).strip()
            if href.lower().startswith("mailto:"):
                raw_addr = href[7:].split("?", 1)[0]
                for part in raw_addr.split(","):
                    _add(part)

    for text in visible_texts:
        for match in _EMAIL_RE.findall(text):
            _add(match)

    return found


def _format_phone(raw: str) -> tuple[str, str] | None:
    """Return (canonical_digits, formatted_display) or None if invalid/noise."""
    cleaned = unquote(raw).strip()
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) < 10 or len(digits) > 15:
        return None
    if len(set(digits)) == 1:
        return None

    # Normalize North American 10-digit or 1+10-digit numbers consistently
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        if digits[0] in {"0", "1"} or digits[3] in {"0", "1"}:
            return None
        formatted = f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
        return digits, formatted

    # International phone number
    formatted = f"+{digits}"
    return digits, formatted


def _extract_phones(
    soups: list[BeautifulSoup], visible_texts: list[str]
) -> tuple[list[str], bool]:
    phones: list[str] = []
    seen_digits: set[str] = set()
    has_clickable_tel = False

    def _add(raw: str) -> bool:
        parsed = _format_phone(raw)
        if not parsed:
            return False
        key, formatted = parsed
        if key not in seen_digits:
            seen_digits.add(key)
            phones.append(formatted)
        return True

    for soup in soups:
        for anchor in soup.find_all("a", href=True):
            href = str(anchor.get("href", "")).strip()
            if href.lower().startswith("tel:"):
                raw_tel = href[4:].split(";", 1)[0]
                if _add(raw_tel):
                    has_clickable_tel = True

    for text in visible_texts:
        for match in _US_PHONE_RE.findall(text):
            _add(match)
        for match in _INTL_PHONE_RE.findall(text):
            _add(match)

    return phones, has_clickable_tel


def _clean_social_url(url: str) -> str:
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    return urlunsplit(("https", parsed.netloc.lower(), path, "", ""))


def _extract_social_links(soups: list[BeautifulSoup]) -> dict[str, str]:
    socials: dict[str, str] = {}

    for soup in soups:
        for anchor in soup.find_all("a", href=True):
            href = str(anchor.get("href", "")).strip()
            if not href or not href.lower().startswith(("http://", "https://")):
                continue
            parsed = urlsplit(href)
            host = (parsed.hostname or "").lower()
            if host.startswith("www."):
                host = host[4:]
            path = parsed.path.lower().rstrip("/")
            if not path or path == "/":
                continue

            if host in {"facebook.com", "fb.com", "m.facebook.com"}:
                if any(
                    bad in path
                    for bad in ("/sharer", "/share.php", "/dialog/", "/plugins/", "/tr", "/policies", "/help", "/login")
                ):
                    continue
                socials.setdefault("facebook", _clean_social_url(href))
            elif host == "instagram.com":
                if any(path.startswith(bad) for bad in ("/p/", "/reel/", "/explore", "/accounts", "/share")):
                    continue
                socials.setdefault("instagram", _clean_social_url(href))
            elif host == "linkedin.com":
                if any(bad in path for bad in ("/sharing/", "/sharearticle", "/feed", "/login")):
                    continue
                if any(path.startswith(ok) for ok in ("/company/", "/in/", "/school/")):
                    socials.setdefault("linkedin", _clean_social_url(href))
            elif host in {"youtube.com", "m.youtube.com"}:
                if any(path.startswith(ok) for ok in ("/@", "/channel/", "/c/", "/user/")):
                    socials.setdefault("youtube", _clean_social_url(href))
            elif host == "tiktok.com":
                if path.startswith("/@"):
                    socials.setdefault("tiktok", _clean_social_url(href))
            elif host in {"x.com", "twitter.com"}:
                if any(
                    path.startswith(bad)
                    for bad in ("/intent", "/share", "/home", "/search", "/hashtag", "/i/")
                ):
                    continue
                socials.setdefault("x", _clean_social_url(href))
            elif host == "yelp.com":
                if path.startswith("/biz/"):
                    socials.setdefault("yelp", _clean_social_url(href))

    return socials


def _is_lead_contact_form(form: Tag) -> bool:
    role = str(form.get("role", "")).lower()
    if role == "search":
        return False

    attrs_blob = " ".join(
        [
            str(form.get("action", "")),
            str(form.get("id", "")),
            " ".join(form.get("class", []) if isinstance(form.get("class"), list) else [str(form.get("class", ""))]),
        ]
    ).lower()
    if "/search" in attrs_blob and "contact" not in attrs_blob:
        return False

    inputs = form.find_all("input")
    visible_input_types: list[str] = []
    for inp in inputs:
        itype = str(inp.get("type", "text")).strip().lower()
        if itype in {"hidden", "submit", "button", "reset", "image"}:
            continue
        visible_input_types.append(itype)

    if visible_input_types and all(t == "search" for t in visible_input_types):
        return False

    if form.find("textarea") is not None:
        return True

    if len(visible_input_types) >= 2:
        # Exclude pure login forms (username/email + password only)
        if set(visible_input_types) <= {"password", "text", "email"} and "password" in visible_input_types:
            return False
        return True

    form_text = " ".join(form.get_text(" ", strip=True).lower().split())
    lead_keywords = (
        "contact",
        "quote",
        "estimate",
        "inquiry",
        "message",
        "callback",
        "call back",
        "schedule",
        "appointment",
        "consultation",
    )
    if visible_input_types and any(k in attrs_blob or k in form_text for k in lead_keywords):
        return True

    return False


def _detect_contact_form(soups: list[BeautifulSoup], combined_search_blob: str) -> bool:
    for soup in soups:
        for form in soup.find_all("form"):
            if _is_lead_contact_form(form):
                return True
    return any(marker in combined_search_blob for marker in _FORM_EMBED_MARKERS)


def _collect_signal_blob(pages: list[FetchedPage], soups: list[BeautifulSoup]) -> str:
    """Collect lowercase resource URLs, links, iframe srcs, and raw HTML for deterministic signature matching."""
    parts: list[str] = []
    for page, soup in zip(pages, soups):
        parts.append(page.html.lower())
        for tag_name, attr in (("script", "src"), ("iframe", "src"), ("a", "href"), ("link", "href")):
            for tag in soup.find_all(tag_name):
                val = tag.get(attr)
                if val:
                    parts.append(str(val).strip().lower())
    return "\n".join(parts)


def _match_signatures(
    blob: str, signatures: tuple[tuple[str, tuple[str, ...]], ...]
) -> list[str]:
    matched: list[str] = []
    for name, tokens in signatures:
        if any(token in blob for token in tokens):
            matched.append(name)
    return matched


def _detect_cms(soups: list[BeautifulSoup], combined_blob: str) -> list[str]:
    detected = _match_signatures(combined_blob, _CMS_SIGNATURES)
    generator_map = (
        ("wordpress", "WordPress"),
        ("wix", "Wix"),
        ("squarespace", "Squarespace"),
        ("webflow", "Webflow"),
        ("shopify", "Shopify"),
        ("weebly", "Weebly"),
        ("framer", "Framer"),
    )
    for soup in soups:
        for meta in soup.find_all("meta", attrs={"name": re.compile(r"^generator$", re.I)}):
            content = str(meta.get("content", "")).lower()
            for token, label in generator_map:
                if token in content and label not in detected:
                    detected.append(label)
    return detected


def _parse_json_ld_objects(soups: list[BeautifulSoup]) -> list[dict[str, object]]:
    objects: list[dict[str, object]] = []

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            objects.append(node)
            graph = node.get("@graph")
            if isinstance(graph, list):
                for item in graph:
                    _walk(item)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    for soup in soups:
        for script in soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.I)}):
            raw = script.string or script.get_text()
            if not raw or not raw.strip():
                continue
            try:
                parsed = json.loads(raw)
                _walk(parsed)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
    return objects


def _extract_schema_info(soups: list[BeautifulSoup]) -> tuple[bool, str | None]:
    """Return (has_local_business_schema, schema_business_name)."""
    has_local_business = False
    schema_name: str | None = None

    for obj in _parse_json_ld_objects(soups):
        raw_type = obj.get("@type")
        types: list[str] = []
        if isinstance(raw_type, str):
            types = [raw_type.lower()]
        elif isinstance(raw_type, list):
            types = [str(t).lower() for t in raw_type]

        if any(t in _LOCAL_BUSINESS_SCHEMA_TYPES for t in types):
            has_local_business = True
            name_val = obj.get("name")
            if isinstance(name_val, str) and name_val.strip() and not schema_name:
                schema_name = name_val.strip()
        elif "organization" in types and not schema_name:
            name_val = obj.get("name")
            if isinstance(name_val, str) and name_val.strip():
                schema_name = name_val.strip()

    if not has_local_business:
        for soup in soups:
            for tag in soup.find_all(attrs={"itemtype": True}):
                itemtype = str(tag.get("itemtype", "")).lower()
                if "schema.org/" in itemtype:
                    stype = itemtype.rsplit("/", 1)[-1].strip()
                    if stype in _LOCAL_BUSINESS_SCHEMA_TYPES:
                        has_local_business = True
                        break
            if has_local_business:
                break

    return has_local_business, schema_name


def _guess_business_name(
    explicit_name: str | None,
    schema_name: str | None,
    homepage_soup: BeautifulSoup,
    title: str | None,
    domain: str,
) -> str:
    if explicit_name and explicit_name.strip():
        return explicit_name.strip()
    if schema_name:
        return schema_name

    og_site = homepage_soup.find("meta", attrs={"property": "og:site_name"})
    if og_site and og_site.get("content"):
        og_val = str(og_site.get("content")).strip()
        if og_val:
            return og_val

    if title:
        parts = [p.strip() for p in re.split(r"\s*(?:\||—|–|·|\s-\s|:\s)\s*", title) if p.strip()]
        generic = {"home", "homepage", "welcome", "index"}
        for part in parts:
            if part.lower() not in generic and len(part) <= 70:
                return part

    base = domain.split(".", 1)[0] if "." in domain else domain
    words = [w.capitalize() for w in re.split(r"[-_]+", base) if w]
    return " ".join(words) or domain


def _find_contact_page_url(pages: list[FetchedPage]) -> str | None:
    if len(pages) > 1:
        for page in pages[1:]:
            if "contact" in page.final_url.lower():
                return page.final_url
    discovered = discover_secondary_contact_url(pages[0].final_url, pages[0].html)
    if discovered and "contact" in discovered.lower():
        return discovered
    if len(pages) > 1:
        return pages[1].final_url
    return discovered


def _detect_sms_cta(
    soups: list[BeautifulSoup], visible_texts: list[str], chat_providers: list[str]
) -> bool:
    if any(provider in _SMS_ENABLED_CHAT_PROVIDERS for provider in chat_providers):
        return True
    for soup in soups:
        for anchor in soup.find_all("a", href=True):
            if str(anchor.get("href", "")).strip().lower().startswith("sms:"):
                return True
    for text in visible_texts:
        if _SMS_CTA_RE.search(text):
            return True
    return False


def _compute_scores(
    contacts: ContactInfo,
    conversion: ConversionCapabilities,
    tech_seo: TechAndSeoSignals,
    industry: str | None = None,
) -> OpportunityScores:
    breakdown: dict[str, int] = {}

    # --- Automation Gap Score (0-100) ---
    gap_score = 0
    if not conversion.has_online_booking:
        gap_score += 30
        breakdown["gap_no_online_booking"] = 30
    if not conversion.has_chat_widget:
        gap_score += 20
        breakdown["gap_no_chat_widget"] = 20
    if not contacts.contact_form_detected:
        gap_score += 15
        breakdown["gap_no_contact_form"] = 15
    if not contacts.has_clickable_tel_link:
        gap_score += 10
        breakdown["gap_no_clickable_tel"] = 10
    if len(tech_seo.analytics_and_pixels) == 0:
        gap_score += 10
        breakdown["gap_no_analytics_or_pixels"] = 10
    if not tech_seo.has_mobile_viewport:
        gap_score += 5
        breakdown["gap_no_mobile_viewport"] = 5
    if not tech_seo.uses_https:
        gap_score += 5
        breakdown["gap_no_https"] = 5
    if tech_seo.load_time_ms is not None and tech_seo.load_time_ms > 3000:
        gap_score += 5
        breakdown["gap_slow_load_over_3s"] = 5
    gap_score = max(0, min(100, gap_score))

    # --- AI Voice Receptionist Fit Score (0-100) ---
    voice_score = 0
    has_phone = len(contacts.phones) > 0
    has_local_service_signal = bool(
        conversion.has_quote_or_estimate_cta
        or tech_seo.has_schema_org_local_business
        or (industry and industry.strip())
    )

    if has_phone:
        voice_score += 25
        breakdown["voice_phone_listed"] = 25
    if has_local_service_signal:
        voice_score += 10
        breakdown["voice_local_service_signal"] = 10
    if not conversion.has_online_booking:
        voice_score += 25
        breakdown["voice_no_online_booking"] = 25
    if not conversion.has_chat_widget:
        voice_score += 15
        breakdown["voice_no_chat_widget"] = 15
    if not conversion.has_sms_or_text_cta:
        voice_score += 10
        breakdown["voice_no_sms_cta"] = 10
    if conversion.has_after_hours_or_24_7_mention and (
        not conversion.has_online_booking or not conversion.has_chat_widget
    ):
        voice_score += 15
        breakdown["voice_after_hours_without_automation"] = 15

    # Businesses that already operate both online booking and chat widgets have low immediate AI voice urgency
    if conversion.has_online_booking and conversion.has_chat_widget:
        voice_score -= 15
        breakdown["voice_existing_booking_and_chat_maturity"] = -15

    voice_score = max(0, min(100, voice_score))

    top_score = max(voice_score, gap_score)
    if top_score >= 65:
        tier = "hot"
    elif top_score >= 40:
        tier = "warm"
    else:
        tier = "low"

    if voice_score >= 65 and has_phone and not conversion.has_online_booking:
        if conversion.has_after_hours_or_24_7_mention:
            primary_offer = "24/7 AI Voice Receptionist + Missed-Call Text-Back"
        else:
            primary_offer = "AI Voice Receptionist + Automated Online Booking"
    elif not conversion.has_online_booking:
        primary_offer = "Online Booking & Automated Lead Intake"
    elif not conversion.has_chat_widget:
        primary_offer = "AI Web Chat & SMS Lead Capture Widget"
    elif not contacts.contact_form_detected:
        primary_offer = "Website Conversion & Lead Form Automation"
    elif len(tech_seo.analytics_and_pixels) == 0:
        primary_offer = "Conversion Tracking & Retargeting Pixel Setup"
    elif gap_score >= 20:
        primary_offer = "Website Conversion & Technical Hygiene Refresh"
    else:
        primary_offer = "AI Lead Nurture & CRM Follow-Up Optimization"

    return OpportunityScores(
        ai_voice_fit_score=voice_score,
        automation_gap_score=gap_score,
        overall_priority_tier=tier,
        primary_recommended_offer=primary_offer,
        scoring_breakdown=breakdown,
    )


def _build_gap_evidences(
    pages_inspected: list[str],
    contacts: ContactInfo,
    conversion: ConversionCapabilities,
    tech_seo: TechAndSeoSignals,
) -> list[GapEvidence]:
    gaps: list[GapEvidence] = []
    pages_desc = ", ".join(pages_inspected)

    if conversion.has_after_hours_or_24_7_mention and (
        not conversion.has_online_booking or not conversion.has_chat_widget
    ):
        gaps.append(
            GapEvidence(
                code="AFTER_HOURS_CALL_LEAKAGE",
                severity="high",
                title="24/7 or emergency service advertised without automated capture",
                evidence=(
                    f"Inspected page copy mentions 24/7, after-hours, or emergency service on {pages_desc}, "
                    f"while online booking ({conversion.has_online_booking}) and web chat ({conversion.has_chat_widget}) "
                    "are not both present to capture after-hours inquiries."
                ),
                recommended_service="ai_voice_receptionist",
            )
        )

    if contacts.phones and not conversion.has_online_booking and not conversion.has_chat_widget:
        gaps.append(
            GapEvidence(
                code="PHONE_FIRST_NO_AUTOMATION",
                severity="high",
                title="Phone-first lead intake with no booking or chat fallback",
                evidence=(
                    f"Listed business phone ({contacts.phones[0]}) across {pages_desc} with neither "
                    "an online booking widget nor a chat widget detected."
                ),
                recommended_service="ai_voice_receptionist",
            )
        )

    if not conversion.has_online_booking:
        gaps.append(
            GapEvidence(
                code="NO_ONLINE_BOOKING",
                severity="high",
                title="No online booking or self-serve scheduling detected",
                evidence=(
                    f"Checked scripts, iframes, and links across {len(pages_inspected)} page(s) ({pages_desc}); "
                    "no scheduling/booking widget or booking portal link was found."
                ),
                recommended_service="online_booking_automation",
            )
        )

    if not conversion.has_chat_widget:
        gaps.append(
            GapEvidence(
                code="NO_CHAT_WIDGET",
                severity="high" if not conversion.has_online_booking else "medium",
                title="No live chat or AI web chat widget detected",
                evidence=(
                    f"No recognized chat or SMS web widget script was detected across {pages_desc}."
                ),
                recommended_service="ai_web_chat_sms",
            )
        )

    if contacts.phones and not conversion.has_sms_or_text_cta and not conversion.has_chat_widget:
        gaps.append(
            GapEvidence(
                code="NO_SMS_OR_TEXT_CTA",
                severity="medium",
                title="No SMS / text-us option for mobile visitors",
                evidence=(
                    f"Website lists phone contact ({contacts.phones[0]}) on {pages_desc} without an sms: link, "
                    "text-us CTA, or SMS-capable chat widget."
                ),
                recommended_service="ai_web_chat_sms",
            )
        )

    if not contacts.contact_form_detected:
        gaps.append(
            GapEvidence(
                code="NO_CONTACT_FORM",
                severity="high" if not conversion.has_online_booking else "medium",
                title="No lead capture or contact form detected",
                evidence=(
                    f"No multi-field lead/contact form or embedded form widget was found on {pages_desc}."
                ),
                recommended_service="website_conversion_refresh",
            )
        )

    if contacts.phones and not contacts.has_clickable_tel_link:
        gaps.append(
            GapEvidence(
                code="NON_CLICKABLE_PHONE",
                severity="medium",
                title="Phone number is not a clickable tap-to-call link",
                evidence=(
                    f"Detected phone number ({contacts.phones[0]}) in page text on {pages_desc}, "
                    "but no clickable <a href=\"tel:...\"> link was found."
                ),
                recommended_service="website_conversion_refresh",
            )
        )

    if len(tech_seo.analytics_and_pixels) == 0:
        gaps.append(
            GapEvidence(
                code="NO_ANALYTICS_OR_PIXELS",
                severity="medium",
                title="No analytics or retargeting pixels detected",
                evidence=(
                    f"No Google Analytics/GA4, Google Tag Manager, Meta Pixel, TikTok Pixel, "
                    f"LinkedIn Insight, Clarity, or Hotjar tags were detected on {pages_desc}."
                ),
                recommended_service="lead_tracking_retargeting",
            )
        )

    if not tech_seo.has_mobile_viewport:
        gaps.append(
            GapEvidence(
                code="MISSING_MOBILE_VIEWPORT",
                severity="medium",
                title="Missing mobile viewport meta tag",
                evidence=f"No <meta name=\"viewport\"> tag was present on {tech_seo.final_url}.",
                recommended_service="website_conversion_refresh",
            )
        )

    if not tech_seo.uses_https:
        gaps.append(
            GapEvidence(
                code="NO_HTTPS",
                severity="medium",
                title="Website does not serve over HTTPS",
                evidence=f"Final resolved URL ({tech_seo.final_url}) uses HTTP instead of HTTPS.",
                recommended_service="website_conversion_refresh",
            )
        )

    if tech_seo.load_time_ms is not None and tech_seo.load_time_ms > 3000:
        gaps.append(
            GapEvidence(
                code="SLOW_PAGE_LOAD",
                severity="low",
                title="Slow initial HTML response time (>3s)",
                evidence=(
                    f"Homepage {tech_seo.final_url} took {tech_seo.load_time_ms}ms to return HTML."
                ),
                recommended_service="website_conversion_refresh",
            )
        )

    if not tech_seo.has_schema_org_local_business:
        gaps.append(
            GapEvidence(
                code="MISSING_LOCAL_BUSINESS_SCHEMA",
                severity="low",
                title="Missing LocalBusiness Schema.org structured data",
                evidence=(
                    f"No Schema.org LocalBusiness (or local service subtype) JSON-LD/microdata found on {tech_seo.final_url}."
                ),
                recommended_service="lead_tracking_retargeting",
            )
        )

    return gaps


def _build_factual_outreach_hooks(
    domain: str,
    contacts: ContactInfo,
    conversion: ConversionCapabilities,
    tech_seo: TechAndSeoSignals,
    gaps: list[GapEvidence],
) -> list[str]:
    hooks: list[str] = []

    if conversion.has_after_hours_or_24_7_mention and not conversion.has_online_booking:
        hooks.append(
            f"{domain} highlights 24/7 or emergency availability, yet visitors cannot self-book online when calling after hours."
        )

    if contacts.phones and not conversion.has_online_booking and not conversion.has_chat_widget:
        hooks.append(
            f"Your website ({domain}) routes inquiries to {contacts.phones[0]} with no online booking widget or web chat fallback."
        )
    elif not conversion.has_online_booking:
        hooks.append(
            f"Inspected {domain} and found no self-serve online booking widget for visitors ready to schedule."
        )

    if contacts.phones and not contacts.has_clickable_tel_link:
        hooks.append(
            f"Your listed number ({contacts.phones[0]}) on {domain} is not wrapped in a clickable tap-to-call link for mobile visitors."
        )

    if not conversion.has_chat_widget:
        hooks.append(
            f"No live chat or SMS web widget was detected on {domain}, leaving quick visitor questions unanswered until someone calls."
        )

    if len(tech_seo.analytics_and_pixels) == 0:
        hooks.append(
            f"No GA4, GTM, or Meta retargeting pixel was detected on {domain}, so inbound website visits are not tracked for remarketing."
        )

    if not hooks and gaps:
        hooks.append(f"Audit of {domain} identified: {gaps[0].title}.")

    if not hooks:
        providers = ", ".join(conversion.booking_providers + conversion.chat_providers)
        hooks.append(
            f"{domain} already runs modern intake tooling ({providers}); opportunity is optimizing lead speed-to-contact and follow-up."
        )

    return hooks[:5]


def extract_contacts_from_pages(
    input_url: str,
    normalized_url: str,
    pages: list[FetchedPage],
) -> ContactExtractionResult:
    """Extract public business contact info and social links from fetched pages."""
    if not pages:
        raise ValueError("At least one FetchedPage is required.")

    soups = [BeautifulSoup(page.html, "lxml") for page in pages]
    visible_texts = [_extract_visible_text(soup) for soup in soups]
    combined_blob = _collect_signal_blob(pages, soups)

    emails = _extract_emails(soups, visible_texts)
    phones, has_clickable_tel = _extract_phones(soups, visible_texts)
    socials = _extract_social_links(soups)
    contact_form_detected = _detect_contact_form(soups, combined_blob)
    contact_page_url = _find_contact_page_url(pages)

    homepage_soup = soups[0]
    title_tag = homepage_soup.find("title")
    title = title_tag.get_text(" ", strip=True) if title_tag else None
    _, schema_name = _extract_schema_info(soups)
    domain = extract_domain(pages[0].final_url or normalized_url)
    business_name_guess = _guess_business_name(None, schema_name, homepage_soup, title, domain)

    contacts = ContactInfo(
        emails=emails,
        phones=phones,
        has_clickable_tel_link=has_clickable_tel,
        contact_form_detected=contact_form_detected,
        contact_page_url=contact_page_url,
        social_links=socials,
    )

    return ContactExtractionResult(
        input_url=input_url,
        normalized_url=normalized_url,
        domain=domain,
        business_name_guess=business_name_guess,
        extracted_at=_utc_now_iso(),
        pages_inspected=[page.final_url for page in pages],
        contacts=contacts,
    )


def analyze_smb_pages(
    input_url: str,
    normalized_url: str,
    pages: list[FetchedPage],
    business_name: str | None = None,
    industry: str | None = None,
) -> SmbWebsiteAudit:
    """Run deterministic SMB website gap extraction and agency lead qualification scoring."""
    if not pages:
        raise ValueError("At least one FetchedPage is required.")

    homepage = pages[0]
    soups = [BeautifulSoup(page.html, "lxml") for page in pages]
    homepage_soup = soups[0]
    visible_texts = [_extract_visible_text(soup) for soup in soups]
    combined_blob = _collect_signal_blob(pages, soups)
    pages_inspected = [page.final_url for page in pages]

    # Contacts
    emails = _extract_emails(soups, visible_texts)
    phones, has_clickable_tel = _extract_phones(soups, visible_texts)
    socials = _extract_social_links(soups)
    contact_form_detected = _detect_contact_form(soups, combined_blob)
    contact_page_url = _find_contact_page_url(pages)
    contacts = ContactInfo(
        emails=emails,
        phones=phones,
        has_clickable_tel_link=has_clickable_tel,
        contact_form_detected=contact_form_detected,
        contact_page_url=contact_page_url,
        social_links=socials,
    )

    # Conversion capabilities
    booking_providers = _match_signatures(combined_blob, _BOOKING_PROVIDERS)
    chat_providers = _match_signatures(combined_blob, _CHAT_PROVIDERS)
    has_sms_cta = _detect_sms_cta(soups, visible_texts, chat_providers)
    has_quote_cta = any(_QUOTE_CTA_RE.search(text) is not None for text in visible_texts)
    has_after_hours = any(_AFTER_HOURS_RE.search(text) is not None for text in visible_texts)

    conversion = ConversionCapabilities(
        has_online_booking=len(booking_providers) > 0,
        booking_providers=booking_providers,
        has_chat_widget=len(chat_providers) > 0,
        chat_providers=chat_providers,
        has_sms_or_text_cta=has_sms_cta,
        has_quote_or_estimate_cta=has_quote_cta,
        has_after_hours_or_24_7_mention=has_after_hours,
    )

    # Tech & SEO signals
    title_tag = homepage_soup.find("title")
    title = title_tag.get_text(" ", strip=True) if title_tag and title_tag.get_text(strip=True) else None
    meta_desc_tag = homepage_soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    meta_description = (
        str(meta_desc_tag.get("content", "")).strip() or None if meta_desc_tag else None
    )
    viewport_tag = homepage_soup.find("meta", attrs={"name": re.compile(r"^viewport$", re.I)})
    has_mobile_viewport = bool(viewport_tag and str(viewport_tag.get("content", "")).strip())
    cms_or_platform = _detect_cms(soups, combined_blob)
    analytics_and_pixels = _match_signatures(combined_blob, _ANALYTICS_SIGNATURES)
    has_schema_local_business, schema_name = _extract_schema_info(soups)

    uses_https = urlsplit(homepage.final_url).scheme.lower() == "https"
    tech_seo = TechAndSeoSignals(
        uses_https=uses_https,
        http_status=homepage.status_code,
        final_url=homepage.final_url,
        load_time_ms=homepage.load_time_ms,
        has_mobile_viewport=has_mobile_viewport,
        title=title,
        meta_description=meta_description,
        cms_or_platform=cms_or_platform,
        analytics_and_pixels=analytics_and_pixels,
        has_schema_org_local_business=has_schema_local_business,
    )

    domain = extract_domain(homepage.final_url or normalized_url)
    business_name_guess = _guess_business_name(
        business_name, schema_name, homepage_soup, title, domain
    )

    scores = _compute_scores(contacts, conversion, tech_seo, industry=industry)
    detected_gaps = _build_gap_evidences(pages_inspected, contacts, conversion, tech_seo)
    factual_hooks = _build_factual_outreach_hooks(
        domain, contacts, conversion, tech_seo, detected_gaps
    )

    return SmbWebsiteAudit(
        input_url=input_url,
        normalized_url=normalized_url,
        domain=domain,
        business_name_guess=business_name_guess,
        audited_at=_utc_now_iso(),
        pages_inspected=pages_inspected,
        contacts=contacts,
        conversion=conversion,
        tech_seo=tech_seo,
        scores=scores,
        detected_gaps=detected_gaps,
        factual_outreach_hooks=factual_hooks,
    )


def build_pitch_brief(
    audit: SmbWebsiteAudit, industry: str | None = None
) -> AgencyPitchBrief:
    """Build a strictly factual B2B outreach brief grounded exclusively in audit observations."""
    business_name = audit.business_name_guess or audit.domain
    severity_rank = {"high": 0, "medium": 1, "low": 2}
    top_gaps = sorted(
        audit.detected_gaps,
        key=lambda g: (severity_rank.get(g.severity, 3), g.code),
    )[:5]

    top_gap = top_gaps[0] if top_gaps else None
    industry_label = industry.strip() if industry and industry.strip() else "local service"

    # Subject options grounded strictly in observed business name / domain / gaps
    subjects: list[str] = []
    if audit.conversion.has_after_hours_or_24_7_mention and not audit.conversion.has_online_booking:
        subjects.append(f"Quick idea for {business_name}'s 24/7 inbound calls")
    elif not audit.conversion.has_online_booking:
        subjects.append(f"Quick observation on {audit.domain} (online booking)")
    elif not audit.conversion.has_chat_widget:
        subjects.append(f"Quick observation on {audit.domain} (instant web/SMS capture)")
    else:
        subjects.append(f"Quick note on {audit.domain}'s lead follow-up stack")

    if audit.contacts.phones and not audit.conversion.has_online_booking:
        subjects.append(f"Missed calls on {audit.contacts.phones[0]}? ({business_name})")
    elif top_gap is not None:
        subjects.append(f"{business_name}: {top_gap.title}")
    else:
        subjects.append(f"{business_name} website intake review ({audit.domain})")

    subjects.append(f"2-minute walkthrough for {business_name} ({audit.scores.primary_recommended_offer})")

    # Loom talking points grounded strictly in observed signals
    loom_points: list[str] = [
        f"Open {audit.tech_seo.final_url} ({len(audit.pages_inspected)} page(s) inspected; HTTP {audit.tech_seo.http_status}, {audit.tech_seo.load_time_ms}ms HTML load)."
    ]
    if audit.tech_seo.cms_or_platform:
        loom_points.append(
            f"Note current website platform ({', '.join(audit.tech_seo.cms_or_platform)}) so integration stays drop-in without a rebuild."
        )
    for gap in top_gaps[:3]:
        loom_points.append(f"Show verified gap [{gap.code}]: {gap.title} — {gap.evidence}")
    if not top_gaps:
        existing_stack = ", ".join(
            audit.conversion.booking_providers
            + audit.conversion.chat_providers
            + audit.tech_seo.analytics_and_pixels
        )
        loom_points.append(
            f"Acknowledge strong existing setup ({existing_stack or 'HTTPS + mobile viewport'}) and focus on automated CRM speed-to-lead."
        )
    loom_points.append(
        f"Present recommended next step: {audit.scores.primary_recommended_offer} tailored for {business_name} ({industry_label})."
    )

    # Outreach opening lines strictly referencing verified observations
    openers: list[str] = list(audit.factual_outreach_hooks[:3])
    if not openers:
        openers.append(
            f"I just reviewed {audit.domain} and put together a brief technical audit of your current lead capture setup."
        )

    audit_summary: dict[str, object] = {
        "pages_inspected": audit.pages_inspected,
        "uses_https": audit.tech_seo.uses_https,
        "http_status": audit.tech_seo.http_status,
        "load_time_ms": audit.tech_seo.load_time_ms,
        "cms_or_platform": audit.tech_seo.cms_or_platform,
        "analytics_and_pixels": audit.tech_seo.analytics_and_pixels,
        "booking_providers": audit.conversion.booking_providers,
        "chat_providers": audit.conversion.chat_providers,
        "has_online_booking": audit.conversion.has_online_booking,
        "has_chat_widget": audit.conversion.has_chat_widget,
        "has_sms_or_text_cta": audit.conversion.has_sms_or_text_cta,
        "contact_form_detected": audit.contacts.contact_form_detected,
        "gap_count": len(audit.detected_gaps),
    }
    if industry and industry.strip():
        audit_summary["industry"] = industry.strip()

    return AgencyPitchBrief(
        domain=audit.domain,
        business_name=business_name,
        priority_tier=audit.scores.overall_priority_tier,
        ai_voice_fit_score=audit.scores.ai_voice_fit_score,
        automation_gap_score=audit.scores.automation_gap_score,
        recommended_package=audit.scores.primary_recommended_offer,
        top_verified_gaps=top_gaps,
        cold_email_subject_options=subjects,
        loom_video_talking_points=loom_points,
        outreach_opening_lines=openers,
        contacts=audit.contacts,
        audit_summary=audit_summary,
    )
