"""Async orchestration service for single-site audits, batch lead ranking, contact extraction, and pitch briefs."""

from __future__ import annotations

import asyncio
from typing import Any

from src.analyzer import analyze_smb_pages, build_pitch_brief, extract_contacts_from_pages
from src.fetcher import WebsiteFetcher, WebsiteFetchError
from src.models import AgencyPitchBrief, ContactExtractionResult, SmbWebsiteAudit
from src.url_guard import UnsafeUrlError, normalize_url


class SmbAuditService:
    """High-level service coordinating SSRF-safe fetching and deterministic SMB website auditing."""

    def __init__(self, fetcher: WebsiteFetcher | None = None) -> None:
        self._owns_fetcher = fetcher is None
        self._fetcher = fetcher if fetcher is not None else WebsiteFetcher()

    async def aclose(self) -> None:
        """Close the owned WebsiteFetcher client."""
        if self._owns_fetcher:
            await self._fetcher.aclose()

    async def audit_website(
        self,
        url: str,
        business_name: str | None = None,
        industry: str | None = None,
        inspect_contact_page: bool = True,
    ) -> SmbWebsiteAudit:
        """Fetch and deterministically audit a single local SMB website."""
        pages = await self._fetcher.fetch_site_pages(
            url, inspect_contact_page=inspect_contact_page
        )
        return analyze_smb_pages(
            input_url=url,
            normalized_url=pages[0].url,
            pages=pages,
            business_name=business_name,
            industry=industry,
        )

    async def batch_audit_leads(
        self,
        urls: list[str],
        industry: str | None = None,
        inspect_contact_page: bool = True,
        max_concurrency: int = 8,
        max_urls: int = 50,
    ) -> dict[str, Any]:
        """Concurrently audit and rank a batch of SMB URLs with per-URL failure isolation.

        - Enforces ``1 <= len(urls) <= max_urls``.
        - Deduplicates valid normalized URLs while preserving per-URL errors in ``failed``.
        - Runs up to ``max_concurrency`` concurrent website audits.
        - Sorts ``audits`` descending by ``(ai_voice_fit_score + automation_gap_score)``.
        """
        if not isinstance(urls, list) or len(urls) < 1:
            raise ValueError("urls must contain at least 1 URL.")
        if len(urls) > max_urls:
            raise ValueError(f"urls cannot exceed {max_urls} items per batch (received {len(urls)}).")

        semaphore = asyncio.Semaphore(max(1, max_concurrency))
        unique_targets: list[tuple[str, str]] = []
        seen_normalized: set[str] = set()
        failed: list[dict[str, str]] = []

        for raw_url in urls:
            try:
                norm = normalize_url(raw_url)
            except UnsafeUrlError as exc:
                failed.append(
                    {
                        "input_url": str(raw_url),
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    }
                )
                continue

            if norm in seen_normalized:
                continue
            seen_normalized.add(norm)
            unique_targets.append((raw_url, norm))

        audits: list[SmbWebsiteAudit] = []

        async def _worker(raw_url: str, norm_url: str) -> None:
            async with semaphore:
                try:
                    audit = await self.audit_website(
                        url=norm_url,
                        industry=industry,
                        inspect_contact_page=inspect_contact_page,
                    )
                    # Preserve the original submitted input_url on the audit record
                    if audit.input_url != raw_url:
                        audit = audit.model_copy(update={"input_url": raw_url})
                    audits.append(audit)
                except (UnsafeUrlError, WebsiteFetchError) as exc:
                    failed.append(
                        {
                            "input_url": raw_url,
                            "normalized_url": norm_url,
                            "error_type": type(exc).__name__,
                            "error": str(exc),
                        }
                    )

        await asyncio.gather(*(_worker(raw, norm) for raw, norm in unique_targets))

        audits.sort(
            key=lambda a: (
                a.scores.ai_voice_fit_score + a.scores.automation_gap_score,
                a.scores.ai_voice_fit_score,
                a.scores.automation_gap_score,
            ),
            reverse=True,
        )

        tier_counts = {"hot": 0, "warm": 0, "low": 0}
        for audit in audits:
            tier_counts[audit.scores.overall_priority_tier] += 1

        return {
            "total_submitted": len(urls),
            "total_unique": len(unique_targets) + sum(1 for f in failed if "normalized_url" not in f),
            "succeeded_count": len(audits),
            "failed_count": len(failed),
            "tier_counts": tier_counts,
            "audits": [audit.model_dump() for audit in audits],
            "failed": failed,
        }

    async def extract_contacts(
        self,
        url: str,
        inspect_contact_page: bool = True,
    ) -> ContactExtractionResult:
        """Extract public business emails, phones, contact form status, and social profiles."""
        pages = await self._fetcher.fetch_site_pages(
            url, inspect_contact_page=inspect_contact_page
        )
        return extract_contacts_from_pages(
            input_url=url,
            normalized_url=pages[0].url,
            pages=pages,
        )

    async def generate_pitch_brief(
        self,
        url: str,
        business_name: str | None = None,
        industry: str | None = None,
        inspect_contact_page: bool = True,
    ) -> AgencyPitchBrief:
        """Audit an SMB website and generate a strictly factual agency outreach brief."""
        audit = await self.audit_website(
            url=url,
            business_name=business_name,
            industry=industry,
            inspect_contact_page=inspect_contact_page,
        )
        return build_pitch_brief(audit, industry=industry)
