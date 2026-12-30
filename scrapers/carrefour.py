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

logger = logging.getLogger("bot_promocoes.scrapers.carrefour")

_CARREFOUR_SEARCH_URL = "https://www.carrefour.com.br/busca/{q}"

_PIX_RE = re.compile(
    r"R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)\s*à\s*vista\s*no\s*pix",
    re.IGNORECASE,
)
_REG_OU_RE = re.compile(
    r"\bou\s+R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)",
    re.IGNORECASE,
)
_CARREFOUR_INST_RE = re.compile(
    r"em\s+(\d{1,2})\s*x\s*(sem\s*juros)?",
    re.IGNORECASE,
)


def _make_offer_id(url: str) -> str:
    return f"carrefour_{hashlib.md5(url.encode('utf-8')).hexdigest()[:10]}"


class CarrefourScraper(BaseScraper):
    store = StoreName.CARREFOUR
    store_display_name = "Carrefour"

    async def search(self, query: str, limit: int = 15) -> tuple[list[ProductOffer], Optional[str]]:
        url = _CARREFOUR_SEARCH_URL.format(q=quote(query.strip()))

        html, pw_err = await BrowserManager.fetch_html(
            url,
            wait_selector="article, main a[href*='/produto/']",
            timeout_ms=18000,
        )
        if pw_err or not html:
            return [], f"Carrefour unavailable ({pw_err or 'empty response'})"

        offers = self._parse_html_cards(html, limit)
        if not offers:
            return [], "Carrefour returned no in-stock offers for this query"
        return offers, None

    def _parse_html_cards(self, html: str, limit: int) -> list[ProductOffer]:
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select("article")
        if not cards:
            cards = [
                a for a in soup.select("a[href]")
                if ("/produto/" in (a.get("href") or "") or (a.get("href") or "").endswith("/p"))
                and a.find("img")
            ]

        offers: list[ProductOffer] = []
        seen_urls: set[str] = set()

        for card in cards:
            if len(offers) >= limit:
                break

            card_text = re.sub(r"\s+", " ", card.get_text(" ", strip=True)).replace("\xa0", " ")
            if not card_text or is_out_of_stock(card_text):
                continue

            link_el = card if card.name == "a" else (card.select_one("a[href*='/produto/']") or card.find("a", href=True))
            if not link_el:
                continue
            href = (link_el.get("href") or "").strip()
            if not href:
                continue
            if href.startswith("/"):
                href = f"https://www.carrefour.com.br{href}"

            clean_url = sanitize_url(href)
            if not clean_url or clean_url in seen_urls:
                continue

            title_el = card.select_one("h2, h3, [data-testid*='title' i], span[class*='name' i]")
            title = title_el.get_text(" ", strip=True) if title_el else ""
            if not title:
                # Fallback: text before first "R$"
                title = card_text.split("R$")[0].strip()
            if not title or len(title) < 4:
                continue

            pix_price: Optional[float] = None
            m_pix = _PIX_RE.search(card_text)
            if m_pix:
                pix_price = parse_brl_amount(m_pix.group(1))

            reg_price: Optional[float] = None
            m_reg = _REG_OU_RE.search(card_text)
            if m_reg:
                reg_price = parse_brl_amount(m_reg.group(1))

            inst_count: Optional[int] = None
            inst_val: Optional[float] = None
            interest_free = False
            m_inst = _CARREFOUR_INST_RE.search(card_text)
            if m_inst and reg_price:
                inst_count = int(m_inst.group(1))
                if inst_count > 0:
                    inst_val = round(reg_price / inst_count, 2)
                interest_free = bool(m_inst.group(2))

            price_info = parse_price_info(
                card_text,
                pix_price=pix_price,
                regular_price=reg_price,
                installment_count=inst_count,
                installment_value=inst_val,
                interest_free=interest_free,
            )
            if price_info.effective_price is None:
                continue

            # 1P vs 3P detection
            lower_text = card_text.lower()
            m_seller = re.search(r"vendido\s*(?:e\s*entregue)?\s*por\s+([^|•\n]{2,40})", card_text, re.IGNORECASE)
            if m_seller:
                s_name = m_seller.group(1).strip()
                if "carrefour" in s_name.lower():
                    seller_name, seller_tier, seller_badge = "Carrefour", SellerTier.OFFICIAL_1P, "Vendido e entregue por Carrefour"
                else:
                    seller_name, seller_tier, seller_badge = s_name, SellerTier.VERIFIED_3P, f"Marketplace ({s_name})"
            elif "carrefour" in lower_text:
                seller_name, seller_tier, seller_badge = "Carrefour", SellerTier.OFFICIAL_1P, "Vendido e entregue por Carrefour"
            else:
                seller_name, seller_tier, seller_badge = "Carrefour / Marketplace", SellerTier.VERIFIED_3P, "Carrefour"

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
