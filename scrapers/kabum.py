from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, Optional
from urllib.parse import quote

from bs4 import BeautifulSoup

from coupons.calculator import apply_coupons_to_offer
from coupons.native_extractor import _find_kabum_json_coupons, extract_kabum_native_coupons
from models import ProductOffer, SellerTier, StoreName
from scrapers.base import BaseScraper, BrowserManager
from utils.anti_noise import is_out_of_stock
from utils.brl_parser import parse_brl_amount, parse_price_info
from utils.url_sanitizer import sanitize_url

logger = logging.getLogger("bot_promocoes.scrapers.kabum")

_KABUM_SEARCH_URL = "https://www.kabum.com.br/busca/{slug}"


def _make_offer_id(store: str, code: str) -> str:
    return f"{store}_{code}" if code else f"{store}_{hashlib.md5(code.encode()).hexdigest()[:10]}"


class KabumScraper(BaseScraper):
    store = StoreName.KABUM
    store_display_name = "KaBuM!"

    async def search(self, query: str, limit: int = 15) -> tuple[list[ProductOffer], Optional[str]]:
        slug = quote(re.sub(r"\s+", "-", query.strip()))
        url = _KABUM_SEARCH_URL.format(slug=slug)

        # Attempt 1: httpx + Next.js __NEXT_DATA__ JSON (fast, no browser overhead)
        httpx_err: Optional[str] = None
        try:
            async with self.create_http_client() as client:
                resp = await client.get(url)
                if resp.status_code == 200 and not self.is_blocked_or_captcha(resp.text, resp.status_code):
                    offers = self._parse_next_data(resp.text, limit)
                    if not offers:
                        offers = self._parse_html_cards(resp.text, limit)
                    if offers:
                        return offers, None
                    httpx_err = "No products found in KaBuM! response"
                else:
                    httpx_err = f"HTTP {resp.status_code} / challenge"
        except Exception as exc:
            httpx_err = f"httpx error: {type(exc).__name__}"

        # Attempt 2 (capped): Playwright fallback
        html, pw_err = await BrowserManager.fetch_html(
            url, wait_selector="article.productCard, main"
        )
        if pw_err or not html:
            return [], f"KaBuM! unavailable ({pw_err or httpx_err})"

        offers = self._parse_next_data(html, limit) or self._parse_html_cards(html, limit)
        if not offers:
            return [], f"KaBuM! returned no parseable offers ({httpx_err or 'empty'})"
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

            # Stock check
            if prod.get("available") is False or prod.get("isAvailable") is False:
                continue

            code = str(prod.get("code") or prod.get("id") or "").strip()
            title = str(prod.get("name") or prod.get("title") or "").strip()
            if not title or not code:
                continue

            friendly_name = str(prod.get("friendlyName") or "").strip("/")
            raw_url = (
                f"https://www.kabum.com.br/produto/{code}/{friendly_name}"
                if friendly_name
                else f"https://www.kabum.com.br/produto/{code}"
            )
            clean_url = sanitize_url(raw_url)
            if not clean_url or clean_url in seen_urls:
                continue

            # KaBuM! pricing: priceWithDiscount is PIX cash price; price is regular/installment price
            pix_val = parse_brl_amount(
                prod.get("priceWithDiscount")
                or prod.get("price_with_discount")
                or prod.get("offer", {}).get("priceWithDiscount")
            )
            reg_val = parse_brl_amount(
                prod.get("price") or prod.get("offer", {}).get("price")
            )
            orig_val = parse_brl_amount(
                prod.get("oldPrice") or prod.get("old_price")
            )

            if not pix_val and not reg_val:
                continue

            # KaBuM! typically offers up to 10x sem juros on regular price
            inst_count: Optional[int] = None
            inst_val: Optional[float] = None
            interest_free = False
            max_inst = prod.get("maxInstallment") or prod.get("installment")
            if isinstance(max_inst, dict):
                inst_count = max_inst.get("quantity") or max_inst.get("parcels")
                inst_val = parse_brl_amount(max_inst.get("amount") or max_inst.get("value"))
                interest_free = True
            elif reg_val and reg_val >= 50:
                inst_count = min(10, max(1, int(reg_val // 20)))
                inst_val = round(reg_val / inst_count, 2)
                interest_free = True

            price_info = parse_price_info(
                pix_price=pix_val,
                regular_price=reg_val,
                original_price=orig_val,
                installment_count=inst_count,
                installment_value=inst_val,
                interest_free=interest_free,
            )

            # Seller verification: KaBuM! 1P vs Marketplace
            is_mkt = bool(prod.get("isMarketplace") or prod.get("marketplace"))
            seller_name = prod.get("sellerName") or ("KaBuM!" if not is_mkt else "Parceiro KaBuM!")
            if not is_mkt or str(seller_name).lower().strip() in ("kabum", "kabum!"):
                seller_tier = SellerTier.OFFICIAL_1P
                seller_badge = "Vendido e entregue por KaBuM!"
            else:
                seller_tier = SellerTier.VERIFIED_3P
                seller_badge = f"Marketplace ({seller_name})"

            img = prod.get("image") or prod.get("photo")
            if isinstance(img, list) and img:
                img = img[0]
            if isinstance(img, dict):
                img = img.get("gg") or img.get("g") or img.get("m")

            rating = None
            if prod.get("rating") is not None:
                try:
                    rating = float(prod["rating"])
                except (ValueError, TypeError):
                    pass

            seen_urls.add(clean_url)
            offer = ProductOffer(
                id=_make_offer_id(self.store.value, code),
                title=title,
                store=self.store,
                store_display_name=self.store_display_name,
                url=clean_url,
                image_url=str(img) if img else None,
                price=price_info,
                seller_name=str(seller_name),
                seller_tier=seller_tier,
                seller_badge=seller_badge,
                in_stock=True,
                rating=rating,
            )
            prod_coupons = _find_kabum_json_coupons(prod)
            apply_coupons_to_offer(offer, prod_coupons)
            offers.append(offer)

        return offers

    def _extract_products_from_json(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Locate product list inside KaBuM!'s __NEXT_DATA__ JSON safely."""
        props = payload.get("props", {}).get("pageProps", {})

        # Common Next.js shapes used by KaBuM!
        data_blob = props.get("data")
        if isinstance(data_blob, str):
            try:
                data_blob = json.loads(data_blob)
            except json.JSONDecodeError:
                data_blob = {}

        if isinstance(data_blob, dict):
            catalog = data_blob.get("catalogServer", {})
            if isinstance(catalog, dict) and isinstance(catalog.get("data"), list):
                return catalog["data"]
            if isinstance(data_blob.get("products"), list):
                return data_blob["products"]

        # Shallow recursive fallback search for a list of dicts containing "code" and "price"
        def _find_list(obj: Any, depth: int = 0) -> list[dict[str, Any]]:
            if depth > 6:
                return []
            if isinstance(obj, list) and obj and isinstance(obj[0], dict):
                if ("code" in obj[0] or "id" in obj[0]) and ("price" in obj[0] or "priceWithDiscount" in obj[0]):
                    return obj
            if isinstance(obj, dict):
                for val in obj.values():
                    found = _find_list(val, depth + 1)
                    if found:
                        return found
            return []

        return _find_list(props)

    def _parse_html_cards(self, html: str, limit: int) -> list[ProductOffer]:
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select("article.productCard, div.productCard")
        offers: list[ProductOffer] = []
        seen_urls: set[str] = set()

        for card in cards:
            if len(offers) >= limit:
                break

            card_text = card.get_text(" ", strip=True)
            if is_out_of_stock(card_text):
                continue

            link_el = card.select_one("a.productLink, a[href*='/produto/']")
            if not link_el:
                continue
            href = link_el.get("href") or ""
            if href.startswith("/"):
                href = f"https://www.kabum.com.br{href}"
            clean_url = sanitize_url(href)
            if not clean_url or clean_url in seen_urls:
                continue

            title_el = card.select_one("span.nameCard, h2, h3")
            title = title_el.get_text(" ", strip=True) if title_el else ""
            if not title:
                continue

            price_el = card.select_one("span.priceCard")
            pix_price = parse_brl_amount(price_el.get_text(strip=True)) if price_el else None
            if not pix_price:
                pix_price = parse_brl_amount(card_text)
            if not pix_price:
                continue

            orig_el = card.select_one("span.oldPriceCard")
            orig_price = parse_brl_amount(orig_el.get_text(strip=True)) if orig_el else None

            price_info = parse_price_info(
                card_text,
                pix_price=pix_price,
                original_price=orig_price,
            )

            img_el = card.select_one("img.imageCard, img")
            img_url = img_el.get("src") if img_el else None

            seen_urls.add(clean_url)
            offer = ProductOffer(
                id=_make_offer_id(self.store.value, clean_url.split("/")[-1]),
                title=title,
                store=self.store,
                store_display_name=self.store_display_name,
                url=clean_url,
                image_url=img_url,
                price=price_info,
                seller_name="KaBuM!",
                seller_tier=SellerTier.OFFICIAL_1P,
                seller_badge="Vendido e entregue por KaBuM!",
                in_stock=True,
            )
            card_coupons = extract_kabum_native_coupons(str(card))
            apply_coupons_to_offer(offer, card_coupons)
            offers.append(offer)

        return offers
