from __future__ import annotations

import hashlib
import logging
import re
from typing import Optional
from urllib.parse import quote, quote_plus

from bs4 import BeautifulSoup

from coupons.calculator import apply_coupons_to_offer
from coupons.native_extractor import extract_mercadolivre_native_coupons
from models import ProductOffer, SellerTier, StoreName
from scrapers.base import BaseScraper, BrowserManager
from utils.anti_noise import is_out_of_stock
from utils.brl_parser import parse_brl_amount, parse_price_info
from utils.url_sanitizer import sanitize_url

logger = logging.getLogger("bot_promocoes.scrapers.mercadolivre")

_ML_API_SEARCH = "https://api.mercadolibre.com/sites/MLB/search"
_ML_WEB_SEARCH = "https://lista.mercadolivre.com.br/{slug}"


def _make_offer_id(store: str, url: str) -> str:
    return f"{store}_{hashlib.md5(url.encode('utf-8')).hexdigest()[:10]}"


class MercadoLivreScraper(BaseScraper):
    store = StoreName.MERCADO_LIVRE
    store_display_name = "Mercado Livre"

    async def search(self, query: str, limit: int = 15) -> tuple[list[ProductOffer], Optional[str]]:
        # 1. Prioritize official public Search API
        api_offers, api_err = await self._search_via_api(query, limit)
        if api_offers:
            return api_offers, None

        # 2. Fallback to httpx HTML scraping of lista.mercadolivre.com.br
        html_offers, html_err = await self._search_via_web_httpx(query, limit)
        if html_offers:
            return html_offers, None

        # 3. Single Playwright fallback if web scraping failed or was JS-gated
        pw_offers, pw_err = await self._search_via_playwright(query, limit)
        if pw_offers:
            return pw_offers, None

        reason = pw_err or html_err or api_err or "No results returned"
        return [], f"Mercado Livre unavailable ({reason})"

    async def _search_via_api(self, query: str, limit: int) -> tuple[list[ProductOffer], Optional[str]]:
        try:
            async with self.create_http_client() as client:
                resp = await client.get(
                    _ML_API_SEARCH,
                    params={"q": query, "limit": min(limit, 50)},
                    headers={"Accept": "application/json"},
                )
                if resp.status_code != 200:
                    return [], f"API HTTP {resp.status_code}"
                data = resp.json()
        except Exception as exc:
            return [], f"API error: {type(exc).__name__}"

        results = data.get("results") or []
        offers: list[ProductOffer] = []

        for item in results[:limit]:
            raw_url = item.get("permalink")
            clean_url = sanitize_url(raw_url or "")
            if not clean_url:
                continue

            avail_qty = item.get("available_quantity")
            if avail_qty is not None and avail_qty <= 0:
                continue

            title = str(item.get("title") or "").strip()
            if not title:
                continue

            price_val = parse_brl_amount(item.get("price"))
            orig_val = parse_brl_amount(item.get("original_price"))
            if not price_val:
                continue

            inst = item.get("installments") or {}
            inst_count = inst.get("quantity")
            inst_val = parse_brl_amount(inst.get("amount"))
            inst_rate = inst.get("rate")
            interest_free = (inst_rate == 0) if inst_rate is not None else False

            price_info = parse_price_info(
                regular_price=price_val,
                original_price=orig_val,
                installment_count=int(inst_count) if inst_count else None,
                installment_value=inst_val,
                interest_free=interest_free,
            )

            # Seller tier classification
            official_store_name = item.get("official_store_name")
            seller = item.get("seller") or {}
            seller_nick = official_store_name or seller.get("nickname")
            rep = (seller.get("seller_reputation") or {})
            power_status = (rep.get("power_seller_status") or "").lower()

            if official_store_name and "mercado livre" in official_store_name.lower():
                seller_tier = SellerTier.OFFICIAL_1P
                seller_badge = "Vendido por Mercado Livre"
            elif official_store_name:
                seller_tier = SellerTier.OFFICIAL_1P
                seller_badge = f"Loja Oficial {official_store_name}"
            elif power_status in ("platinum", "gold"):
                seller_tier = SellerTier.VERIFIED_3P
                seller_badge = f"MercadoLíder {power_status.title()}"
            else:
                seller_tier = SellerTier.STANDARD_3P
                seller_badge = "Marketplace"

            thumb = item.get("thumbnail") or ""
            if thumb.startswith("http://"):
                thumb = "https://" + thumb[7:]
            # Upgrade ML thumbnail quality when possible (-I.jpg -> -O.jpg)
            thumb = thumb.replace("-I.jpg", "-V.jpg") if thumb else None

            offers.append(
                ProductOffer(
                    id=_make_offer_id(self.store.value, clean_url),
                    title=title,
                    store=self.store,
                    store_display_name=self.store_display_name,
                    url=clean_url,
                    image_url=thumb,
                    price=price_info,
                    seller_name=seller_nick,
                    seller_tier=seller_tier,
                    seller_badge=seller_badge,
                    in_stock=True,
                )
            )

        return offers, None

    async def _search_via_web_httpx(self, query: str, limit: int) -> tuple[list[ProductOffer], Optional[str]]:
        slug = quote(re.sub(r"\s+", "-", query.strip()))
        url = _ML_WEB_SEARCH.format(slug=slug)
        try:
            async with self.create_http_client() as client:
                resp = await client.get(url)
                if resp.status_code != 200 or self.is_blocked_or_captcha(resp.text, resp.status_code):
                    return [], f"Web HTTP {resp.status_code}"
                offers = self._parse_listing_html(resp.text, limit)
                return offers, None if offers else "No cards parsed from HTML"
        except Exception as exc:
            return [], f"Web httpx error: {type(exc).__name__}"

    async def _search_via_playwright(self, query: str, limit: int) -> tuple[list[ProductOffer], Optional[str]]:
        from coupons.cart_verifier import get_session_dir, has_saved_session

        slug = quote_plus(query.strip()).replace("+", "-")
        url = _ML_WEB_SEARCH.format(slug=slug)
        if has_saved_session(self.store):
            html, err = await BrowserManager.fetch_html_with_session(
                get_session_dir(self.store),
                url,
                wait_selector="li.ui-search-layout__item, div.poly-card",
            )
        else:
            html, err = await BrowserManager.fetch_html(
                url, wait_selector="li.ui-search-layout__item, div.poly-card"
            )
        if err or not html:
            return [], err or "Empty Playwright response"
        offers = self._parse_listing_html(html, limit)
        return offers, None if offers else "No cards parsed via Playwright"

    def _parse_listing_html(self, html: str, limit: int) -> list[ProductOffer]:
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select("li.ui-search-layout__item, div.poly-card")
        offers: list[ProductOffer] = []
        seen_urls: set[str] = set()

        for card in cards:
            if len(offers) >= limit:
                break

            card_text = card.get_text(" ", strip=True)
            if is_out_of_stock(card_text):
                continue

            # Title & link
            link_el = card.select_one(
                "a.poly-component__title, a.ui-search-item__group__element, a.ui-search-link, h2 a, h3 a"
            )
            if not link_el:
                continue
            href = link_el.get("href") or ""
            clean_url = sanitize_url(href)
            if not clean_url or clean_url in seen_urls:
                continue

            title = link_el.get_text(" ", strip=True)
            if not title:
                title_el = card.select_one("h2, h3, .poly-component__title")
                title = title_el.get_text(" ", strip=True) if title_el else ""
            if not title:
                continue

            # Price parsing
            price_block = card.select_one(
                ".poly-price__current, .ui-search-price__second-line, .andes-money-amount"
            )
            regular_price: Optional[float] = None
            if price_block:
                frac = price_block.select_one(".andes-money-amount__fraction")
                cents = price_block.select_one(".andes-money-amount__cents")
                if frac:
                    raw_p = frac.get_text(strip=True)
                    if cents:
                        raw_p = f"{raw_p},{cents.get_text(strip=True)}"
                    regular_price = parse_brl_amount(raw_p)
            if not regular_price:
                regular_price = parse_brl_amount(card_text)
            if not regular_price:
                continue

            # Original strikethrough price
            orig_el = card.select_one("s.andes-money-amount, .ui-search-price__original-value")
            orig_price = parse_brl_amount(orig_el.get_text(" ", strip=True)) if orig_el else None

            # Installments & PIX from card text
            inst_el = card.select_one(".poly-price__installments, .ui-search-installments")
            inst_text = inst_el.get_text(" ", strip=True) if inst_el else card_text
            price_info = parse_price_info(
                inst_text,
                regular_price=regular_price,
                original_price=orig_price,
            )

            # Seller verification
            seller_el = card.select_one(".poly-component__seller, .ui-search-official-store-label")
            seller_text = seller_el.get_text(" ", strip=True) if seller_el else ""
            lower_seller = seller_text.lower()
            if "mercado livre" in lower_seller:
                seller_tier = SellerTier.OFFICIAL_1P
                seller_badge = "Vendido por Mercado Livre"
            elif "loja oficial" in lower_seller or "por " in lower_seller and card.select_one("svg.poly-component__seller-icon, .ui-search-official-store-icon"):
                seller_tier = SellerTier.OFFICIAL_1P
                seller_badge = seller_text or "Loja Oficial"
            elif "full" in card_text.lower():
                seller_tier = SellerTier.VERIFIED_3P
                seller_badge = "Envio FULL"
            else:
                seller_tier = SellerTier.STANDARD_3P
                seller_badge = "Marketplace"

            img_el = card.select_one("img.poly-component__picture, img.ui-search-result-image__element, img")
            img_url = None
            if img_el:
                img_url = img_el.get("data-src") or img_el.get("src")
                if img_url and img_url.startswith("data:"):
                    img_url = img_el.get("data-src") or None

            seen_urls.add(clean_url)
            offer = ProductOffer(
                id=_make_offer_id(self.store.value, clean_url),
                title=title,
                store=self.store,
                store_display_name=self.store_display_name,
                url=clean_url,
                image_url=img_url,
                price=price_info,
                seller_name=seller_text or None,
                seller_tier=seller_tier,
                seller_badge=seller_badge,
                in_stock=True,
            )
            card_coupons = extract_mercadolivre_native_coupons(str(card))
            apply_coupons_to_offer(offer, card_coupons)
            offers.append(offer)

        return offers
