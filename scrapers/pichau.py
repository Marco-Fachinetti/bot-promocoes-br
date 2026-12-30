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

logger = logging.getLogger("bot_promocoes.scrapers.pichau")

_PICHAU_SEARCH_URL = "https://www.pichau.com.br/search?q={q}"

_DE_PRICE_RE = re.compile(
    r"\bde\s+R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)",
    re.IGNORECASE,
)
_POR_PIX_RE = re.compile(
    r"\bpor\s+R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)(?=[^R]{0,55}(?:pix|desconto|vista))",
    re.IGNORECASE,
)
_PIX_BEFORE_RE = re.compile(
    r"R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)\s*(?:a\s*partir\s*de\s*\d+%\s*de\s*desconto\s*)?(?:à\s*vista\s*)?no\s*pix",
    re.IGNORECASE,
)
_REG_BEFORE_INST_RE = re.compile(
    r"(?:no\s*pix|desconto\s*no\s*pix)\s*R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)",
    re.IGNORECASE,
)


def _make_offer_id(url: str) -> str:
    return f"pichau_{hashlib.md5(url.encode('utf-8')).hexdigest()[:10]}"


class PichauScraper(BaseScraper):
    store = StoreName.PICHAU
    store_display_name = "Pichau"

    async def search(self, query: str, limit: int = 15) -> tuple[list[ProductOffer], Optional[str]]:
        url = _PICHAU_SEARCH_URL.format(q=quote_plus(query.strip()))

        # Pichau is JS-rendered + Cloudflare-fronted on bare httpx; go directly to Playwright (1 attempt)
        html, pw_err = await BrowserManager.fetch_html(
            url,
            wait_selector="main a[href] h2, main a[href] h3",
            timeout_ms=18000,
        )
        if pw_err or not html:
            return [], f"Pichau unavailable ({pw_err or 'empty response'})"

        offers = self._parse_html_cards(html, limit)
        if not offers:
            return [], "Pichau returned no in-stock offers for this query"
        return offers, None

    def _parse_html_cards(self, html: str, limit: int) -> list[ProductOffer]:
        soup = BeautifulSoup(html, "lxml")
        # Pichau product cards are anchor elements inside <main> containing an <img> and <h2>/<h3> title
        raw_cards = soup.select("a[data-cy='list-product']")
        if not raw_cards:
            raw_cards = [
                a for a in soup.select("main a[href]")
                if a.find("img") and a.find(["h2", "h3"])
            ]

        offers: list[ProductOffer] = []
        seen_urls: set[str] = set()

        for card in raw_cards:
            if len(offers) >= limit:
                break

            href = (card.get("href") or "").strip()
            if not href or href.startswith("#") or "/search" in href:
                continue
            if href.startswith("/"):
                href = f"https://www.pichau.com.br{href}"

            clean_url = sanitize_url(href)
            if not clean_url or clean_url in seen_urls:
                continue

            card_text = re.sub(r"\s+", " ", card.get_text(" ", strip=True)).replace("\xa0", " ")
            if not card_text or is_out_of_stock(card_text):
                continue

            title_el = card.find(["h2", "h3"])
            title = title_el.get_text(" ", strip=True) if title_el else ""
            if not title or len(title) < 4:
                continue

            # Parse Pichau pricing:
            # "de R$ 2.608,44 por R$ 1.199,97 a partir de 15% de desconto no PIX R$ 1.411,73 Em até 12x de R$ 117,64 Sem juros no cartão"
            orig_price: Optional[float] = None
            m_de = _DE_PRICE_RE.search(card_text)
            if m_de:
                orig_price = parse_brl_amount(m_de.group(1))

            pix_price: Optional[float] = None
            m_por = _POR_PIX_RE.search(card_text) or _PIX_BEFORE_RE.search(card_text)
            if m_por:
                pix_price = parse_brl_amount(m_por.group(1))

            reg_price: Optional[float] = None
            m_reg = _REG_BEFORE_INST_RE.search(card_text)
            if m_reg:
                reg_price = parse_brl_amount(m_reg.group(1))

            price_info = parse_price_info(
                card_text,
                pix_price=pix_price,
                regular_price=reg_price,
                original_price=orig_price,
            )
            if price_info.effective_price is None:
                continue

            img_el = card.find("img")
            img_url = None
            if img_el:
                img_url = img_el.get("src") or img_el.get("data-src")

            seen_urls.add(clean_url)
            offer = ProductOffer(
                id=_make_offer_id(clean_url),
                title=title,
                store=self.store,
                store_display_name=self.store_display_name,
                url=clean_url,
                image_url=img_url,
                price=price_info,
                seller_name="Pichau",
                seller_tier=SellerTier.OFFICIAL_1P,
                seller_badge="Vendido e entregue por Pichau",
                in_stock=True,
            )
            native_coupons = extract_native_coupons(self.store, str(card))
            apply_coupons_to_offer(offer, native_coupons)
            offers.append(offer)

        return offers
