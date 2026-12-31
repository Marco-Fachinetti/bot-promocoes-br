"""Optional Fallback Search API (Google Shopping Brazil via SerpAPI).

Activated ONLY when `SERPAPI_KEY` is configured in the environment or `.env` file.
Every fallback result is strictly validated against the official Brazilian store domain
whitelist (`utils.url_sanitizer.sanitize_url` + `detect_store_from_url`).
"""
from __future__ import annotations

import hashlib
import logging
import os
import sys
from pathlib import Path
from typing import Any, Optional

import httpx

from models import ProductOffer, SellerTier, StoreName
from utils.brl_parser import parse_brl_amount, parse_price_info
from utils.url_sanitizer import detect_store_from_url, sanitize_url

logger = logging.getLogger("bot_promocoes.scrapers.fallback_search")

_SERPAPI_ENDPOINT = "https://serpapi.com/search.json"
_PROJECT_ROOT = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent.parent
)

_STORE_DISPLAY_NAMES: dict[StoreName, str] = {
    StoreName.MERCADO_LIVRE: "Mercado Livre",
    StoreName.AMAZON: "Amazon BR",
    StoreName.KABUM: "KaBuM!",
    StoreName.PICHAU: "Pichau",
    StoreName.TERABYTESHOP: "TerabyteShop",
    StoreName.MAGALU: "Magazine Luiza",
    StoreName.CARREFOUR: "Carrefour",
    StoreName.FASTSHOP: "Fast Shop",
    StoreName.CASASBAHIA: "Casas Bahia",
    StoreName.PONTOFRIO: "Ponto Frio",
    StoreName.SHOPEE: "Shopee BR",
    StoreName.ALIEXPRESS: "AliExpress",
}

_OFFICIAL_1P_STORES: frozenset[StoreName] = frozenset({
    StoreName.KABUM,
    StoreName.PICHAU,
    StoreName.TERABYTESHOP,
    StoreName.FASTSHOP,
})


def load_dotenv_key(key: str, *, env_path: Optional[Path] = None) -> Optional[str]:
    """Read an environment variable, falling back to the local `.env` file if unset."""
    val = os.environ.get(key)
    if val is not None and val.strip():
        return val.strip()

    path = env_path or (_PROJECT_ROOT / ".env")
    if not path.exists() or not path.is_file():
        return None

    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                cleaned = v.strip().strip('"').strip("'").strip()
                return cleaned or None
    except Exception as exc:
        logger.debug("[fallback] Failed reading .env: %s", exc)
    return None


class SerpAPIFallbackClient:
    """Queries Google Shopping Brazil via SerpAPI and strictly filters by official store whitelist."""

    def __init__(self, api_key: Optional[str] = None) -> None:
        self._explicit_key = api_key

    @property
    def api_key(self) -> Optional[str]:
        if self._explicit_key is not None:
            return self._explicit_key.strip() or None
        return load_dotenv_key("SERPAPI_KEY")

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def parse_shopping_results(
        self,
        payload: dict[str, Any],
        target_stores: set[StoreName],
        *,
        limit_per_store: int = 10,
    ) -> dict[StoreName, list[ProductOffer]]:
        """Parse SerpAPI `shopping_results` strictly against the official BR domain whitelist."""
        grouped: dict[StoreName, list[ProductOffer]] = {st: [] for st in target_stores}
        seen_urls: set[str] = set()

        items = payload.get("shopping_results") or []
        if not isinstance(items, list):
            return grouped

        for item in items:
            if not isinstance(item, dict):
                continue

            # Candidate direct store link (never accept unverified third-party domains)
            raw_link = item.get("product_link") or item.get("link") or ""
            clean_url = sanitize_url(raw_link)
            if not clean_url or clean_url in seen_urls:
                continue

            store = detect_store_from_url(clean_url)
            if store is None or store not in target_stores:
                continue
            if len(grouped[store]) >= limit_per_store:
                continue

            title = str(item.get("title") or "").strip()
            if not title or len(title) < 4:
                continue

            extracted_price = parse_brl_amount(item.get("extracted_price") or item.get("price"))
            old_price = parse_brl_amount(item.get("extracted_old_price") or item.get("old_price"))
            if not extracted_price:
                continue

            price_info = parse_price_info(
                str(item.get("price") or ""),
                regular_price=extracted_price,
                original_price=old_price,
            )

            source_label = str(item.get("source") or _STORE_DISPLAY_NAMES.get(store, store.value)).strip()
            is_1p = store in _OFFICIAL_1P_STORES or source_label.lower() in (
                "amazon.com.br",
                "amazon",
                "magazine luiza",
                "magalu",
                "casas bahia",
                "ponto frio",
                "ponto",
                "carrefour",
            )
            seller_tier = SellerTier.OFFICIAL_1P if is_1p else SellerTier.VERIFIED_3P

            rating = None
            if item.get("rating") is not None:
                try:
                    rating = float(item["rating"])
                except (ValueError, TypeError):
                    pass

            reviews = None
            if item.get("reviews") is not None:
                try:
                    reviews = int(item["reviews"])
                except (ValueError, TypeError):
                    pass

            seen_urls.add(clean_url)
            offer = ProductOffer(
                id=f"{store.value}_serp_{hashlib.md5(clean_url.encode('utf-8')).hexdigest()[:10]}",
                title=title,
                store=store,
                store_display_name=_STORE_DISPLAY_NAMES.get(store, store.value),
                url=clean_url,
                image_url=item.get("thumbnail"),
                price=price_info,
                seller_name=source_label,
                seller_tier=seller_tier,
                seller_badge=f"{source_label} (via Google Shopping BR)",
                in_stock=True,
                rating=rating,
                review_count=reviews,
            )
            grouped[store].append(offer)

        return grouped

    async def search_google_shopping_br(
        self,
        query: str,
        target_stores: set[StoreName],
        *,
        limit_per_store: int = 10,
        timeout: float = 12.0,
    ) -> tuple[dict[StoreName, list[ProductOffer]], Optional[str]]:
        """Execute a Google Shopping Brazil search via SerpAPI for fallback stores."""
        key = self.api_key
        if not key or not target_stores:
            return {st: [] for st in target_stores}, None

        params = {
            "engine": "google_shopping",
            "q": query.strip(),
            "gl": "br",
            "hl": "pt",
            "location": "Brazil",
            "api_key": key,
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout), follow_redirects=True) as client:
                resp = await client.get(_SERPAPI_ENDPOINT, params=params)
                if resp.status_code != 200:
                    return {st: [] for st in target_stores}, f"SerpAPI HTTP {resp.status_code}"
                payload = resp.json()
                if "error" in payload:
                    return {st: [] for st in target_stores}, f"SerpAPI error: {payload['error']}"
                grouped = self.parse_shopping_results(
                    payload,
                    target_stores,
                    limit_per_store=limit_per_store,
                )
                return grouped, None
        except Exception as exc:
            logger.warning("[fallback] SerpAPI request failed: %s", exc)
            return {st: [] for st in target_stores}, f"SerpAPI failed: {type(exc).__name__}"
