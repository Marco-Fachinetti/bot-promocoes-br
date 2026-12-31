from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, Optional
from urllib.parse import quote_plus

from bs4 import BeautifulSoup

from coupons.calculator import apply_coupons_to_offer
from coupons.native_extractor import extract_native_coupons
from models import ProductOffer, SellerTier, StoreName
from scrapers.base import BaseScraper, BrowserManager
from utils.anti_noise import is_out_of_stock
from utils.brl_parser import parse_brl_amount, parse_price_info
from utils.url_sanitizer import sanitize_url

logger = logging.getLogger("bot_promocoes.scrapers.magalu")

_MAGALU_SEARCH_URL = "https://www.magazineluiza.com.br/busca/{q}/"

_MAGALU_1P_NAMES = frozenset({
    "magalu",
    "magazine luiza",
    "magazineluiza",
    "magazine luiza s/a",
})


def _make_offer_id(url: str) -> str:
    m = re.search(r"/p/([a-z0-9]+)/", url, re.IGNORECASE)
    if m:
        return f"magalu_{m.group(1)}"
    return f"magalu_{hashlib.md5(url.encode('utf-8')).hexdigest()[:10]}"


def _classify_magalu_seller(seller_name: Optional[str]) -> tuple[str, SellerTier, str]:
    raw = (seller_name or "").strip()
    if not raw or raw.lower() in _MAGALU_1P_NAMES:
        return "Magalu", SellerTier.OFFICIAL_1P, "Vendido e entregue por Magalu"
    return raw, SellerTier.VERIFIED_3P, f"Marketplace ({raw})"


class MagazineLuizaScraper(BaseScraper):
    store = StoreName.MAGALU
    store_display_name = "Magazine Luiza"

    async def search(self, query: str, limit: int = 15) -> tuple[list[ProductOffer], Optional[str]]:
        url = _MAGALU_SEARCH_URL.format(q=quote_plus(query.strip()))

        # Attempt 1: httpx (fast check; Magalu often enforces WAF/HTTP 403)
        httpx_err: Optional[str] = None
        try:
            async with self.create_http_client() as client:
                resp = await client.get(url)
                if resp.status_code == 200 and not self.is_blocked_or_captcha(resp.text, resp.status_code):
                    offers = self._parse_next_data(resp.text, limit) or self._parse_html_cards(resp.text, limit)
                    if offers:
                        return offers, None
                    httpx_err = "No products in Magazine Luiza response"
                else:
                    httpx_err = f"CAPTCHA/WAF block (HTTP {resp.status_code})"
        except Exception as exc:
            httpx_err = f"httpx error: {type(exc).__name__}"

        # Attempt 2 (capped): Playwright fallback — use saved session if available, else anonymous
        from coupons.cart_verifier import get_session_dir, has_saved_session

        if has_saved_session(self.store):
            html, pw_err = await BrowserManager.fetch_html_with_session(
                get_session_dir(self.store),
                url,
                wait_selector="[data-testid='product-card-container'], main a[href*='/p/']",
                timeout_ms=18000,
            )
        else:
            html, pw_err = await BrowserManager.fetch_html(
                url,
                wait_selector="[data-testid='product-card-container'], main a[href*='/p/']",
                timeout_ms=15000,
            )
        if pw_err or not html:
            return [], f"CAPTCHA/WAF skipped ({pw_err or httpx_err})"

        offers = self._parse_next_data(html, limit) or self._parse_html_cards(html, limit)
        if not offers:
            return [], f"Magazine Luiza returned no parseable offers ({httpx_err or 'empty'})"
        return offers, None

    def _parse_next_data(self, html: str, limit: int) -> list[ProductOffer]:
        soup = BeautifulSoup(html, "lxml")
        script = soup.find("script", id="__NEXT_DATA__")
        if not script or not script.string:
            return []
        try:
            payload = json.loads(script.string)
        except json.JSONDecodeError:
            return []

        products = self._extract_products_from_json(payload)
        offers: list[ProductOffer] = []
        seen_urls: set[str] = set()

        for prod in products:
            if len(offers) >= limit:
                break
            if not isinstance(prod, dict):
                continue
            if prod.get("available") is False:
                continue

            title = str(prod.get("title") or prod.get("name") or "").strip()
            path = str(prod.get("path") or prod.get("url") or "").strip()
            if not title or not path:
                continue
            raw_url = path if path.startswith("http") else f"https://www.magazineluiza.com.br/{path.lstrip('/')}"
            clean_url = sanitize_url(raw_url)
            if not clean_url or clean_url in seen_urls:
                continue

            price_obj = prod.get("price") if isinstance(prod.get("price"), dict) else {}
            pix_val = parse_brl_amount(
                price_obj.get("bestPrice")
                or price_obj.get("pixPrice")
                or prod.get("bestPrice")
            )
            reg_val = parse_brl_amount(
                price_obj.get("price")
                or price_obj.get("normalPrice")
                or (prod.get("price") if not isinstance(prod.get("price"), dict) else None)
            )
            orig_val = parse_brl_amount(
                price_obj.get("listPrice") or prod.get("listPrice")
            )

            inst_count: Optional[int] = None
            inst_val: Optional[float] = None
            interest_free = False
            inst = prod.get("installment") or price_obj.get("installment")
            if isinstance(inst, dict):
                inst_count = inst.get("quantity") or inst.get("count")
                inst_val = parse_brl_amount(inst.get("amount") or inst.get("value"))
                interest_free = bool(inst.get("interestFree", True))

            price_info = parse_price_info(
                pix_price=pix_val,
                regular_price=reg_val,
                original_price=orig_val,
                installment_count=inst_count,
                installment_value=inst_val,
                interest_free=interest_free,
            )
            if price_info.effective_price is None:
                continue

            seller_raw = None
            seller_obj = prod.get("seller")
            if isinstance(seller_obj, dict):
                seller_raw = seller_obj.get("description") or seller_obj.get("name") or seller_obj.get("id")
            elif isinstance(seller_obj, str):
                seller_raw = seller_obj
            elif prod.get("sellerName"):
                seller_raw = str(prod.get("sellerName"))

            seller_name, seller_tier, seller_badge = _classify_magalu_seller(seller_raw)

            img_url = prod.get("image") or prod.get("imageUrl")
            if isinstance(img_url, str) and "{w}" in img_url:
                img_url = img_url.replace("{w}", "400").replace("{h}", "400")

            rating = None
            if prod.get("rating") is not None:
                try:
                    rating = float(
                        prod["rating"].get("score")
                        if isinstance(prod["rating"], dict)
                        else prod["rating"]
                    )
                except (ValueError, TypeError):
                    pass

            seen_urls.add(clean_url)
            offer = ProductOffer(
                id=_make_offer_id(clean_url),
                title=title,
                store=self.store,
                store_display_name=self.store_display_name,
                url=clean_url,
                image_url=str(img_url) if img_url else None,
                price=price_info,
                seller_name=seller_name,
                seller_tier=seller_tier,
                seller_badge=seller_badge,
                in_stock=True,
                rating=rating,
            )
            offers.append(offer)

        return offers

    def _extract_products_from_json(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        def _find_list(obj: Any, depth: int = 0) -> list[dict[str, Any]]:
            if depth > 7:
                return []
            if isinstance(obj, list) and obj and isinstance(obj[0], dict):
                sample = obj[0]
                if ("title" in sample or "name" in sample) and ("price" in sample or "bestPrice" in sample):
                    return obj
            if isinstance(obj, dict):
                for val in obj.values():
                    found = _find_list(val, depth + 1)
                    if found:
                        return found
            return []

        return _find_list(payload.get("props", {}))

    def _parse_html_cards(self, html: str, limit: int) -> list[ProductOffer]:
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select("[data-testid='product-card-container'], li a[href*='/p/']")
        offers: list[ProductOffer] = []
        seen_urls: set[str] = set()

        for card in cards:
            if len(offers) >= limit:
                break

            card_text = re.sub(r"\s+", " ", card.get_text(" ", strip=True)).replace("\xa0", " ")
            if not card_text or is_out_of_stock(card_text):
                continue

            link_el = card if card.name == "a" else card.select_one("a[href*='/p/']")
            if not link_el:
                continue
            href = (link_el.get("href") or "").strip()
            if not href:
                continue
            if href.startswith("/"):
                href = f"https://www.magazineluiza.com.br{href}"

            clean_url = sanitize_url(href)
            if not clean_url or clean_url in seen_urls:
                continue

            title_el = card.select_one("[data-testid='product-title'], h2, h3")
            title = title_el.get_text(" ", strip=True) if title_el else ""
            if not title or len(title) < 4:
                continue

            price_el = card.select_one("[data-testid='price-value']")
            pix_price = parse_brl_amount(price_el.get_text(" ", strip=True)) if price_el else None
            orig_el = card.select_one("[data-testid='price-original']")
            orig_price = parse_brl_amount(orig_el.get_text(" ", strip=True)) if orig_el else None

            price_info = parse_price_info(
                card_text,
                pix_price=pix_price,
                original_price=orig_price,
            )
            if price_info.effective_price is None:
                continue

            # Detect 1P vs 3P seller from card text if present
            seller_raw = None
            m_seller = re.search(r"vendido\s*(?:e\s*entregue)?\s*por\s+([^|•\n]{2,40})", card_text, re.IGNORECASE)
            if m_seller:
                seller_raw = m_seller.group(1).strip()
            seller_name, seller_tier, seller_badge = _classify_magalu_seller(seller_raw)

            img_el = card.find("img")
            img_url = img_el.get("src") if img_el else None

            seen_urls.add(clean_url)
            offer = ProductOffer(
                id=_make_offer_id(clean_url),
                title=title,
                store=self.store,
                store_display_name=self.store_display_name,
                url=clean_url,
                image_url=img_url,
                price=price_info,
                seller_name=seller_name,
                seller_tier=seller_tier,
                seller_badge=seller_badge,
                in_stock=True,
            )
            native_coupons = extract_native_coupons(self.store, str(card))
            apply_coupons_to_offer(offer, native_coupons)
            offers.append(offer)

        return offers
