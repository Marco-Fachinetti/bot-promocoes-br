from __future__ import annotations

import hashlib
import logging
import re
from typing import Optional
from urllib.parse import quote_plus

from bs4 import BeautifulSoup

from coupons.calculator import apply_coupons_to_offer
from coupons.native_extractor import extract_native_coupons
from models import ProductOffer, SellerTier, StoreName
from scrapers.base import BaseScraper, BrowserManager
from utils.anti_noise import is_out_of_stock
from utils.brl_parser import parse_brl_amount, parse_price_info
from utils.url_sanitizer import sanitize_url

logger = logging.getLogger("bot_promocoes.scrapers.terabyteshop")

_TERABYTE_SEARCH_URL = "https://www.terabyteshop.com.br/busca?str={q}"

_DE_PRICE_RE = re.compile(
    r"De:\s*R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)",
    re.IGNORECASE,
)
_POR_PIX_RE = re.compile(
    r"(?:por:\s*)?R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)\s*à\s*vista\s*no\s*pix",
    re.IGNORECASE,
)
_RATING_RE = re.compile(r"(\d\.\d)\s*\((\d+)\)")


def _make_offer_id(url: str) -> str:
    m = re.search(r"/produto/(\d+)", url)
    if m:
        return f"terabyteshop_{m.group(1)}"
    return f"terabyteshop_{hashlib.md5(url.encode('utf-8')).hexdigest()[:10]}"


class TerabyteShopScraper(BaseScraper):
    store = StoreName.TERABYTESHOP
    store_display_name = "TerabyteShop"

    async def search(self, query: str, limit: int = 15) -> tuple[list[ProductOffer], Optional[str]]:
        url = _TERABYTE_SEARCH_URL.format(q=quote_plus(query.strip()))

        html, pw_err = await BrowserManager.fetch_html(
            url,
            wait_selector=".product-item, .pbox",
            timeout_ms=18000,
        )
        if pw_err or not html:
            return [], f"TerabyteShop unavailable ({pw_err or 'empty response'})"

        offers = self._parse_html_cards(html, limit)
        if not offers:
            return [], "TerabyteShop returned no in-stock offers for this query"
        return offers, None

    def _parse_html_cards(self, html: str, limit: int) -> list[ProductOffer]:
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select(".product-item, .pbox")

        offers: list[ProductOffer] = []
        seen_urls: set[str] = set()

        for card in cards:
            if len(offers) >= limit:
                break

            card_text = re.sub(r"\s+", " ", card.get_text(" ", strip=True)).replace("\xa0", " ")
            if not card_text or is_out_of_stock(card_text):
                continue

            link_el = card.select_one("a[href*='/produto/']") or card.find("a", href=True)
            if not link_el:
                continue
            href = (link_el.get("href") or "").strip()
            if not href:
                continue
            if href.startswith("/"):
                href = f"https://www.terabyteshop.com.br{href}"

            clean_url = sanitize_url(href)
            if not clean_url or clean_url in seen_urls:
                continue

            title_el = card.select_one("a.product-item__name, .prod-name, h2, h3")
            title = ""
            if title_el:
                title = (title_el.get("title") or title_el.get_text(" ", strip=True) or "").strip()
            if not title:
                title = (link_el.get("title") or link_el.get_text(" ", strip=True) or "").strip()
            if not title or len(title) < 4:
                continue

            # Parse Terabyte pricing:
            # "De: R$ 2.039,99 por: R$ 1.015,99 à vista no Pix 12x de R$ 99,61 sem juros no cartão"
            orig_price: Optional[float] = None
            m_de = _DE_PRICE_RE.search(card_text)
            if m_de:
                orig_price = parse_brl_amount(m_de.group(1))

            pix_price: Optional[float] = None
            pix_el = card.select_one(".product-item__new-price span, .prod-new-price span")
            if pix_el:
                pix_price = parse_brl_amount(pix_el.get_text(" ", strip=True))
            if pix_price is None:
                m_pix = _POR_PIX_RE.search(card_text)
                if m_pix:
                    pix_price = parse_brl_amount(m_pix.group(1))

            price_info = parse_price_info(
                card_text,
                pix_price=pix_price,
                original_price=orig_price,
            )
            if price_info.effective_price is None:
                continue

            rating: Optional[float] = None
            review_count: Optional[int] = None
            m_rat = _RATING_RE.search(card_text)
            if m_rat:
                try:
                    rating = float(m_rat.group(1))
                    review_count = int(m_rat.group(2))
                except ValueError:
                    pass

            img_el = card.find("img")
            img_url = None
            if img_el:
                img_url = img_el.get("data-src") or img_el.get("src")

            seen_urls.add(clean_url)
            offer = ProductOffer(
                id=_make_offer_id(clean_url),
                title=title,
                store=self.store,
                store_display_name=self.store_display_name,
                url=clean_url,
                image_url=img_url,
                price=price_info,
                seller_name="TerabyteShop",
                seller_tier=SellerTier.OFFICIAL_1P,
                seller_badge="Vendido e entregue por TerabyteShop",
                in_stock=True,
                rating=rating,
                review_count=review_count,
            )
            native_coupons = extract_native_coupons(self.store, str(card))
            apply_coupons_to_offer(offer, native_coupons)
            offers.append(offer)

        return offers
