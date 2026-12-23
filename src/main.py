"""Dual-mode entrypoint for smb-lead-audit-mcp (Apify Standby / Railway Server & Batch Actor).

Standby / Server mode is activated when ANY of the following holds:
  1. ``APIFY_META_ORIGIN == "STANDBY"``
  2. ``SMB_AUDIT_SERVER_MODE == "true"``
  3. Running outside Apify (``not Actor.is_at_home()``), ``PORT`` is set,
     and ``SMB_AUDIT_BATCH_MODE`` is not ``"true"``.

Otherwise runs in Apify Batch Actor mode, reading Actor input via
``Actor.get_input()`` and pushing results via ``Actor.push_data()``.

Strict billing invariant:
``charge_event`` is ONLY called AFTER ``SmbAuditService`` succeeds and returns
verified non-empty data. ``UnsafeUrlError``, ``WebsiteFetchError``, ``ValueError``,
and failed items in batch runs are NEVER billed.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import uvicorn
from apify import Actor
from pydantic import ValidationError

from src.billing import charge_event, is_ppe_enabled
from src.fetcher import WebsiteFetchError
from src.mcp_server import (
    create_asgi_app,
    is_valid_audit,
    is_valid_contact_extraction,
    is_valid_pitch_brief,
    validate_optional_str,
    validate_urls_list,
)
from src.service import SmbAuditService
from src.url_guard import UnsafeUrlError

logger = logging.getLogger(__name__)

VALID_BATCH_MODES = frozenset(
    {
        "audit_website",
        "batch_audit",
        "extract_contacts",
        "pitch_brief",
    }
)


def is_server_mode() -> bool:
    """Determine whether to boot the HTTP/MCP server or run a Batch Actor job."""
    if os.environ.get("APIFY_META_ORIGIN", "").strip().upper() == "STANDBY":
        return True
    if os.environ.get("SMB_AUDIT_SERVER_MODE", "").strip().lower() == "true":
        return True
    if (
        not Actor.is_at_home()
        and bool(os.environ.get("PORT", "").strip())
        and os.environ.get("SMB_AUDIT_BATCH_MODE", "").strip().lower() != "true"
    ):
        return True
    return False


def get_server_port() -> int:
    """Resolve bind port from Apify Standby or Railway environment variables."""
    raw_port = os.environ.get("APIFY_CONTAINER_PORT") or os.environ.get("PORT") or "3000"
    return int(raw_port)


def _normalize_batch_urls(actor_input: dict[str, Any]) -> list[str]:
    """Accept ``urls: [...]`` (any size) or fallback ``url: 'https://...'`` in batch mode."""
    raw_urls = actor_input.get("urls")
    if raw_urls is None and actor_input.get("url"):
        raw_urls = [actor_input["url"]]
    if isinstance(raw_urls, str):
        raw_urls = [u.strip() for u in raw_urls.splitlines() if u.strip()]
    return validate_urls_list(raw_urls or [], max_count=None)


def _is_valid_audit_dict(item: Any) -> bool:
    """Return True if a serialized audit dict contains valid inspected website data."""
    if not isinstance(item, dict):
        return False
    domain = item.get("domain")
    normalized_url = item.get("normalized_url")
    pages = item.get("pages_inspected")
    return bool(
        isinstance(domain, str)
        and domain.strip()
        and isinstance(normalized_url, str)
        and normalized_url.strip()
        and isinstance(pages, list)
        and len(pages) > 0
    )


async def run_server(service: SmbAuditService | None = None) -> None:
    """Run the Starlette + FastMCP Streamable HTTP ASGI server with uvicorn."""
    port = get_server_port()
    log_level = os.environ.get("LOG_LEVEL", "info").strip().lower()
    app = create_asgi_app(service=service)
    logger.info("Starting smb-lead-audit-mcp server on 0.0.0.0:%d", port)
    config = uvicorn.Config(
        app=app,
        host="0.0.0.0",
        port=port,
        log_level=log_level,
    )
    server = uvicorn.Server(config)
    await server.serve()


async def run_batch(service: SmbAuditService | None = None) -> list[dict[str, Any]]:
    """Execute one Apify Batch Actor run from Actor input and push dataset items."""
    actor_input: dict[str, Any] = await Actor.get_input() or {}
    mode = str(actor_input.get("mode") or "batch_audit").strip().lower()
    if mode not in VALID_BATCH_MODES:
        msg = f"Invalid mode {mode!r}. Expected one of {sorted(VALID_BATCH_MODES)}."
        logger.error(msg)
        await Actor.fail(status_message=msg)
        return []

    try:
        urls = _normalize_batch_urls(actor_input)
    except ValueError as exc:
        msg = f"Invalid batch input urls: {exc}"
        logger.error(msg)
        await Actor.fail(status_message=msg)
        return []

    try:
        business_name = validate_optional_str(
            actor_input.get("business_name"), "business_name"
        )
        industry = validate_optional_str(actor_input.get("industry"), "industry")
    except ValueError as exc:
        msg = f"Invalid batch input parameters: {exc}"
        logger.error(msg)
        await Actor.fail(status_message=msg)
        return []

    inspect_contact_page = bool(actor_input.get("inspect_contact_page", True))
    raw_concurrency = actor_input.get("max_concurrency")
    try:
        max_concurrency = 8 if raw_concurrency is None else int(raw_concurrency)
        if isinstance(raw_concurrency, bool) or max_concurrency < 1 or max_concurrency > 25:
            raise ValueError("max_concurrency must be an integer between 1 and 25")
    except (TypeError, ValueError) as exc:
        msg = f"Invalid max_concurrency: {exc}"
        logger.error(msg)
        await Actor.fail(status_message=msg)
        return []

    owns_service = service is None
    svc = service if service is not None else SmbAuditService()
    pushed_items: list[dict[str, Any]] = []

    try:
        if mode == "batch_audit":
            chunk_size = 50
            for start in range(0, len(urls), chunk_size):
                chunk = urls[start : start + chunk_size]
                result = await svc.batch_audit_leads(
                    urls=chunk,
                    industry=industry,
                    inspect_contact_page=inspect_contact_page,
                    max_concurrency=max_concurrency,
                )
                audits = result.get("audits") or []
                failed = result.get("failed") or []

                for audit_item in audits:
                    if not _is_valid_audit_dict(audit_item):
                        logger.warning(
                            "Skipping invalid audit item in batch_audit without charging"
                        )
                        continue
                    await charge_event("smb-audit", count=1)
                    await Actor.push_data(audit_item)
                    pushed_items.append(audit_item)

                for failed_item in failed:
                    err_record = (
                        {**failed_item, "mode": mode, "charged": False}
                        if isinstance(failed_item, dict)
                        else {"mode": mode, "error": str(failed_item), "charged": False}
                    )
                    await Actor.push_data(err_record)
                    pushed_items.append(err_record)

        elif mode == "audit_website":
            for url in urls:
                try:
                    audit = await svc.audit_website(
                        url=url,
                        business_name=business_name if len(urls) == 1 else None,
                        industry=industry,
                        inspect_contact_page=inspect_contact_page,
                    )
                    if not is_valid_audit(audit):
                        raise ValueError(f"Empty or incomplete audit returned for {url}")
                    await charge_event("smb-audit", count=1)
                    payload = audit.model_dump(mode="json")
                    await Actor.push_data(payload)
                    pushed_items.append(payload)
                except (UnsafeUrlError, WebsiteFetchError, ValueError, ValidationError) as exc:
                    logger.warning("audit_website failed for %s without charging: %s", url, exc)
                    err_item = {
                        "mode": mode,
                        "url": url,
                        "error": str(exc),
                        "charged": False,
                    }
                    await Actor.push_data(err_item)
                    pushed_items.append(err_item)

        elif mode == "extract_contacts":
            for url in urls:
                try:
                    contact_result = await svc.extract_contacts(
                        url=url,
                        inspect_contact_page=inspect_contact_page,
                    )
                    if not is_valid_contact_extraction(contact_result):
                        raise ValueError(f"Empty contact extraction returned for {url}")
                    await charge_event("contact-extract", count=1)
                    payload = contact_result.model_dump(mode="json")
                    await Actor.push_data(payload)
                    pushed_items.append(payload)
                except (UnsafeUrlError, WebsiteFetchError, ValueError, ValidationError) as exc:
                    logger.warning("extract_contacts failed for %s without charging: %s", url, exc)
                    err_item = {
                        "mode": mode,
                        "url": url,
                        "error": str(exc),
                        "charged": False,
                    }
                    await Actor.push_data(err_item)
                    pushed_items.append(err_item)

        elif mode == "pitch_brief":
            for url in urls:
                try:
                    brief = await svc.generate_pitch_brief(
                        url=url,
                        business_name=business_name if len(urls) == 1 else None,
                        industry=industry,
                    )
                    if not is_valid_pitch_brief(brief):
                        raise ValueError(f"Empty pitch brief returned for {url}")
                    await charge_event("pitch-brief", count=1)
                    payload = brief.model_dump(mode="json")
                    await Actor.push_data(payload)
                    pushed_items.append(payload)
                except (UnsafeUrlError, WebsiteFetchError, ValueError, ValidationError) as exc:
                    logger.warning("pitch_brief failed for %s without charging: %s", url, exc)
                    err_item = {
                        "mode": mode,
                        "url": url,
                        "error": str(exc),
                        "charged": False,
                    }
                    await Actor.push_data(err_item)
                    pushed_items.append(err_item)
    finally:
        if owns_service:
            await svc.aclose()

    return pushed_items


async def main() -> None:
    """Primary async entrypoint for Standby/Railway server or Apify Batch execution."""
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if is_server_mode():
        needs_actor_ctx = (
            os.environ.get("APIFY_META_ORIGIN", "").strip().upper() == "STANDBY"
            or is_ppe_enabled()
        )
        if needs_actor_ctx:
            async with Actor:
                await run_server()
        else:
            await run_server()
    else:
        async with Actor:
            await run_batch()


if __name__ == "__main__":
    asyncio.run(main())
