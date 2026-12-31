"""Tier 2 External Coupon Discovery from Brazilian deal aggregators.

Fetches active candidate codes per store from:
- pelando.com.br
- promobit.com.br
- cuponomia.com.br
- meliuz.com.br

Discards expired codes and filters minimum-order / category mismatches before testing.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from typing import Optional

import httpx
from bs4 import BeautifulSoup

from coupons.native_extractor import parse_coupon_from_text
from models import (
    CouponDiscountType,
    CouponInfo,
    CouponVerificationTier,
    ProductOffer,
    ProductSpec,
    StoreName,
)
from utils.brl_parser import format_brl

logger = logging.getLogger("bot_promocoes.coupons.external_discovery")

_DISCOVERY_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
}

_CACHE_TTL_SECONDS = 900  # 15 minutes
_STORE_CACHE: dict[StoreName, tuple[float, list[CouponInfo]]] = {}

_STORE_SLUGS: dict[StoreName, dict[str, str]] = {
    StoreName.AMAZON: {
        "pelando": "amazon",
        "promobit": "amazon",
        "cuponomia": "amazon",
        "meliuz": "amazon",
    },
    StoreName.MERCADO_LIVRE: {
        "pelando": "mercado-livre",
        "promobit": "mercado-livre",
        "cuponomia": "mercado-livre",
        "meliuz": "mercado-livre",
    },
    StoreName.KABUM: {
        "pelando": "kabum",
        "promobit": "kabum",
        "cuponomia": "kabum",
        "meliuz": "kabum",
    },
    StoreName.PICHAU: {
        "pelando": "pichau",
        "promobit": "pichau",
        "cuponomia": "pichau",
        "meliuz": "pichau",
    },
    StoreName.TERABYTESHOP: {
        "pelando": "terabyteshop",
        "promobit": "terabyteshop",
        "cuponomia": "terabyteshop",
        "meliuz": "terabyteshop",
    },
    StoreName.MAGALU: {
        "pelando": "magazine-luiza",
        "promobit": "magazine-luiza",
        "cuponomia": "magazine-luiza",
        "meliuz": "magazine-luiza",
    },
    StoreName.CARREFOUR: {
        "pelando": "carrefour",
        "promobit": "carrefour",
        "cuponomia": "carrefour",
        "meliuz": "carrefour",
    },
    StoreName.FASTSHOP: {
        "pelando": "fast-shop",
        "promobit": "fast-shop",
        "cuponomia": "fast-shop",
        "meliuz": "fast-shop",
    },
    StoreName.CASASBAHIA: {
        "pelando": "casas-bahia",
        "promobit": "casas-bahia",
        "cuponomia": "casas-bahia",
        "meliuz": "casas-bahia",
    },
    StoreName.PONTOFRIO: {
        "pelando": "ponto",
        "promobit": "pontofrio",
        "cuponomia": "ponto-frio",
        "meliuz": "ponto-frio",
    },
    StoreName.SHOPEE: {
        "pelando": "shopee",
        "promobit": "shopee",
        "cuponomia": "shopee",
        "meliuz": "shopee",
    },
    StoreName.ALIEXPRESS: {
        "pelando": "aliexpress",
        "promobit": "aliexpress",
        "cuponomia": "aliexpress",
        "meliuz": "aliexpress",
    },
}

_EXPIRED_MARKERS = (
    "expirado",
    "encerrado",
    "esgotado",
    "invalido",
    "inválido",
    "acabou",
    "inativo",
    "indisponivel",
    "indisponível",
    "nao funciona",
    "não funciona",
)

# Restrictive category keywords in coupon descriptions that do NOT apply to unrelated tech/general products
_RESTRICTED_CATEGORIES: dict[str, tuple[str, ...]] = {
    "moda": ("moda", "roupa", "calcado", "calçado", "tenis", "tênis", "vestuario", "vestuário"),
    "beleza": ("beleza", "perfume", "cosmetico", "cosmético", "maquiagem", "skincare"),
    "supermercado": ("supermercado", "mercado", "alimento", "bebida", "cafe", "café", "fralda"),
    "livros": ("livros", "ebook", "kindle unlimited"),
    "pet": ("pet shop", "petshop", "racao", "ração"),
    "eletrodomesticos": ("geladeira", "lavadora", "fogao", "fogão", "micro-ondas", "ar-condicionado"),
}

_CODE_ATTR_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{3,20}$")
_INLINE_CODE_RE = re.compile(
    r"(?:cupom|c[oó]digo|code)\s*[:\-]?\s*[\"']?([A-Z0-9][A-Z0-9_-]{3,20})[\"']?",
    re.IGNORECASE,
)

_IGNORED_TOKENS = frozenset({
    "PEGAR", "CUPOM", "VER", "DESCONTO", "ATIVAR", "OFERTA", "LOJA", "COPIAR",
    "CODIGO", "PROMO", "GRATIS", "FRETE", "SITE", "LINK", "HOJE", "NOVO",
    "EXPIRED", "ACTIVE", "TRUE", "FALSE", "NULL", "NONE", "BUTTON", "CLICK",
})


def _norm(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


def is_expired_coupon_text(text: str) -> bool:
    normed = _norm(text)
    return any(_norm(marker) in normed for marker in _EXPIRED_MARKERS)


def _extract_code_from_element(el) -> Optional[str]:
    """Extract a candidate promo code from common data attributes or inline text."""
    for attr in ("data-code", "data-coupon", "data-voucher", "data-clipboard-text", "data-copy"):
        val = (el.get(attr) or "").strip().upper()
        if val and _CODE_ATTR_RE.match(val) and val not in _IGNORED_TOKENS and any(c.isalpha() for c in val):
            return val

    # Look for explicit code badges/inputs inside the card
    for sub in el.select("[class*='code'], [class*='codigo'], [data-testid*='code'], code, input[readonly]"):
        raw = (sub.get("value") or sub.get_text(" ", strip=True) or "").strip().upper()
        if raw and _CODE_ATTR_RE.match(raw) and raw not in _IGNORED_TOKENS and any(c.isalpha() for c in raw):
            return raw

    txt = el.get_text(" ", strip=True)
    m = _INLINE_CODE_RE.search(txt)
    if m:
        cand = m.group(1).strip().upper()
        if cand not in _IGNORED_TOKENS and any(c.isalpha() for c in cand):
            return cand

    return None


def parse_aggregator_html(html: str, source_name: str) -> list[CouponInfo]:
    """Parse active candidate coupons from an aggregator HTML page, discarding expired ones."""
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    candidates: list[CouponInfo] = []
    seen_codes: set[str] = set()

    # Common card/list selectors across Pelando, Promobit, Cuponomia, Méliuz
    cards = soup.select(
        "article, [class*='coupon'], [class*='cupom'], [class*='voucher'], "
        "[data-testid*='coupon'], [data-testid*='voucher'], li[class*='offer']"
    )

    for card in cards[:60]:
        text = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
        if not text or len(text) < 8 or len(text) > 500:
            continue

        if is_expired_coupon_text(text):
            continue

        code = _extract_code_from_element(card)
        if not code or code in seen_codes:
            continue

        parsed = parse_coupon_from_text(
            text,
            source=source_name,
            require_coupon_keyword=False,
            is_checkbox=False,
            explicit_code=code,
        )
        if parsed is None:
            # Even if discount amount isn't parsed from aggregator snippet, keep code for live cart testing
            # with a small nominal placeholder only if marked unverified (never used in math unless verified in cart)
            parsed = CouponInfo(
                code=code,
                label=f"Cupom {code}",
                discount_type=CouponDiscountType.PERCENT,
                discount_value=5.0,
                conditions=text[:100] if len(text) <= 100 else None,
                verification_tier=CouponVerificationTier.UNVERIFIED_CANDIDATE,
                verified=False,
                source=source_name,
                is_checkbox=False,
            )
        else:
            parsed = parsed.model_copy(
                update={
                    "verified": False,
                    "verification_tier": CouponVerificationTier.UNVERIFIED_CANDIDATE,
                    "is_checkbox": False,
                }
            )

        seen_codes.add(code)
        candidates.append(parsed)

    return candidates


async def _fetch_single_source(
    client: httpx.AsyncClient,
    url: str,
    source_name: str,
) -> list[CouponInfo]:
    try:
        resp = await client.get(url)
        if resp.status_code != 200:
            return []
        return parse_aggregator_html(resp.text, source_name)
    except Exception as exc:
        logger.debug("[coupons] Failed fetching %s (%s): %s", source_name, url, type(exc).__name__)
        return []


async def fetch_external_coupons(
    store: StoreName,
    *,
    force_refresh: bool = False,
) -> list[CouponInfo]:
    """Fetch active candidate coupon codes for `store` from Pelando, Promobit, Cuponomia, Méliuz."""
    now = time.monotonic()
    if not force_refresh and store in _STORE_CACHE:
        ts, cached = _STORE_CACHE[store]
        if now - ts < _CACHE_TTL_SECONDS:
            return list(cached)

    slugs = _STORE_SLUGS.get(store)
    if not slugs:
        return []

    sources = [
        (f"https://www.pelando.com.br/cupons-de-desconto/{slugs['pelando']}", "pelando.com.br"),
        (f"https://www.promobit.com.br/cupons/loja/{slugs['promobit']}", "promobit.com.br"),
        (f"https://www.cuponomia.com.br/desconto/{slugs['cuponomia']}", "cuponomia.com.br"),
        (f"https://www.meliuz.com.br/desconto/cupom-{slugs['meliuz']}", "meliuz.com.br"),
    ]

    merged: list[CouponInfo] = []
    seen_codes: set[str] = set()

    try:
        async with httpx.AsyncClient(
            headers=_DISCOVERY_HEADERS,
            timeout=httpx.Timeout(8.0),
            follow_redirects=True,
            http2=False,
        ) as client:
            results = await asyncio.gather(
                *(_fetch_single_source(client, url, name) for url, name in sources),
                return_exceptions=True,
            )
            for res in results:
                if isinstance(res, list):
                    for c in res:
                        if c.code and c.code not in seen_codes:
                            seen_codes.add(c.code)
                            merged.append(c)
    except Exception as exc:
        logger.debug("[coupons] External discovery error for %s: %s", store.value, exc)

    _STORE_CACHE[store] = (now, merged)
    return list(merged)


def filter_candidates_for_offer(
    candidates: list[CouponInfo],
    offer: ProductOffer,
    spec: Optional[ProductSpec] = None,
) -> list[CouponInfo]:
    """Discard expired codes, minimum-spend mismatches, and obvious category mismatches."""
    eff_price = offer.price.effective_price or 0.0
    product_text = _norm(f"{offer.title} {spec.category if spec and spec.category else ''}")
    filtered: list[CouponInfo] = []

    for c in candidates:
        if not c.code:
            continue

        cond_text = _norm(f"{c.label} {c.conditions or ''}")
        if is_expired_coupon_text(cond_text):
            continue

        # Minimum spend check before wasting a Playwright cart test
        if c.min_spend is not None and eff_price > 0 and eff_price < c.min_spend:
            continue

        # Category mismatch check: if coupon is explicitly restricted to a category that
        # does not appear in the product title/category, skip it.
        category_mismatch = False
        for _cat_name, cat_keywords in _RESTRICTED_CATEGORIES.items():
            coupon_mentions_cat = any(kw in cond_text for kw in cat_keywords)
            if coupon_mentions_cat:
                product_matches_cat = any(kw in product_text for kw in cat_keywords)
                if not product_matches_cat:
                    category_mismatch = True
                    break
        if category_mismatch:
            continue

        filtered.append(c)

    return filtered
