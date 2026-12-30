"""Two-Tier Coupon Discovery & Verification Engine.

Tier 1: Native On-Page Coupons (High Confidence, Zero Checkout Interaction).
Tier 2: External Discovery + Live Cart Validation (Playwright with Mandatory Safety Guardrails).
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Optional

from coupons.calculator import apply_coupons_to_offer
from coupons.cart_verifier import (
    AUTH_CART_STORES,
    GUEST_CART_STORES,
    get_session_status,
    has_saved_session,
    verify_authenticated_cart,
    verify_guest_cart_for_store,
    verify_kabum_guest_cart,
)
from coupons.external_discovery import fetch_external_coupons, filter_candidates_for_offer
from coupons.native_extractor import extract_native_coupons
from models import CouponInfo, CouponVerificationTier, ProductOffer, ProductSpec, StoreName

if TYPE_CHECKING:
    from scrapers.base import BaseScraper

logger = logging.getLogger("bot_promocoes.coupons.engine")


class CouponEngine:
    """Coordinates Tier 1 native extraction and Tier 2 live cart verification."""

    def __init__(self, scrapers: dict[StoreName, BaseScraper]) -> None:
        self.scrapers = scrapers

    async def enrich_offers(
        self,
        offers: list[ProductOffer],
        spec: Optional[ProductSpec] = None,
        *,
        enable_deep_cart_verification: bool = False,
        max_detail_fetches: int = 4,
        max_cart_checks_per_store: int = 1,
    ) -> dict[str, Any]:
        """Run Two-Tier coupon verification on `offers` in-place and return a summary dict."""
        if not offers:
            return {
                "dry_run_safe_mode": True,
                "deep_cart_verification_enabled": enable_deep_cart_verification,
                "verified_count": 0,
                "native_count": 0,
                "cart_verified_count": 0,
                "unverified_candidates_count": 0,
                "sessions": get_session_status(),
            }

        # Ensure every offer starts with baseline final_verified_price populated
        for offer in offers:
            existing = [offer.verified_coupon] if offer.verified_coupon else []
            apply_coupons_to_offer(offer, existing)

        # ------------------------------------------------------------------
        # TIER 1: Native On-Page Coupons (product page inspection for top offers)
        # ------------------------------------------------------------------
        # Pick top offers (cheapest per store) that don't already have a native card coupon
        detail_targets: list[ProductOffer] = []
        seen_stores: dict[StoreName, int] = {}
        for offer in offers:
            if len(detail_targets) >= max_detail_fetches:
                break
            if offer.verified_coupon is not None:
                continue
            if seen_stores.get(offer.store, 0) >= 2:
                continue
            seen_stores[offer.store] = seen_stores.get(offer.store, 0) + 1
            detail_targets.append(offer)

        if detail_targets:
            await asyncio.gather(
                *(self._enrich_tier1_product_page(o) for o in detail_targets),
                return_exceptions=True,
            )

        # ------------------------------------------------------------------
        # TIER 2: External Discovery + Optional Live Cart Validation
        # ------------------------------------------------------------------
        active_stores = list({o.store for o in offers})
        ext_results = await asyncio.gather(
            *(fetch_external_coupons(st) for st in active_stores),
            return_exceptions=True,
        )
        external_by_store: dict[StoreName, list[CouponInfo]] = {}
        for st, res in zip(active_stores, ext_results):
            external_by_store[st] = res if isinstance(res, list) else []

        cart_checked_per_store: dict[StoreName, int] = {}
        for offer in offers:
            raw_candidates = external_by_store.get(offer.store, [])
            filtered_candidates = filter_candidates_for_offer(raw_candidates, offer, spec)
            if not filtered_candidates:
                continue

            store_checks = cart_checked_per_store.get(offer.store, 0)
            can_deep_verify = (
                enable_deep_cart_verification
                and store_checks < max_cart_checks_per_store
            )

            if can_deep_verify and offer.store in GUEST_CART_STORES:
                cart_checked_per_store[offer.store] = store_checks + 1
                if offer.store == StoreName.KABUM:
                    cart_res = await verify_kabum_guest_cart(offer, filtered_candidates)
                else:
                    cart_res = await verify_guest_cart_for_store(offer.store, offer, filtered_candidates)
                verified_pool = ([offer.verified_coupon] if offer.verified_coupon else []) + cart_res.verified_coupons
                # Discard failed/expired codes completely — only attach verified ones
                apply_coupons_to_offer(offer, verified_pool, unverified_candidates=[])

            elif can_deep_verify and offer.store in AUTH_CART_STORES:
                if has_saved_session(offer.store):
                    cart_checked_per_store[offer.store] = store_checks + 1
                    cart_res = await verify_authenticated_cart(offer.store, offer, filtered_candidates)
                    verified_pool = ([offer.verified_coupon] if offer.verified_coupon else []) + cart_res.verified_coupons
                    apply_coupons_to_offer(offer, verified_pool, unverified_candidates=[])
                else:
                    # Login required and no saved session exists:
                    # Show ONLY inside collapsed "Unverified — Test at Checkout" tag without altering Final Verified Price
                    verified_pool = [offer.verified_coupon] if offer.verified_coupon else []
                    apply_coupons_to_offer(offer, verified_pool, unverified_candidates=filtered_candidates)
            else:
                # Deep cart verification disabled (or beyond per-store check budget):
                # For login-gated stores without session, surface unverified checkout hints safely
                if offer.store in AUTH_CART_STORES and not has_saved_session(offer.store):
                    verified_pool = [offer.verified_coupon] if offer.verified_coupon else []
                    apply_coupons_to_offer(offer, verified_pool, unverified_candidates=filtered_candidates)

        native_count = sum(
            1 for o in offers
            if o.verified_coupon and o.verified_coupon.verification_tier == CouponVerificationTier.NATIVE_ON_PAGE
        )
        cart_verified_count = sum(
            1 for o in offers
            if o.verified_coupon and o.verified_coupon.verification_tier == CouponVerificationTier.VERIFIED_IN_CART
        )
        unverified_count = sum(1 for o in offers if o.unverified_coupons)

        return {
            "dry_run_safe_mode": True,
            "deep_cart_verification_enabled": enable_deep_cart_verification,
            "verified_count": native_count + cart_verified_count,
            "native_count": native_count,
            "cart_verified_count": cart_verified_count,
            "unverified_candidates_count": unverified_count,
            "sessions": get_session_status(),
        }

    async def _enrich_tier1_product_page(self, offer: ProductOffer) -> None:
        scraper = self.scrapers.get(offer.store)
        if not scraper:
            return
        try:
            html, _err = await asyncio.wait_for(scraper.fetch_product_page(offer.url), timeout=10.0)
            if not html:
                return
            native_coupons = extract_native_coupons(offer.store, html)
            if native_coupons:
                existing = [offer.verified_coupon] if offer.verified_coupon else []
                apply_coupons_to_offer(offer, existing + native_coupons, offer.unverified_coupons)
        except Exception as exc:
            logger.debug("[coupons] Tier 1 detail fetch skipped for %s: %s", offer.url, type(exc).__name__)
