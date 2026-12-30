from __future__ import annotations

import re
import statistics
import unicodedata
from typing import Optional

from models import ProductOffer, SellerTier

# Out-of-stock phrases in Brazilian e-commerce
_OUT_OF_STOCK_PHRASES = (
    "indisponivel",
    "esgotado",
    "sem estoque",
    "fora de estoque",
    "avise-me quando chegar",
    "avise-me",
    "produto indisponivel",
    "atualmente indisponivel",
    "nao disponivel",
)

# Accessory / spare-part terms that commonly pollute searches for main products
_ACCESSORY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("parafuso", re.compile(r"\b(?:kit\s*(?:de\s*)?)?parafusos?\b", re.IGNORECASE)),
    ("kit fixacao", re.compile(r"\bkit\s*(?:de\s*)?(?:fixacao|montagem|instalacao|buchas?)\b", re.IGNORECASE)),
    ("arruela", re.compile(r"\b(?:arruelas?|buchas?\s*e\s*parafusos?)\b", re.IGNORECASE)),
    ("suporte gpu", re.compile(r"\b(?:suporte|apoio)\s*(?:para\s*|de\s*)?(?:placa\s*de\s*video|gpu|vga)\b|\banti[\s-]?sag\b", re.IGNORECASE)),
    ("adaptador vesa", re.compile(r"\b(?:adaptador|placa\s*adaptadora|chapa\s*adaptadora)\s*vesa\b", re.IGNORECASE)),
    ("peca reposicao", re.compile(r"\b(?:peca\s*de\s*reposicao|reposicao|avulso|avulsa)\b", re.IGNORECASE)),
    ("capa/pelicula", re.compile(r"\b(?:capinha|capa\s*protetora|pelicula|adesivo|skin|case\s*para)\b", re.IGNORECASE)),
    ("cabo/extensor", re.compile(r"\b(?:cabo\s*(?:hdmi|displayport|usb|forca|riser|extensor)|extensor\s*(?:pci|riser)|adaptador\s*(?:hdmi|vga|dvi))\b", re.IGNORECASE)),
    ("pasta termica", re.compile(r"\b(?:pasta\s*termica|thermal\s*pad|almofada\s*termica)\b", re.IGNORECASE)),
    ("organizador", re.compile(r"\b(?:organizador\s*de\s*cabos?|canaleta|presilha|clipe)\b", re.IGNORECASE)),
    ("caixa vazia", re.compile(r"\b(?:caixa\s*vazia|somente\s*caixa|apenas\s*caixa|manual\s*original)\b", re.IGNORECASE)),
    ("rodinha/rodizio", re.compile(r"\b(?:rodinhas?|rodizios?|kit\s*rodinhas?)\b", re.IGNORECASE)),
    ("bandeja", re.compile(r"\b(?:bandeja\s*(?:para\s*)?notebook|suporte\s*bandeja)\b", re.IGNORECASE)),
    ("chave allen", re.compile(r"\bchave\s*allen\b", re.IGNORECASE)),
    ("tampa/ponteira", re.compile(r"\b(?:tampa\s*acabamento|ponteira\s*plastica)\b", re.IGNORECASE)),
]


def _normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    ascii_text = "".join(c for c in nfkd if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", ascii_text.lower()).strip()


def is_out_of_stock(text: Optional[str]) -> bool:
    """Return True if the listing text indicates the product is out of stock."""
    if not text:
        return False
    norm = _normalize_text(text)
    return any(phrase in norm for phrase in _OUT_OF_STOCK_PHRASES)


def is_accessory_noise(title: str, query: str) -> bool:
    """Return True if `title` looks like a cheap accessory/spare part when `query` is for a main product.

    Examples:
        query="RTX 4060", title="Suporte para Placa de Vídeo GPU RTX 4060" -> True
        query="Suporte Articulado ELG F80N", title="Kit Parafusos VESA para Suporte ELG F80N" -> True
        query="Kit Parafusos VESA", title="Kit Parafusos VESA M4" -> False (user explicitly asked for it)
    """
    norm_title = _normalize_text(title)
    norm_query = _normalize_text(query)

    for _label, pattern in _ACCESSORY_PATTERNS:
        if pattern.search(norm_title) and not pattern.search(norm_query):
            # Special case: if user searched for a GPU (e.g. "RTX 4060") and title starts with "suporte"
            return True

    # Extra guard: if query is a GPU/hardware model (RTX, GTX, RX, Ryzen, Core i5/i7) and title starts with "suporte "
    if re.search(r"\b(?:rtx|gtx|rx\s*\d|ryzen|core\s*i[3579]|geforce|radeon)\b", norm_query):
        if re.match(r"^(?:suporte|apoio|base|cabo|adaptador|cooler\s*fan|fan|ventoinha|backplate)\b", norm_title):
            if not re.search(r"\b(?:suporte|apoio|cabo|adaptador|cooler|fan|backplate)\b", norm_query):
                return True

    return False


def filter_offers(
    offers: list[ProductOffer],
    query: str,
    *,
    max_price: Optional[float] = None,
    official_only: bool = False,
    reference_price: Optional[float] = None,
    enable_outlier_filter: bool = True,
) -> tuple[list[ProductOffer], int]:
    """Filter out unavailable, accessory-noise, price-outlier, and non-matching offers.

    Returns:
        (kept_offers, filtered_out_count)
    """
    kept: list[ProductOffer] = []
    filtered_out = 0

    # Stage 1: Stock, valid price, and accessory noise (compute market baseline before UI filters)
    market_valid: list[ProductOffer] = []
    for offer in offers:
        price = offer.price.effective_price
        if not offer.in_stock:
            filtered_out += 1
            continue
        if price is None or price <= 0:
            filtered_out += 1
            continue
        if is_accessory_noise(offer.title, query):
            filtered_out += 1
            continue
        market_valid.append(offer)

    if not market_valid:
        return [], filtered_out

    # Stage 2: Statistical low-price outlier filter anchored on full market_valid prices
    low_cutoff: Optional[float] = None
    if enable_outlier_filter:
        prices = sorted(
            o.price.effective_price for o in market_valid if o.price.effective_price is not None
        )
        anchor_price: Optional[float] = None
        if reference_price and reference_price > 0:
            anchor_price = reference_price
        elif len(prices) >= 3:
            # Use upper-middle median so a couple of cheap accessories don't drag the median down
            upper_slice = prices[len(prices) // 4 :]
            anchor_price = statistics.median(upper_slice)
        elif len(prices) == 2 and prices[1] >= prices[0] * 5:
            anchor_price = prices[1]

        if anchor_price:
            low_cutoff = anchor_price * 0.25

    # Stage 3: Apply outlier cutoff + user filters (official_only, max_price)
    for offer in market_valid:
        price = offer.price.effective_price or 0.0
        if low_cutoff is not None and price < low_cutoff:
            filtered_out += 1
            continue
        if official_only and offer.seller_tier != SellerTier.OFFICIAL_1P:
            filtered_out += 1
            continue
        if max_price is not None and price > max_price:
            filtered_out += 1
            continue
        kept.append(offer)

    return kept, filtered_out
