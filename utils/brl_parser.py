from __future__ import annotations

import re
from typing import Optional

from models import PriceInfo

# Matches Brazilian currency numbers such as:
# "R$ 3.499,90", "R$189,00", "3.499,90", "1.200", "189,90"
_BRL_NUMBER_RE = re.compile(
    r"(?:R\$\s*)?(\d{1,3}(?:\.\d{3})+,\d{2}|\d+,\d{2}|\d{1,3}(?:\.\d{3})+(?!\d)|\d+(?:\.\d{2})?)"
)

_PIX_PATTERNS = [
    re.compile(
        r"R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)\s*(?:à\s*vista|a\s*vista)?\s*(?:no\s*pix|via\s*pix|com\s*desconto\s*no\s*pix|no\s*boleto)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:no\s*pix|via\s*pix|à\s*vista\s*no\s*pix|à\s*vista)\s*(?:por|:)?\s*R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)",
        re.IGNORECASE,
    ),
]

_INSTALLMENT_RE = re.compile(
    r"(?:em\s*(?:at[eé]\s*)?)?(\d{1,2})\s*x\s*(?:de\s*)?R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)(?:\s*(sem\s*juros|s/\s*juros|com\s*juros))?",
    re.IGNORECASE,
)


def parse_brl_amount(text: Optional[str | float | int]) -> Optional[float]:
    """Parse a Brazilian Real (BRL) monetary string into a float.

    Examples:
        "R$ 3.499,90" -> 3499.9
        "R$ 189,00"   -> 189.0
        "1.200"       -> 1200.0
        "299.90"      -> 299.9
    """
    if text is None:
        return None
    if isinstance(text, (int, float)):
        val = float(text)
        return round(val, 2) if val > 0 else None

    cleaned = str(text).strip()
    if not cleaned:
        return None

    # Normalize non-breaking spaces
    cleaned = cleaned.replace("\xa0", " ").strip()

    match = _BRL_NUMBER_RE.search(cleaned)
    if not match:
        return None

    num_str = match.group(1)

    if "," in num_str:
        # Standard BR format: dots are thousands separators, comma is decimal
        normalized = num_str.replace(".", "").replace(",", ".")
    elif "." in num_str:
        parts = num_str.split(".")
        # If the last segment has 3 digits (e.g. "1.200" or "3.499"), it's a thousands separator
        if len(parts[-1]) == 3 and all(len(p) <= 3 for p in parts):
            normalized = "".join(parts)
        else:
            normalized = num_str
    else:
        normalized = num_str

    try:
        value = float(normalized)
        return round(value, 2) if value > 0 else None
    except ValueError:
        return None


def parse_price_info(
    raw_text: Optional[str] = None,
    *,
    pix_price: Optional[float] = None,
    regular_price: Optional[float] = None,
    original_price: Optional[float] = None,
    installment_count: Optional[int] = None,
    installment_value: Optional[float] = None,
    interest_free: Optional[bool] = None,
) -> PriceInfo:
    """Build a structured PriceInfo from raw Brazilian pricing text and/or explicit values."""
    text = (raw_text or "").replace("\xa0", " ").strip()

    detected_pix = pix_price
    detected_regular = regular_price
    detected_count = installment_count
    detected_inst_val = installment_value
    detected_interest_free = bool(interest_free) if interest_free is not None else False

    if text:
        # 1. Extract explicit PIX / cash price
        if detected_pix is None:
            for pattern in _PIX_PATTERNS:
                m = pattern.search(text)
                if m:
                    detected_pix = parse_brl_amount(m.group(1))
                    if detected_pix:
                        break

        # 2. Extract installment plan ("10x de R$ 19,90 sem juros")
        if detected_count is None or detected_inst_val is None:
            m_inst = _INSTALLMENT_RE.search(text)
            if m_inst:
                detected_count = int(m_inst.group(1))
                detected_inst_val = parse_brl_amount(m_inst.group(2))
                juros_tag = (m_inst.group(3) or "").lower()
                if "sem" in juros_tag or "s/" in juros_tag:
                    detected_interest_free = True
                elif "sem juros" in text.lower() or "s/ juros" in text.lower():
                    detected_interest_free = True

        # 3. Fallback regular price from first R$ value if still missing
        if detected_regular is None and detected_pix is None:
            detected_regular = parse_brl_amount(text)

    installment_total: Optional[float] = None
    if detected_count and detected_inst_val:
        installment_total = round(detected_count * detected_inst_val, 2)

    # If we have regular_price and installment_total is missing or regular_price is missing
    if detected_regular is None and installment_total is not None and detected_interest_free:
        detected_regular = installment_total

    # If only regular_price is known (e.g., standard checkout), keep pix_price as None unless explicit
    # (effective_price property handles choosing the best available price)
    if original_price is not None and detected_regular is not None and original_price <= detected_regular:
        original_price = None

    return PriceInfo(
        pix_price=detected_pix,
        regular_price=detected_regular,
        original_price=original_price,
        installment_count=detected_count,
        installment_value=detected_inst_val,
        installment_total=installment_total,
        interest_free=detected_interest_free,
        raw_price_text=text or None,
    )


def format_brl(value: Optional[float]) -> str:
    """Format float to Brazilian currency string: 3499.9 -> 'R$ 3.499,90'."""
    if value is None:
        return "—"
    formatted = f"{value:,.2f}"
    # Swap US separators to BR separators
    formatted = formatted.replace(",", "_").replace(".", ",").replace("_", ".")
    return f"R$ {formatted}"
