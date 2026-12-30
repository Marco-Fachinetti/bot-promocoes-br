from .spec_extractor import (
    KNOWN_BRANDS,
    detect_brand,
    extract_spec_from_html,
    extract_spec_from_text,
)
from .alternative_finder import (
    build_similar_query,
    rank_similar_offers,
)

__all__ = [
    "KNOWN_BRANDS",
    "build_similar_query",
    "detect_brand",
    "extract_spec_from_html",
    "extract_spec_from_text",
    "rank_similar_offers",
]
