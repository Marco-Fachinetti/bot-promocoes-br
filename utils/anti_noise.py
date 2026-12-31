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


_QUERY_STOPWORDS = frozenset({
    "de", "da", "do", "das", "dos", "para", "pra", "com", "sem", "em",
    "no", "na", "nos", "nas", "por", "um", "uma", "uns", "umas", "a",
    "o", "as", "os", "e", "ou", "ao", "aos",
})

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def extract_query_tokens(query: str) -> list[str]:
    """Extract normalized significant keyword tokens from a search query."""
    norm = _normalize_text(query)
    tokens = [
        tok for tok in _TOKEN_RE.findall(norm)
        if tok not in _QUERY_STOPWORDS and (len(tok) >= 2 or tok.isdigit())
    ]
    # Preserve order while deduplicating
    seen: set[str] = set()
    unique: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.add(tok)
            unique.append(tok)
    return unique


def compute_keyword_relevance(title: str, query: str) -> tuple[int, int, float]:
    """Score how closely `title` matches the full keyword `query`.

    Returns:
        (tier, exact_phrase_hit, match_ratio)
        - tier 3: Full exact match — ALL significant query keywords appear in title
        - tier 2: Strong partial match — >= 60% of keywords match (and >= 2 tokens)
        - tier 1: Weak/generic match — only 1 token or < 60% matched
        - tier 0: Irrelevant — 0 query keywords matched
    """
    q_tokens = extract_query_tokens(query)
    if not q_tokens:
        return (3, 0, 1.0)

    norm_title = _normalize_text(title)
    title_tokens = set(_TOKEN_RE.findall(norm_title))
    compact_title = re.sub(r"[^a-z0-9]+", "", norm_title)

    matched = 0
    for tok in q_tokens:
        if tok in title_tokens:
            matched += 1
        elif len(tok) >= 3 and tok in compact_title:
            # Matches concatenated model codes like "rtx4060" or "f80n"
            matched += 1

    ratio = matched / len(q_tokens)

    # Check if the contiguous normalized query phrase (or last 2 tokens, e.g. "razer huntsman") appears
    norm_query = " ".join(q_tokens)
    exact_phrase = 1 if (len(q_tokens) >= 2 and norm_query in norm_title) else 0
    if not exact_phrase and len(q_tokens) >= 2:
        tail_phrase = " ".join(q_tokens[-2:])
        if tail_phrase in norm_title:
            exact_phrase = 1

    if matched == len(q_tokens):
        tier = 3
    elif matched >= 2 and ratio >= 0.6:
        tier = 2
    elif matched >= 1:
        tier = 1
    else:
        tier = 0

    return (tier, exact_phrase, round(ratio, 4))


def exact_match_sort_key(offer: ProductOffer, query: str) -> tuple[int, int, float, float]:
    """Sort key that strictly prioritizes full keyword matches, then lowest Final Verified Price."""
    tier, exact_phrase, ratio = compute_keyword_relevance(offer.title, query)
    price = offer.effective_final_price if offer.effective_final_price is not None else 999999.0
    return (-tier, -exact_phrase, -ratio, price)


def filter_offers(
    offers: list[ProductOffer],
    query: str,
    *,
    max_price: Optional[float] = None,
    official_only: bool = False,
    reference_price: Optional[float] = None,
    enable_outlier_filter: bool = True,
    enforce_keyword_relevance: bool = False,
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

    # Stage 1.5: Exact keyword relevance filtering (for keyword Exact Product searches)
    if enforce_keyword_relevance and len(extract_query_tokens(query)) >= 2:
        scored = [(o, compute_keyword_relevance(o.title, query)) for o in market_valid]
        max_tier = max(sc[0] for _, sc in scored)
        if max_tier >= 3:
            # We have genuine full-keyword matches: drop weak single-word generic noise (tier 0 & 1)
            min_allowed_tier = 2
        elif max_tier == 2:
            # No full match, keep strong partial matches and drop single-word noise
            min_allowed_tier = 2
        else:
            # Only weak matches exist: drop completely irrelevant (tier 0)
            min_allowed_tier = 1

        rel_valid: list[ProductOffer] = []
        for o, (tier, _phrase, _ratio) in scored:
            if tier >= min_allowed_tier:
                rel_valid.append(o)
            else:
                filtered_out += 1
        market_valid = rel_valid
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
