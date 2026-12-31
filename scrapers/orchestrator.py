from __future__ import annotations

import asyncio
import time
from typing import Optional

from coupons.engine import CouponEngine
from models import (
    ProductOffer,
    ProductSpec,
    SearchRequest,
    SearchResponse,
    SimilarSearchRequest,
    StoreName,
    StoreStatus,
)
from scrapers.aliexpress import AliExpressScraper
from scrapers.amazon import AmazonScraper
from scrapers.base import BaseScraper
from scrapers.carrefour import CarrefourScraper
from scrapers.fallback_search import SerpAPIFallbackClient
from scrapers.kabum import KabumScraper
from scrapers.magalu import MagazineLuizaScraper
from scrapers.mercadolivre import MercadoLivreScraper
from scrapers.pichau import PichauScraper
from scrapers.secondary_stores import (
    CasasBahiaScraper,
    FallbackOnlyScraper,
    FastShopScraper,
    PontoFrioScraper,
    ShopeeScraper,
)
from scrapers.terabyteshop import TerabyteShopScraper
from similarity.alternative_finder import build_similar_query, rank_similar_offers
from similarity.spec_extractor import (
    detect_brand,
    extract_spec_from_html,
    extract_spec_from_text,
)
from utils.anti_noise import exact_match_sort_key, filter_offers
from utils.url_sanitizer import ALLOWED_DOMAINS, detect_store_from_url, looks_like_url, sanitize_url


_STORE_METADATA: dict[StoreName, dict[str, object]] = {
    StoreName.MERCADO_LIVRE: {"domain": "mercadolivre.com.br", "tier": "core", "guest_cart": False, "auth_cart": True, "default_enabled": True},
    StoreName.AMAZON: {"domain": "amazon.com.br", "tier": "core", "guest_cart": False, "auth_cart": True, "default_enabled": True},
    StoreName.KABUM: {"domain": "kabum.com.br", "tier": "core", "guest_cart": True, "auth_cart": False, "default_enabled": True},
    StoreName.PICHAU: {"domain": "pichau.com.br", "tier": "priority", "guest_cart": True, "auth_cart": False, "default_enabled": True},
    StoreName.TERABYTESHOP: {"domain": "terabyteshop.com.br", "tier": "priority", "guest_cart": True, "auth_cart": False, "default_enabled": True},
    StoreName.MAGALU: {"domain": "magazineluiza.com.br", "tier": "priority", "guest_cart": True, "auth_cart": False, "default_enabled": True},
    StoreName.CARREFOUR: {"domain": "carrefour.com.br", "tier": "secondary", "guest_cart": False, "auth_cart": False, "default_enabled": True},
    StoreName.FASTSHOP: {"domain": "fastshop.com.br", "tier": "secondary", "guest_cart": False, "auth_cart": False, "default_enabled": False},
    StoreName.CASASBAHIA: {"domain": "casasbahia.com.br", "tier": "secondary", "guest_cart": False, "auth_cart": False, "default_enabled": False},
    StoreName.PONTOFRIO: {"domain": "pontofrio.com.br", "tier": "secondary", "guest_cart": False, "auth_cart": False, "default_enabled": False},
    StoreName.SHOPEE: {"domain": "shopee.com.br", "tier": "secondary", "guest_cart": False, "auth_cart": True, "default_enabled": False},
    StoreName.ALIEXPRESS: {"domain": "pt.aliexpress.com", "tier": "priority", "guest_cart": False, "auth_cart": False, "default_enabled": True},
}


def _classify_warning_status(warning: Optional[str], is_fallback_only: bool = False) -> str:
    if not warning:
        return "success"
    low = warning.lower()
    if "timed out" in low or "timeout" in low:
        return "timeout"
    if "captcha" in low or "403" in low or "waf" in low or "blocked" in low or is_fallback_only:
        return "captcha"
    return "error"


class SearchOrchestrator:
    """Coordinates concurrent scraping, URL spec extraction, filtering, fallback search, and similar-product search."""

    def __init__(self, fallback_client: Optional[SerpAPIFallbackClient] = None) -> None:
        self.scrapers: dict[StoreName, BaseScraper] = {
            StoreName.MERCADO_LIVRE: MercadoLivreScraper(),
            StoreName.AMAZON: AmazonScraper(),
            StoreName.KABUM: KabumScraper(),
            StoreName.PICHAU: PichauScraper(),
            StoreName.TERABYTESHOP: TerabyteShopScraper(),
            StoreName.MAGALU: MagazineLuizaScraper(),
            StoreName.CARREFOUR: CarrefourScraper(),
            StoreName.FASTSHOP: FastShopScraper(),
            StoreName.CASASBAHIA: CasasBahiaScraper(),
            StoreName.PONTOFRIO: PontoFrioScraper(),
            StoreName.SHOPEE: ShopeeScraper(),
            StoreName.ALIEXPRESS: AliExpressScraper(),
        }
        self.coupon_engine = CouponEngine(self.scrapers)
        self.fallback_client = fallback_client or SerpAPIFallbackClient()

    def get_store_registry(self) -> list[dict[str, object]]:
        """Return metadata for all registered scrapers for dynamic UI rendering."""
        from coupons.cart_verifier import has_saved_session

        serpapi_enabled = self.fallback_client.is_configured()
        registry: list[dict[str, object]] = []
        for store, scraper in self.scrapers.items():
            meta = _STORE_METADATA.get(store, {})
            is_fb_only = isinstance(scraper, FallbackOnlyScraper)
            if store == StoreName.SHOPEE and has_saved_session(StoreName.SHOPEE):
                is_fb_only = False
            registry.append({
                "id": store.value,
                "display_name": scraper.store_display_name,
                "domain": meta.get("domain", ""),
                "tier": meta.get("tier", "secondary"),
                "mode": "fallback_only" if is_fb_only else "native",
                "default_enabled": bool(meta.get("default_enabled", False))
                or (store == StoreName.SHOPEE and has_saved_session(StoreName.SHOPEE))
                or (is_fb_only and serpapi_enabled),
                "supports_guest_cart_coupons": bool(meta.get("guest_cart", False)),
                "supports_auth_cart_coupons": bool(meta.get("auth_cart", False)),
            })
        return registry

    async def resolve_input_spec(
        self,
        raw_input: str,
        *,
        reference_price: Optional[float] = None,
        reference_brand: Optional[str] = None,
    ) -> ProductSpec:
        """Accept either a product name/keywords OR a whitelisted direct product URL."""
        cleaned = raw_input.strip()
        if looks_like_url(cleaned):
            safe_url = sanitize_url(cleaned)
            if not safe_url:
                allowed_list = ", ".join(sorted(ALLOWED_DOMAINS.keys()))
                raise ValueError(
                    f"URL rejected: only official HTTPS links from whitelisted Brazilian stores "
                    f"({allowed_list}) are allowed."
                )
            store = detect_store_from_url(safe_url)
            scraper = self.scrapers.get(store) if store else None
            if scraper:
                html, _err = await scraper.fetch_product_page(safe_url)
                if html:
                    spec = extract_spec_from_html(html, safe_url)
                    if reference_price and not spec.reference_price:
                        spec.reference_price = reference_price
                    if reference_brand and not spec.brand:
                        spec.brand = reference_brand
                    return spec

            # Fallback: extract hints from URL slug if page fetch was blocked
            slug_text = safe_url.split("/")[-1].replace("-", " ").replace("_", " ")
            return extract_spec_from_text(
                slug_text or safe_url,
                reference_price=reference_price,
                source_url=safe_url,
                explicit_brand=reference_brand,
            )

        return extract_spec_from_text(
            cleaned,
            reference_price=reference_price,
            explicit_brand=reference_brand,
        )

    async def _run_store(
        self,
        store: StoreName,
        query: str,
        limit: int,
    ) -> tuple[list[ProductOffer], StoreStatus]:
        scraper = self.scrapers[store]
        t0 = time.perf_counter()
        try:
            offers, warning = await asyncio.wait_for(
                scraper.search(query, limit=limit),
                timeout=28.0,
            )
            elapsed = int((time.perf_counter() - t0) * 1000)
            is_fb_only = isinstance(scraper, FallbackOnlyScraper)
            status = StoreStatus(
                store=store,
                store_display_name=scraper.store_display_name,
                ok=warning is None,
                count=len(offers),
                warning=warning,
                elapsed_ms=elapsed,
                status_type=_classify_warning_status(warning, is_fallback_only=is_fb_only),
                via_fallback=False,
            )
            return offers, status
        except asyncio.TimeoutError:
            elapsed = int((time.perf_counter() - t0) * 1000)
            return [], StoreStatus(
                store=store,
                store_display_name=scraper.store_display_name,
                ok=False,
                count=0,
                warning=f"{scraper.store_display_name} timed out",
                elapsed_ms=elapsed,
                status_type="timeout",
                via_fallback=False,
            )
        except Exception as exc:
            elapsed = int((time.perf_counter() - t0) * 1000)
            return [], StoreStatus(
                store=store,
                store_display_name=scraper.store_display_name,
                ok=False,
                count=0,
                warning=f"{scraper.store_display_name} failed: {type(exc).__name__}",
                elapsed_ms=elapsed,
                status_type="error",
                via_fallback=False,
            )

    async def _run_stores_with_fallback(
        self,
        stores: list[StoreName],
        query: str,
        limit_per_store: int,
    ) -> tuple[list[ProductOffer], list[StoreStatus]]:
        tasks = [
            self._run_store(store, query, limit_per_store)
            for store in stores
            if store in self.scrapers
        ]
        results = await asyncio.gather(*tasks)

        all_offers: list[ProductOffer] = []
        statuses: list[StoreStatus] = []
        fallback_candidates: dict[StoreName, StoreStatus] = {}

        for offers, status in results:
            all_offers.extend(offers)
            statuses.append(status)
            if not status.ok and status.status_type in ("captcha", "timeout"):
                fallback_candidates[status.store] = status

        if fallback_candidates and self.fallback_client.is_configured():
            t0 = time.perf_counter()
            fb_grouped, fb_err = await self.fallback_client.search_google_shopping_br(
                query,
                set(fallback_candidates.keys()),
                limit_per_store=limit_per_store,
            )
            fb_elapsed = int((time.perf_counter() - t0) * 1000)
            for st, st_status in fallback_candidates.items():
                fb_offers = fb_grouped.get(st, [])
                if fb_offers:
                    all_offers.extend(fb_offers)
                    st_status.ok = True
                    st_status.count = len(fb_offers)
                    st_status.via_fallback = True
                    st_status.status_type = "fallback"
                    st_status.elapsed_ms += fb_elapsed
                    st_status.warning = "Loaded via Google Shopping BR fallback"
                elif fb_err:
                    st_status.warning = f"{st_status.warning} (Fallback: {fb_err})"

        return all_offers, statuses

    def _enrich_and_dedupe(self, offers: list[ProductOffer]) -> list[ProductOffer]:
        deduped: list[ProductOffer] = []
        seen: set[str] = set()
        for offer in offers:
            safe = sanitize_url(offer.url)
            if not safe or safe in seen:
                continue
            offer.url = safe
            seen.add(safe)
            if not offer.brand:
                offer.brand = detect_brand(offer.title)
            if not offer.extracted_specs:
                sp = extract_spec_from_text(offer.title)
                offer.extracted_specs = sp.spec_tokens[:4]
            deduped.append(offer)
        return deduped

    async def search_exact(self, req: SearchRequest) -> SearchResponse:
        spec = await self.resolve_input_spec(req.query)
        search_query = spec.normalized_title if spec.source_url else req.query.strip()
        similar_query = build_similar_query(spec)

        all_offers, statuses = await self._run_stores_with_fallback(
            req.stores, search_query, req.limit_per_store
        )

        all_offers = self._enrich_and_dedupe(all_offers)
        filtered_offers, filtered_out = filter_offers(
            all_offers,
            search_query,
            max_price=req.max_price,
            official_only=req.official_only,
            reference_price=spec.reference_price,
            enforce_keyword_relevance=not bool(spec.source_url),
        )

        # Initial sort: prioritize full keyword matches first, then lowest effective price
        filtered_offers.sort(
            key=lambda o: exact_match_sort_key(o, search_query)
            if not spec.source_url
            else (0, 0, 0.0, o.price.effective_price if o.price.effective_price is not None else 999999.0)
        )

        # Phase 2: Two-Tier Coupon Discovery & Verification Engine
        coupon_summary = await self.coupon_engine.enrich_offers(
            filtered_offers,
            spec,
            enable_deep_cart_verification=req.enable_deep_cart_verification,
        )

        if req.working_coupons_only:
            filtered_offers = [o for o in filtered_offers if o.verified_coupon is not None]

        # Final sort: full keyword matches strictly first, then Lowest Final Verified Price within each tier
        filtered_offers.sort(
            key=lambda o: exact_match_sort_key(o, search_query)
            if not spec.source_url
            else (0, 0, 0.0, o.effective_final_price if o.effective_final_price is not None else 999999.0)
        )

        # If reference price wasn't known, set it to the lowest Final Verified Price
        if spec.reference_price is None and filtered_offers:
            spec.reference_price = filtered_offers[0].effective_final_price

        return SearchResponse(
            query=search_query,
            extracted_spec=spec,
            generated_similar_query=similar_query,
            offers=filtered_offers,
            filtered_out_count=filtered_out,
            store_statuses=statuses,
            dry_run_safe_mode=True,
            deep_cart_verification_enabled=req.enable_deep_cart_verification,
            coupon_summary=coupon_summary,
        )

    async def search_similar(self, req: SimilarSearchRequest) -> SearchResponse:
        spec = await self.resolve_input_spec(
            req.query,
            reference_price=req.reference_price,
            reference_brand=req.reference_brand,
        )
        similar_query = build_similar_query(spec)

        all_offers, statuses = await self._run_stores_with_fallback(
            req.stores, similar_query, req.limit_per_store
        )

        all_offers = self._enrich_and_dedupe(all_offers)
        filtered_offers, filtered_out = filter_offers(
            all_offers,
            similar_query,
            max_price=req.max_price,
            official_only=req.official_only,
            reference_price=spec.reference_price,
        )

        # Phase 2: Run coupon engine on similar alternative-brand offers BEFORE final ranking & savings
        filtered_offers.sort(
            key=lambda o: o.price.effective_price if o.price.effective_price is not None else 999999.0
        )
        coupon_summary = await self.coupon_engine.enrich_offers(
            filtered_offers,
            spec,
            enable_deep_cart_verification=req.enable_deep_cart_verification,
        )

        if req.working_coupons_only:
            filtered_offers = [o for o in filtered_offers if o.verified_coupon is not None]

        # Re-rank and recalculate savings vs original using Final Verified Prices
        ranked_offers = rank_similar_offers(
            filtered_offers,
            spec,
            similar_query,
            include_same_brand=req.include_same_brand,
        )

        return SearchResponse(
            query=similar_query,
            extracted_spec=spec,
            generated_similar_query=similar_query,
            offers=ranked_offers,
            filtered_out_count=filtered_out,
            store_statuses=statuses,
            dry_run_safe_mode=True,
            deep_cart_verification_enabled=req.enable_deep_cart_verification,
            coupon_summary=coupon_summary,
        )
