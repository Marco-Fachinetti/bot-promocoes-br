"""Secondary Tier Brazilian Store Scrapers & Fallback-Only Store Adapters.

- FastShopScraper: attempts VTEX FastStore search on site.fastshop.com.br with graceful fallback.
- CasasBahiaScraper, PontoFrioScraper, ShopeeScraper: enforce hard Akamai/CAPTCHA/login walls
  in headless Chromium and are flagged as fallback-only (routed to SerpAPI Google Shopping BR
  when `SERPAPI_KEY` is configured in `.env`).
"""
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
from utils.brl_parser import parse_price_info
from utils.url_sanitizer import sanitize_url

logger = logging.getLogger("bot_promocoes.scrapers.secondary")


class FallbackOnlyScraper(BaseScraper):
    """Graceful adapter for stores that enforce hard CAPTCHA/Akamai/login walls."""

    is_fallback_only: bool = True
    fallback_reason: str = "CAPTCHA/bot wall — fallback-only (set SERPAPI_KEY to enable via Google Shopping BR)"

    async def search(self, query: str, limit: int = 15) -> tuple[list[ProductOffer], Optional[str]]:
        return [], self.fallback_reason


class FastShopScraper(BaseScraper):
    store = StoreName.FASTSHOP
    store_display_name = "Fast Shop"

    async def search(self, query: str, limit: int = 15) -> tuple[list[ProductOffer], Optional[str]]:
        url = f"https://site.fastshop.com.br/s?q={quote(query.strip())}"
        html, pw_err = await BrowserManager.fetch_html(
            url,
            wait_selector="article, [data-testid*='product' i], main a[href$='/p']",
            timeout_ms=15000,
        )
        if pw_err or not html:
            return [], f"Fast Shop unavailable ({pw_err or 'empty response'})"

        offers = self._parse_html_cards(html, limit)
        if not offers:
            return [], "Fast Shop returned no matching offers for this query"
        return offers, None

    def _parse_html_cards(self, html: str, limit: int) -> list[ProductOffer]:
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select("article, [data-testid*='product-card' i]")
        if not cards:
            cards = [
                a for a in soup.select("main a[href]")
                if (a.get("href") or "").rstrip("/").endswith("/p") and a.find("img")
            ]

        offers: list[ProductOffer] = []
        seen_urls: set[str] = set()

        for card in cards:
            if len(offers) >= limit:
                break

            card_text = re.sub(r"\s+", " ", card.get_text(" ", strip=True)).replace("\xa0", " ")
            if not card_text or "R$" not in card_text or is_out_of_stock(card_text):
                continue

            link_el = card if card.name == "a" else card.find("a", href=True)
            if not link_el:
                continue
            href = (link_el.get("href") or "").strip()
            if not href:
                continue
            if href.startswith("/"):
                href = f"https://site.fastshop.com.br{href}"

            clean_url = sanitize_url(href)
            if not clean_url or clean_url in seen_urls:
                continue

            title_el = card.select_one("h2, h3, [data-testid*='title' i]")
            title = title_el.get_text(" ", strip=True) if title_el else card_text.split("R$")[0].strip()
            if not title or len(title) < 4:
                continue

            price_info = parse_price_info(card_text)
            if price_info.effective_price is None:
                continue

            img_el = card.find("img")
            img_url = img_el.get("src") if img_el else None

            seen_urls.add(clean_url)
            offer = ProductOffer(
                id=f"fastshop_{hashlib.md5(clean_url.encode('utf-8')).hexdigest()[:10]}",
                title=title,
                store=self.store,
                store_display_name=self.store_display_name,
                url=clean_url,
                image_url=img_url,
                price=price_info,
                seller_name="Fast Shop",
                seller_tier=SellerTier.OFFICIAL_1P,
                seller_badge="Vendido e entregue por Fast Shop",
                in_stock=True,
            )
            native_coupons = extract_native_coupons(self.store, str(card))
            apply_coupons_to_offer(offer, native_coupons)
            offers.append(offer)

        return offers


class CasasBahiaScraper(FallbackOnlyScraper):
    store = StoreName.CASASBAHIA
    store_display_name = "Casas Bahia"
    fallback_reason = "CAPTCHA/WAF wall (HTTP 403) — fallback-only (set SERPAPI_KEY for Google Shopping BR)"


class PontoFrioScraper(FallbackOnlyScraper):
    store = StoreName.PONTOFRIO
    store_display_name = "Ponto Frio"
    fallback_reason = "CAPTCHA/WAF wall (HTTP 403) — fallback-only (set SERPAPI_KEY for Google Shopping BR)"


class ShopeeScraper(FallbackOnlyScraper):
    store = StoreName.SHOPEE
    store_display_name = "Shopee BR"
    fallback_reason = "CAPTCHA/login wall — fallback-only (log in via login_session.py --store shopee or set SERPAPI_KEY)"

    async def search(self, query: str, limit: int = 15) -> tuple[list[ProductOffer], Optional[str]]:
        from coupons.cart_verifier import get_session_dir, has_saved_session
        from coupons.safety import attach_dry_run_network_interceptor
        from scrapers.base import DEFAULT_USER_AGENT

        if not has_saved_session(StoreName.SHOPEE):
            return [], self.fallback_reason

        url = f"https://shopee.com.br/search?keyword={quote(query.strip())}"
        pw = None
        context = None
        page = None
        try:
            from playwright.async_api import async_playwright

            pw = await async_playwright().start()
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(get_session_dir(StoreName.SHOPEE)),
                headless=True,
                user_agent=DEFAULT_USER_AGENT,
                locale="pt-BR",
                timezone_id="America/Sao_Paulo",
                viewport={"width": 1366, "height": 900},
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            await attach_dry_run_network_interceptor(context, block_media=True)
            page = context.pages[0] if context.pages else await context.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=18000)
            try:
                await page.wait_for_selector("a[href*='-i.'], li.shopee-search-item-result__item", timeout=6000)
            except Exception:
                await page.wait_for_timeout(1500)

            html = await page.content()
            status = resp.status if resp else 200
            if self.is_blocked_or_captcha(html, status) or "/buyer/login" in (page.url or ""):
                return [], "Shopee BR CAPTCHA/login wall encountered — skipped"

            offers = self._parse_html_cards(html, limit)
            if not offers:
                return [], "Shopee BR returned no parseable offers (session may need refresh)"
            return offers, None
        except Exception as exc:
            return [], f"Shopee BR session search error: {type(exc).__name__}"
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if pw is not None:
                try:
                    await pw.stop()
                except Exception:
                    pass

    def _parse_html_cards(self, html: str, limit: int) -> list[ProductOffer]:
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select("li.shopee-search-item-result__item, a[href*='-i.']")
        offers: list[ProductOffer] = []
        seen_urls: set[str] = set()

        for card in cards:
            if len(offers) >= limit:
                break
            card_text = re.sub(r"\s+", " ", card.get_text(" ", strip=True)).replace("\xa0", " ")
            if not card_text or "R$" not in card_text or is_out_of_stock(card_text):
                continue

            link_el = card if card.name == "a" else card.select_one("a[href*='-i.']")
            if not link_el:
                continue
            href = (link_el.get("href") or "").strip()
            if not href:
                continue
            if href.startswith("/"):
                href = f"https://shopee.com.br{href}"

            clean_url = sanitize_url(href)
            if not clean_url or clean_url in seen_urls:
                continue

            title = card_text.split("R$")[0].strip()
            if not title or len(title) < 4:
                continue

            price_info = parse_price_info(card_text)
            if price_info.effective_price is None:
                continue

            is_official = "shopee oficial" in card_text.lower() or "mall" in card_text.lower()
            seller_tier = SellerTier.OFFICIAL_1P if is_official else SellerTier.VERIFIED_3P
            seller_badge = "Shopee Oficial" if is_official else "Shopee Marketplace"

            img_el = card.find("img")
            img_url = img_el.get("src") if img_el else None

            seen_urls.add(clean_url)
            offer = ProductOffer(
                id=f"shopee_{hashlib.md5(clean_url.encode('utf-8')).hexdigest()[:10]}",
                title=title,
                store=self.store,
                store_display_name=self.store_display_name,
                url=clean_url,
                image_url=img_url,
                price=price_info,
                seller_name="Shopee BR",
                seller_tier=seller_tier,
                seller_badge=seller_badge,
                in_stock=True,
            )
            native_coupons = extract_native_coupons(self.store, str(card))
            apply_coupons_to_offer(offer, native_coupons)
            offers.append(offer)

        return offers
