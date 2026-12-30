from __future__ import annotations

import hashlib
import logging
import re
from typing import Optional
from urllib.parse import quote_plus

from bs4 import BeautifulSoup

from coupons.calculator import apply_coupons_to_offer
from coupons.native_extractor import extract_amazon_native_coupons
from models import ProductOffer, SellerTier, StoreName
from scrapers.base import BaseScraper, BrowserManager
from utils.anti_noise import is_out_of_stock
from utils.brl_parser import parse_brl_amount, parse_price_info
from utils.url_sanitizer import sanitize_url

logger = logging.getLogger("bot_promocoes.scrapers.amazon")

_AMAZON_SEARCH_URL = "https://www.amazon.com.br/s?k={query}"


def _make_offer_id(store: str, asin: str) -> str:
    return f"{store}_{asin}" if asin else f"{store}_{hashlib.md5(asin.encode()).hexdigest()[:10]}"


class AmazonScraper(BaseScraper):
    store = StoreName.AMAZON
    store_display_name = "Amazon BR"

    async def search(self, query: str, limit: int = 15) -> tuple[list[ProductOffer], Optional[str]]:
        search_url = _AMAZON_SEARCH_URL.format(query=quote_plus(query.strip()))

        # Attempt 1: httpx + BeautifulSoup
        httpx_err: Optional[str] = None
        try:
            async with self.create_http_client() as client:
                resp = await client.get(search_url)
                if resp.status_code == 200 and not self.is_blocked_or_captcha(resp.text, resp.status_code):
                    offers = self._parse_search_html(resp.text, limit)
                    if offers:
                        return offers, None
                    httpx_err = "No results parsed from httpx HTML"
                else:
                    httpx_err = f"HTTP {resp.status_code} / CAPTCHA"
        except Exception as exc:
            httpx_err = f"httpx error: {type(exc).__name__}"

        # Attempt 2 (capped): Playwright fallback
        html, pw_err = await BrowserManager.fetch_html(
            search_url,
            wait_selector='div[data-component-type="s-search-result"]',
        )
        if pw_err or not html:
            return [], f"Amazon BR unavailable ({pw_err or httpx_err})"

        offers = self._parse_search_html(html, limit)
        if not offers:
            return [], f"Amazon BR returned no parseable offers ({httpx_err or 'empty'})"
        return offers, None

    def _parse_search_html(self, html: str, limit: int) -> list[ProductOffer]:
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select('div[data-component-type="s-search-result"][data-asin]')
        offers: list[ProductOffer] = []
        seen_asins: set[str] = set()

        for card in cards:
            if len(offers) >= limit:
                break

            asin = (card.get("data-asin") or "").strip().upper()
            if not asin or len(asin) != 10 or asin in seen_asins:
                continue

            card_text = card.get_text(" ", strip=True)
            if is_out_of_stock(card_text):
                continue

            # Skip sponsored ads if clearly marked
            if card.select_one(".puis-sponsored-label-text"):
                continue

            title_el = card.select_one("h2 span, h2 a span")
            title = title_el.get_text(" ", strip=True) if title_el else ""
            if not title:
                continue

            clean_url = sanitize_url(f"https://www.amazon.com.br/dp/{asin}")
            if not clean_url:
                continue

            # Current price
            price_el = card.select_one("span.a-price:not([data-a-strike='true']) span.a-offscreen")
            regular_price = parse_brl_amount(price_el.get_text(strip=True)) if price_el else None
            if not regular_price:
                whole = card.select_one(".a-price-whole")
                frac = card.select_one(".a-price-fraction")
                if whole:
                    raw_num = whole.get_text(strip=True).rstrip(",.")
                    if frac:
                        raw_num = f"{raw_num},{frac.get_text(strip=True)}"
                    regular_price = parse_brl_amount(raw_num)
            if not regular_price:
                continue

            # Original strikethrough price
            orig_el = card.select_one("span.a-price[data-a-strike='true'] span.a-offscreen")
            orig_price = parse_brl_amount(orig_el.get_text(strip=True)) if orig_el else None

            # Parse PIX / installment details from card text
            price_info = parse_price_info(
                card_text,
                regular_price=regular_price,
                original_price=orig_price,
            )

            # Seller / fulfillment verification
            lower_text = card_text.lower()
            has_prime = bool(card.select_one("i.a-icon-prime, span[aria-label*='Prime']"))
            if "vendido e entregue por amazon" in lower_text or "enviado pela amazon" in lower_text:
                seller_tier = SellerTier.OFFICIAL_1P
                seller_badge = "Vendido e entregue por Amazon"
            elif has_prime:
                seller_tier = SellerTier.OFFICIAL_1P
                seller_badge = "Amazon Prime"
            else:
                seller_tier = SellerTier.VERIFIED_3P
                seller_badge = "Amazon Marketplace"

            # Rating
            rating: Optional[float] = None
            rating_el = card.select_one("span.a-icon-alt")
            if rating_el:
                m_rat = re.search(r"(\d[.,]\d)", rating_el.get_text(strip=True))
                if m_rat:
                    try:
                        rating = float(m_rat.group(1).replace(",", "."))
                    except ValueError:
                        pass

            img_el = card.select_one("img.s-image")
            img_url = img_el.get("src") if img_el else None

            seen_asins.add(asin)
            offer = ProductOffer(
                id=_make_offer_id(self.store.value, asin),
                title=title,
                store=self.store,
                store_display_name=self.store_display_name,
                url=clean_url,
                image_url=img_url,
                price=price_info,
                seller_name="Amazon.com.br" if seller_tier == SellerTier.OFFICIAL_1P else "Marketplace Amazon",
                seller_tier=seller_tier,
                seller_badge=seller_badge,
                in_stock=True,
                rating=rating,
            )
            card_coupons = extract_amazon_native_coupons(str(card))
            apply_coupons_to_offer(offer, card_coupons)
            offers.append(offer)

        return offers
