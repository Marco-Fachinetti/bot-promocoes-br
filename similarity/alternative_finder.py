from __future__ import annotations

import re
import unicodedata
from typing import Optional

from models import ProductOffer, ProductSpec
from similarity.spec_extractor import detect_brand
from utils.brl_parser import format_brl

# Proprietary GPU / hardware sub-brand / series names to strip for brand-agnostic searches
_PROPRIETARY_SERIES = {
    "windforce", "eagle", "aorus", "gaming", "ventus", "mech", "suprim",
    "tuf", "rog", "strix", "dual", "phoenix", "twin", "edge", "verto",
    "ex", "sg", "1-click", "click", "oc", "challenger", "phantom",
    "pulse", "nitro", "hellhound", "fighter", "red", "devil", "swift",
    "qick", "merc", "proart", "aero", "trinity", "amp", "halo",
}

_STOPWORDS = {
    "de", "da", "do", "das", "dos", "para", "com", "em", "na", "no", "e", "ou",
    "a", "o", "as", "os", "um", "uma", "por", "ate", "até", "preto", "preta",
    "branco", "branca", "cinza", "prata", "vermelho", "azul", "original",
    "novo", "nova", "promocao", "oferta", "envio", "imediato", "nf", "garantia",
}


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def _norm_brand(brand: Optional[str]) -> str:
    if not brand:
        return ""
    return _strip_accents(brand).lower().strip()


def build_similar_query(spec: ProductSpec) -> str:
    """Build a brand-agnostic search query from a ProductSpec.

    Strips the original brand and proprietary model/SKU while keeping category
    and core technical/functional specifications.

    Examples:
        "Suporte Articulado ELG F80N" ->
            "suporte articulado monitor pistao a gas 17 a 35 polegadas"
        "Placa de Vídeo Gigabyte RTX 4060 Windforce 8GB" ->
            "placa de video rtx 4060 8gb"
    """
    cat = spec.category
    s = spec.specs

    # Category-aware clean brand-agnostic builders
    if cat == "suporte_monitor":
        parts = ["suporte"]
        mount = s.get("mount", "articulado")
        parts.append(mount)
        parts.append("monitor")
        if s.get("mechanism"):
            parts.append(s["mechanism"])
        if s.get("screen_size"):
            parts.append(s["screen_size"])
        return re.sub(r"\s+", " ", " ".join(parts)).strip()

    if cat == "placa_video":
        parts = ["placa de video"]
        if s.get("chipset"):
            parts.append(s["chipset"].lower())
        if s.get("vram"):
            # Keep just "8gb" (not necessarily GDDR6X) for wider cross-brand recall
            vram_simple = s["vram"].split()[0].lower()
            parts.append(vram_simple)
        return re.sub(r"\s+", " ", " ".join(parts)).strip()

    if cat == "monitor":
        parts = ["monitor"]
        if s.get("screen_size"):
            parts.append(s["screen_size"].replace('"', " polegadas"))
        if s.get("refresh_rate"):
            parts.append(s["refresh_rate"].lower())
        if s.get("panel"):
            parts.append(s["panel"].lower())
        if s.get("resolution"):
            parts.append(s["resolution"].lower())
        return re.sub(r"\s+", " ", " ".join(parts)).strip()

    # Generic fallback: strip brand, model code, and proprietary series from normalized title
    text = spec.normalized_title or spec.raw_input
    if spec.brand:
        text = re.sub(
            r"(?<![A-Za-z0-9])" + re.escape(spec.brand) + r"(?![A-Za-z0-9])",
            " ",
            text,
            flags=re.IGNORECASE,
        )
    if spec.model:
        text = re.sub(
            r"(?<![A-Za-z0-9])" + re.escape(spec.model) + r"(?![A-Za-z0-9])",
            " ",
            text,
            flags=re.IGNORECASE,
        )

    tokens = re.findall(r"[A-Za-zÀ-ÿ0-9\"'/+-]+", text)
    kept: list[str] = []
    for tok in tokens:
        t_ascii = _strip_accents(tok).lower().strip("-/+")
        if not t_ascii or len(t_ascii) <= 1:
            continue
        if t_ascii in _PROPRIETARY_SERIES:
            continue
        # Drop SKU-like codes (e.g., A02V2N, 910-005469)
        if re.match(r"^[a-z]{1,3}\d{3,}[a-z0-9]*$", t_ascii) and not re.match(r"^\d+(gb|tb|hz|w|kg|mm)$", t_ascii):
            continue
        kept.append(tok)

    # Append extracted spec tokens that might not be in the stripped title
    joined_lower = _strip_accents(" ".join(kept)).lower()
    for sp_val in spec.spec_tokens:
        if _strip_accents(sp_val).lower() not in joined_lower:
            kept.append(sp_val)

    # Cap length to keep search engine queries crisp (max ~10 tokens)
    query = " ".join(kept[:10])
    return re.sub(r"\s+", " ", query).strip() or spec.normalized_title


def _tokenize_for_similarity(text: str) -> set[str]:
    norm = _strip_accents(text).lower()
    raw_tokens = re.findall(r"[a-z0-9]+", norm)
    return {t for t in raw_tokens if len(t) >= 2 and t not in _STOPWORDS}


def _compute_similarity_score(offer: ProductOffer, original_spec: ProductSpec, similar_query: str) -> float:
    """Compute a 0.0 - 1.0 functional similarity score between an offer and the original spec."""
    target_tokens = _tokenize_for_similarity(similar_query)
    for sp in original_spec.spec_tokens:
        target_tokens.update(_tokenize_for_similarity(sp))

    # Remove original brand/model from target tokens so alternatives aren't penalized for different brand
    if original_spec.brand:
        target_tokens -= _tokenize_for_similarity(original_spec.brand)
    if original_spec.model:
        target_tokens -= _tokenize_for_similarity(original_spec.model)

    offer_tokens = _tokenize_for_similarity(offer.title)
    for sp in offer.extracted_specs:
        offer_tokens.update(_tokenize_for_similarity(sp))

    if not target_tokens or not offer_tokens:
        return 0.5

    overlap = target_tokens & offer_tokens
    recall = len(overlap) / max(len(target_tokens), 1)

    # Bonus for key category functional matches
    bonus = 0.0
    offer_norm = _strip_accents(offer.title).lower()
    if original_spec.category == "suporte_monitor":
        if "pistao" in offer_norm:
            bonus += 0.15
        if "articulado" in offer_norm:
            bonus += 0.10
        if "vesa" in offer_norm:
            bonus += 0.05
    elif original_spec.category == "placa_video":
        chip = (original_spec.specs.get("chipset") or "").lower()
        if chip and chip in offer_norm:
            bonus += 0.25

    return round(min(1.0, recall * 0.85 + bonus), 2)


def rank_similar_offers(
    offers: list[ProductOffer],
    original_spec: ProductSpec,
    similar_query: str,
    *,
    include_same_brand: bool = False,
) -> list[ProductOffer]:
    """Filter out original brand (unless toggled), score spec similarity, compute savings, and rank."""
    orig_brand_norm = _norm_brand(original_spec.brand)
    ref_price = original_spec.reference_price

    ranked: list[ProductOffer] = []
    for offer in offers:
        # Detect offer brand if not already set
        if not offer.brand:
            offer.brand = detect_brand(offer.title)

        offer_brand_norm = _norm_brand(offer.brand)

        # Exclude original brand when include_same_brand is False
        if not include_same_brand and orig_brand_norm:
            if offer_brand_norm and offer_brand_norm == orig_brand_norm:
                continue
            # Also check if original brand appears directly in the offer title
            title_norm = _strip_accents(offer.title).lower()
            if re.search(rf"(?<![a-z0-9]){re.escape(orig_brand_norm)}(?![a-z0-9])", title_norm):
                continue

        score = _compute_similarity_score(offer, original_spec, similar_query)
        offer.similarity_score = score

        eff_price = offer.effective_final_price
        if ref_price and eff_price:
            savings = round(ref_price - eff_price, 2)
            offer.savings_vs_original = savings
            if savings > 0.01:
                offer.savings_label = f"{format_brl(savings)} cheaper than original"
            elif savings < -0.01:
                offer.savings_label = f"{format_brl(abs(savings))} more than original"
            else:
                offer.savings_label = "Same price as original"

        ranked.append(offer)

    # Sort by strong similarity first (bucketed into high/med/low), then lowest Final Verified Price
    def _sort_key(o: ProductOffer) -> tuple[int, float, float]:
        sc = o.similarity_score or 0.0
        # Bucket similarity so close specs compete on price
        if sc >= 0.55:
            tier = 0
        elif sc >= 0.35:
            tier = 1
        else:
            tier = 2
        price = o.effective_final_price if o.effective_final_price is not None else 999999.0
        return (tier, price, -sc)

    ranked.sort(key=_sort_key)
    return ranked
