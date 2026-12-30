"""Tier 1: Native On-Page Coupon Extractors (High Confidence, Zero Checkout Interaction).

Extracts native coupons directly from product pages and search result cards:
- Amazon BR: clickable checkbox coupons ("Aplicar cupom de R$ X" / "Cupom de X% de desconto")
  and promo code banners.
- Mercado Livre: on-page coupon badges ("Cupom R$ X OFF", "Cupom X% OFF", Meli+/App tags).
- KaBuM!: product promo tags & __NEXT_DATA__ coupon metadata.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from bs4 import BeautifulSoup

from models import (
    CouponDiscountType,
    CouponInfo,
    CouponVerificationTier,
    StoreName,
)
from utils.brl_parser import format_brl, parse_brl_amount

# Regex patterns for discount amounts
_FLAT_COUPON_RE = re.compile(
    r"(?:cupom\s*(?:de)?|economize|desconto\s*(?:de)?|ganhe|aplique|aplicar\s*cupom\s*(?:de)?|off\s*de)?\s*"
    r"R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)\s*"
    r"(?:off|de\s*desconto|no\s*cupom|com\s*cupom|em\s*cupom)?",
    re.IGNORECASE,
)

_PCT_COUPON_RE = re.compile(
    r"(?:cupom\s*(?:de)?|economize|desconto\s*(?:de)?|ganhe|aplique|aplicar\s*cupom\s*(?:de)?)?\s*"
    r"(\d{1,2}(?:[.,]\d{1,2})?)\s*%\s*"
    r"(?:off|de\s*desconto|no\s*cupom|com\s*cupom|em\s*cupom)?",
    re.IGNORECASE,
)

_COUPON_CONTEXT_RE = re.compile(
    r"(?:cupom|c[oó]digo\s*promocional|use\s+(?:o\s+)?c[oó]digo|insira\s+(?:o\s+)?c[oó]digo|voucher|aplicar\s*cupom|economize\s+(?:R\$|\d+\s*%)\s+com\s+cupom)",
    re.IGNORECASE,
)

_PROMO_CODE_RE = re.compile(
    r"(?:c[oó]digo(?:\s+promocional)?|cupom|use(?:\s+o)?\s+(?:cupom|c[oó]digo)|insira(?:\s+o)?\s+c[oó]digo)\s*[:\-]?\s*[\"']?([A-Z0-9][A-Z0-9_-]{3,20})[\"']?",
    re.IGNORECASE,
)

_MIN_SPEND_RE = re.compile(
    r"(?:pedido\s*m[ií]nimo|compra(?:s)?\s*(?:acima|a\s*partir)\s*de|m[ií]nimo\s*de|acima\s*de|a\s*partir\s*de)\s*(?:R\$\s*)?(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)",
    re.IGNORECASE,
)

_MAX_CAP_RE = re.compile(
    r"(?:teto\s*(?:de\s*desconto)?|limite\s*(?:de\s*desconto)?|m[aá]ximo\s*(?:de\s*desconto)?|at[eé])\s*(?:de\s*)?R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)",
    re.IGNORECASE,
)

# Common Portuguese words that should never be mistaken for a coupon code
_NON_CODE_WORDS = frozenset({
    "APLICAR", "CUPOM", "DESCONTO", "PARA", "COMPRAS", "ACIMA", "PARTIR",
    "PRIME", "PROMO", "OFERTA", "OFF", "COM", "SEM", "MAIS", "ATE", "MINIMO",
    "MAXIMO", "TETO", "LIMITE", "APLICADO", "VALIDO", "EXCLUIR", "VER",
    "CONDICOES", "TERMOS", "DETALHES", "CARRINHO", "FINALIZAR", "PAGAMENTO",
})


def parse_coupon_from_text(
    text: str,
    *,
    source: str,
    require_coupon_keyword: bool = True,
    is_checkbox: bool = False,
    explicit_code: Optional[str] = None,
) -> Optional[CouponInfo]:
    """Parse structured CouponInfo from a Brazilian store coupon snippet."""
    cleaned = re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()
    if not cleaned:
        return None

    if require_coupon_keyword and not _COUPON_CONTEXT_RE.search(cleaned):
        return None

    # Extract min_spend and max_discount first so we don't confuse them with the discount itself
    min_spend: Optional[float] = None
    m_min = _MIN_SPEND_RE.search(cleaned)
    if m_min:
        min_spend = parse_brl_amount(m_min.group(1))

    max_discount: Optional[float] = None
    m_cap = _MAX_CAP_RE.search(cleaned)
    if m_cap:
        max_discount = parse_brl_amount(m_cap.group(1))

    # Mask out min_spend / max_cap substrings when searching for the primary discount
    scan_text = cleaned
    if m_min:
        scan_text = scan_text.replace(m_min.group(0), " ")
    if m_cap:
        scan_text = scan_text.replace(m_cap.group(0), " ")

    discount_type: Optional[CouponDiscountType] = None
    discount_value: Optional[float] = None

    m_pct = _PCT_COUPON_RE.search(scan_text)
    m_flat = _FLAT_COUPON_RE.search(scan_text)

    # Prefer percentage if explicitly written as "X% off" / "cupom de X%"
    if m_pct and ("%" in m_pct.group(0)):
        val_str = m_pct.group(1).replace(",", ".")
        try:
            pct = float(val_str)
            if 1.0 <= pct <= 90.0:
                discount_type = CouponDiscountType.PERCENT
                discount_value = pct
        except ValueError:
            pass

    if discount_value is None and m_flat:
        amt = parse_brl_amount(m_flat.group(1))
        if amt and amt > 0:
            discount_type = CouponDiscountType.FLAT
            discount_value = amt

    if discount_type is None or discount_value is None:
        return None

    # Extract explicit promo code if present (unless checkbox-only)
    code = explicit_code
    if not code and not is_checkbox:
        m_code = _PROMO_CODE_RE.search(cleaned)
        if m_code:
            cand = m_code.group(1).strip().upper()
            if cand not in _NON_CODE_WORDS and any(c.isalpha() for c in cand):
                code = cand

    # Extract conditions (Prime, App-only, Meli+, PIX stacking)
    lower = cleaned.lower()
    cond_parts: list[str] = []
    if "prime" in lower:
        cond_parts.append("Amazon Prime")
    if "meli+" in lower or "meli +" in lower:
        cond_parts.append("Meli+")
    if "no app" in lower or "pelo app" in lower or "somente app" in lower or "exclusivo app" in lower:
        cond_parts.append("App-only")
    if "1ª compra" in lower or "primeira compra" in lower:
        cond_parts.append("1ª compra")
    if min_spend:
        cond_parts.append(f"Pedido mín. {format_brl(min_spend)}")
    if max_discount:
        cond_parts.append(f"Teto {format_brl(max_discount)}")

    # PIX stacking check
    stacks_with_pix = True
    if any(
        phrase in lower
        for phrase in (
            "não acumulativo com pix",
            "nao acumulativo com pix",
            "não acumula com pix",
            "somente cartão",
            "somente cartao",
            "apenas cartão",
            "apenas cartao",
        )
    ):
        stacks_with_pix = False
        cond_parts.append("Não acumula com PIX")

    if discount_type == CouponDiscountType.PERCENT:
        pct_str = f"{int(discount_value)}%" if discount_value.is_integer() else f"{discount_value:.1f}%"
        label = f"Cupom {code} ({pct_str} OFF)" if code else f"Cupom de {pct_str} de desconto"
    else:
        label = f"Cupom {code} ({format_brl(discount_value)} OFF)" if code else f"Cupom de {format_brl(discount_value)} de desconto"

    return CouponInfo(
        code=code,
        label=label,
        discount_type=discount_type,
        discount_value=discount_value,
        max_discount=max_discount,
        min_spend=min_spend,
        stacks_with_pix=stacks_with_pix,
        conditions=" • ".join(cond_parts) if cond_parts else None,
        verification_tier=CouponVerificationTier.NATIVE_ON_PAGE,
        verified=True,
        source=source,
        is_checkbox=is_checkbox or (code is None),
    )


def extract_amazon_native_coupons(html: str) -> list[CouponInfo]:
    """Extract Tier 1 native coupons from an Amazon BR product page or card HTML."""
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    found: list[CouponInfo] = []
    seen: set[tuple] = set()

    # 1. Checkbox coupons on product detail page and search cards
    checkbox_selectors = (
        "label[id*='couponText']",
        "span[id*='couponText']",
        "div#vpcButton",
        "div[id*='couponBadge']",
        "span.s-coupon-unclipped",
        "span.s-coupon-highlight-color",
        "div.s-coupon-component",
    )
    for sel in checkbox_selectors:
        for el in soup.select(sel):
            txt = el.get_text(" ", strip=True)
            c = parse_coupon_from_text(
                txt,
                source="amazon_on_page_checkbox",
                require_coupon_keyword=False,
                is_checkbox=True,
            )
            if c:
                key = (c.code, c.discount_type, c.discount_value, c.is_checkbox)
                if key not in seen:
                    seen.add(key)
                    found.append(c)

    # 2. Promo code banners on Amazon product page
    promo_selectors = (
        "span.promoPriceBlockMessage",
        "div#promoPriceBlockMessage_feature_div",
        "div#applicablePromotionList_feature_div",
        "div[id*='promoMessage']",
    )
    for sel in promo_selectors:
        for el in soup.select(sel):
            txt = el.get_text(" ", strip=True)
            c = parse_coupon_from_text(
                txt,
                source="amazon_promo_banner",
                require_coupon_keyword=True,
                is_checkbox=False,
            )
            if c:
                key = (c.code, c.discount_type, c.discount_value, c.is_checkbox)
                if key not in seen:
                    seen.add(key)
                    found.append(c)

    return found


def extract_mercadolivre_native_coupons(html: str) -> list[CouponInfo]:
    """Extract Tier 1 native coupon badges from a Mercado Livre product page or card HTML."""
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    found: list[CouponInfo] = []
    seen: set[tuple] = set()

    selectors = (
        ".ui-pdp-promotions-pill-label",
        ".ui-pdp-coupons",
        ".ui-vpp-coupons",
        ".poly-component__coupons",
        ".andes-tag--coupon",
        "[class*='coupon']",
        "[class*='cupom']",
    )
    for sel in selectors:
        for el in soup.select(sel):
            txt = el.get_text(" ", strip=True)
            if not txt or len(txt) > 220:
                continue
            c = parse_coupon_from_text(
                txt,
                source="mercadolivre_on_page",
                require_coupon_keyword=True,
                is_checkbox=("aplicar cupom" in txt.lower()),
            )
            if c:
                key = (c.code, c.discount_type, c.discount_value)
                if key not in seen:
                    seen.add(key)
                    found.append(c)

    return found


def extract_kabum_native_coupons(html: str) -> list[CouponInfo]:
    """Extract Tier 1 native product promo tags from a KaBuM! product page or card HTML."""
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    found: list[CouponInfo] = []
    seen: set[tuple] = set()

    # 1. Check __NEXT_DATA__ for structured coupon/voucher fields
    script = soup.find("script", id="__NEXT_DATA__")
    if script and script.string:
        try:
            payload = json.loads(script.string)
            for item in _find_kabum_json_coupons(payload):
                key = (item.code, item.discount_type, item.discount_value)
                if key not in seen:
                    seen.add(key)
                    found.append(item)
        except json.JSONDecodeError:
            pass

    # 2. Check HTML promo tags / badges
    selectors = (
        "[class*='coupon']",
        "[class*='cupom']",
        "[class*='promoTag']",
        "[class*='voucher']",
        "[data-testid*='coupon']",
        "[data-testid*='cupom']",
    )
    for sel in selectors:
        for el in soup.select(sel):
            txt = el.get_text(" ", strip=True)
            if not txt or len(txt) > 220:
                continue
            c = parse_coupon_from_text(
                txt,
                source="kabum_on_page",
                require_coupon_keyword=True,
                is_checkbox=False,
            )
            if c:
                key = (c.code, c.discount_type, c.discount_value)
                if key not in seen:
                    seen.add(key)
                    found.append(c)

    return found


def _find_kabum_json_coupons(obj: Any, depth: int = 0) -> list[CouponInfo]:
    """Shallowly inspect KaBuM!'s __NEXT_DATA__ for native coupon objects."""
    if depth > 6:
        return []
    results: list[CouponInfo] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in ("coupon", "cupom", "voucher", "discountcoupon") and v:
                if isinstance(v, str):
                    c = parse_coupon_from_text(v, source="kabum_next_data", require_coupon_keyword=False)
                    if c:
                        results.append(c)
                elif isinstance(v, dict):
                    code = str(v.get("code") or v.get("name") or "").strip().upper() or None
                    pct = v.get("percentage") or v.get("discountPercentage")
                    flat = v.get("value") or v.get("discountValue") or v.get("amount")
                    min_sp = parse_brl_amount(v.get("minValue") or v.get("minSpend"))
                    max_d = parse_brl_amount(v.get("maxDiscount") or v.get("cap"))
                    if pct and isinstance(pct, (int, float)) and 1 <= float(pct) <= 90:
                        results.append(
                            CouponInfo(
                                code=code,
                                label=f"Cupom {code} ({int(pct)}% OFF)" if code else f"Cupom {int(pct)}% OFF",
                                discount_type=CouponDiscountType.PERCENT,
                                discount_value=float(pct),
                                max_discount=max_d,
                                min_spend=min_sp,
                                stacks_with_pix=True,
                                verification_tier=CouponVerificationTier.NATIVE_ON_PAGE,
                                verified=True,
                                source="kabum_next_data",
                                is_checkbox=code is None,
                            )
                        )
                    elif flat and parse_brl_amount(flat):
                        amt = parse_brl_amount(flat)
                        assert amt is not None
                        results.append(
                            CouponInfo(
                                code=code,
                                label=f"Cupom {code} ({format_brl(amt)} OFF)" if code else f"Cupom {format_brl(amt)} OFF",
                                discount_type=CouponDiscountType.FLAT,
                                discount_value=amt,
                                max_discount=max_d,
                                min_spend=min_sp,
                                stacks_with_pix=True,
                                verification_tier=CouponVerificationTier.NATIVE_ON_PAGE,
                                verified=True,
                                source="kabum_next_data",
                                is_checkbox=code is None,
                            )
                        )
            elif isinstance(v, (dict, list)):
                results.extend(_find_kabum_json_coupons(v, depth + 1))
    elif isinstance(obj, list):
        for item in obj[:25]:
            if isinstance(item, (dict, list)):
                results.extend(_find_kabum_json_coupons(item, depth + 1))
    return results


def extract_generic_store_native_coupons(html: str, source: str) -> list[CouponInfo]:
    """Extract Tier 1 native on-page coupon/promo tags for Brazilian stores (Pichau, Terabyte, Magalu, Carrefour, etc.)."""
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    found: list[CouponInfo] = []
    seen: set[tuple] = set()

    selectors = (
        "[class*='coupon' i]",
        "[class*='cupom' i]",
        "[class*='voucher' i]",
        "[class*='promo' i]",
        "[data-testid*='coupon' i]",
        "[data-testid*='cupom' i]",
        "[data-testid*='promo' i]",
        "[id*='cupom' i]",
        "[id*='coupon' i]",
    )
    for sel in selectors:
        for el in soup.select(sel):
            txt = el.get_text(" ", strip=True)
            if not txt or len(txt) > 220:
                continue
            c = parse_coupon_from_text(
                txt,
                source=source,
                require_coupon_keyword=True,
                is_checkbox=("aplicar cupom" in txt.lower()),
            )
            if c:
                key = (c.code, c.discount_type, c.discount_value)
                if key not in seen:
                    seen.add(key)
                    found.append(c)

    return found


def extract_native_coupons(store: StoreName, html: str) -> list[CouponInfo]:
    """Dispatch Tier 1 native on-page coupon extraction for the given store."""
    if store == StoreName.AMAZON:
        return extract_amazon_native_coupons(html)
    if store == StoreName.MERCADO_LIVRE:
        return extract_mercadolivre_native_coupons(html)
    if store == StoreName.KABUM:
        return extract_kabum_native_coupons(html)
    return extract_generic_store_native_coupons(html, source=f"{store.value}_on_page")
