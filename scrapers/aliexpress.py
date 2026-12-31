from __future__ import annotations

import hashlib
import logging
import re
from typing import Optional
from urllib.parse import quote

from bs4 import BeautifulSoup

from coupons.calculator import apply_coupons_to_offer
from coupons.native_extractor import extract_native_coupons
from models import ProductOffer, SellerTier, StoreName
from scrapers.base import BaseScraper, BrowserManager
from utils.anti_noise import is_out_of_stock
from utils.brl_parser import parse_brl_amount, parse_price_info
from utils.url_sanitizer import sanitize_url

logger = logging.getLogger("bot_promocoes.scrapers.aliexpress")

_ALIEXPRESS_SEARCH_URL = "https://pt.aliexpress.com/w/wholesale-{slug}.html"

_ITEM_ID_RE = re.compile(r"/item/(\d+)\.html", re.IGNORECASE)
_BRL_PRICE_RE = re.compile(r"R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)")
_ALI_INST_RE = re.compile(
    r"(\d{1,2})\s*(?:x|parcelas\s*de)\s*R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)(?:\s*(sem\s*juros))?",
    re.IGNORECASE,
)
_RATING_RE = re.compile(r"(?<!\d)(\d(?:\.\d)?)\s*\(\s*(\d+)\s*\)")


def _make_offer_id(url: str) -> str:
    m = _ITEM_ID_RE.search(url)
    if m:
        return f"aliexpress_{m.group(1)}"
    return f"aliexpress_{hashlib.md5(url.encode('utf-8')).hexdigest()[:10]}"


class AliExpressScraper(BaseScraper):
    store = StoreName.ALIEXPRESS
    store_display_name = "AliExpress"

    async def search(self, query: str, limit: int = 15) -> tuple[list[ProductOffer], Optional[str]]:
        from coupons.cart_verifier import get_session_dir, has_saved_session

        slug = quote(re.sub(r"\s+", "-", query.strip()))
        url = _ALIEXPRESS_SEARCH_URL.format(slug=slug)

        if has_saved_session(self.store):
            html, pw_err = await BrowserManager.fetch_html_with_session(
                get_session_dir(self.store),
                url,
                wait_selector="a[href*='/item/']",
                timeout_ms=18000,
            )
        else:
            html, pw_err = await BrowserManager.fetch_html(
                url,
                wait_selector="a[href*='/item/']",
                timeout_ms=18000,
            )

        if pw_err or not html:
            return [], f"AliExpress unavailable ({pw_err or 'empty response'})"

        offers = self._parse_html_cards(html, limit)
        if not offers:
            return [], "AliExpress returned no in-stock offers for this query"
        return offers, None

    def _parse_html_cards(self, html: str, limit: int) -> list[ProductOffer]:
        soup = BeautifulSoup(html, "lxml")
        raw_cards = [a for a in soup.select("a[href]") if "/item/" in (a.get("href") or "")]

        offers: list[ProductOffer] = []
        seen_urls: set[str] = set()

        for card in raw_cards:
            if len(offers) >= limit:
                break

            href = (card.get("href") or "").strip()
            if not href:
                continue
            clean_url = sanitize_url(href)
            if not clean_url or clean_url in seen_urls:
                continue

            card_text = re.sub(r"\s+", " ", card.get_text(" ", strip=True)).replace("\xa0", " ")
            if not card_text or "R$" not in card_text or is_out_of_stock(card_text):
                continue

            # Extract title: prefer h3/title element, then img alt, then text before sold/price markers
            title_el = card.select_one("h3, h2, [class*='title' i]")
            title = title_el.get_text(" ", strip=True) if title_el else ""
            if not title or len(title) < 4:
                img_for_alt = card.find("img")
                if img_for_alt and img_for_alt.get("alt") and len(img_for_alt.get("alt", "").strip()) >= 6:
                    title = img_for_alt["alt"].strip()
            if not title or len(title) < 4:
                title = re.split(r"\b\d+\+?\s*vendido|\bR\$", card_text, maxsplit=1)[0].strip()
            if not title or len(title) < 4:
                continue

            # Parse primary BRL price (first R$ value before installments)
            m_price = _BRL_PRICE_RE.search(card_text)
            reg_price = parse_brl_amount(m_price.group(1)) if m_price else None
            if not reg_price:
                continue

            # Parse installments ("3 X R$70 sem juros" or "12 parcelas de R$15,58")
            inst_count: Optional[int] = None
            inst_val: Optional[float] = None
            interest_free = False
            m_inst = _ALI_INST_RE.search(card_text)
            if m_inst:
                inst_count = int(m_inst.group(1))
                inst_val = parse_brl_amount(m_inst.group(2))
                interest_free = bool(m_inst.group(3))

            price_info = parse_price_info(
                card_text,
                regular_price=reg_price,
                installment_count=inst_count,
                installment_value=inst_val,
                interest_free=interest_free,
            )
            if price_info.effective_price is None:
                continue

            # Rating & review count
            rating: Optional[float] = None
            review_count: Optional[int] = None
            m_rat = _RATING_RE.search(card_text)
            if m_rat:
                try:
                    r_val = float(m_rat.group(1))
                    if 0.0 < r_val <= 5.0:
                        rating = r_val
                        review_count = int(m_rat.group(2))
                except ValueError:
                    pass

            # Seller tier: Choice / Official Store vs Standard Marketplace
            lower_text = card_text.lower()
            if "choice" in lower_text or "loja oficial" in lower_text or "official store" in lower_text:
                seller_name = "AliExpress Choice" if "choice" in lower_text else "AliExpress Loja Oficial"
                seller_tier = SellerTier.OFFICIAL_1P
                seller_badge = seller_name
            else:
                seller_name = "AliExpress Marketplace"
                seller_tier = SellerTier.VERIFIED_3P
                seller_badge = "AliExpress"

            # Image URL (normalize protocol-relative // URLs)
            img_el = card.find("img")
            img_url: Optional[str] = None
            if img_el:
                raw_img = (img_el.get("src") or img_el.get("data-src") or "").strip()
                if raw_img.startswith("//"):
                    img_url = f"https:{raw_img}"
                elif raw_img.startswith("http"):
                    img_url = raw_img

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
                rating=rating,
                review_count=review_count,
            )
            native_coupons = extract_native_coupons(self.store, str(card))
            apply_coupons_to_offer(offer, native_coupons)
            offers.append(offer)

        return offers
