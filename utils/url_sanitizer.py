from __future__ import annotations

import re
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from models import StoreName

# Strict official domain whitelist (exact root domains; subdomains validated safely)
ALLOWED_DOMAINS: dict[str, StoreName] = {
    "mercadolivre.com.br": StoreName.MERCADO_LIVRE,
    "amazon.com.br": StoreName.AMAZON,
    "kabum.com.br": StoreName.KABUM,
    "pichau.com.br": StoreName.PICHAU,
    "terabyteshop.com.br": StoreName.TERABYTESHOP,
    "magazineluiza.com.br": StoreName.MAGALU,
    "carrefour.com.br": StoreName.CARREFOUR,
    "fastshop.com.br": StoreName.FASTSHOP,
    "casasbahia.com.br": StoreName.CASASBAHIA,
    "pontofrio.com.br": StoreName.PONTOFRIO,
    "shopee.com.br": StoreName.SHOPEE,
    "aliexpress.com": StoreName.ALIEXPRESS,
    "aliexpress.com.br": StoreName.ALIEXPRESS,
}

# Disallowed tracking/redirect subdomains even on whitelisted roots
_BLOCKED_SUBDOMAINS = {
    "click1.mercadolivre.com.br",
    "click.mercadolivre.com.br",
    "aax-us-east.amazon.com.br",
}

# Query parameters to strip (affiliate, tracking, ad attribution, session noise)
_STRIP_PARAM_PREFIXES = (
    "utm_",
    "matt_",
    "pd_rd_",
    "pf_rd_",
    "af_",
    "mc_",
    "sp_",
    "c_",
)

_STRIP_PARAMS = {
    "tag",
    "ref",
    "ref_",
    "qid",
    "sr",
    "keywords",
    "dib",
    "dib_tag",
    "gclid",
    "fbclid",
    "yclid",
    "msclkid",
    "tracking_id",
    "pdp_filters",
    "position",
    "search_layout",
    "type",
    "sid",
    "polycard_client",
    "is_advertising",
    "click_id",
    "partner",
    "parceiro",
    "awc",
    "zanpid",
    "linkcode",
    "linkid",
    "camp",
    "creative",
    "creativeasin",
    "th",
    "psc",
    "crid",
    "sprefix",
    "dchild",
    "rnid",
    "s",
    "wid",
    "deal_print_id",
    "promotion_type",
}

_AMAZON_ASIN_RE = re.compile(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:[/?]|$)", re.IGNORECASE)
_AMAZON_REF_PATH_RE = re.compile(r"/ref=[^/?#]*", re.IGNORECASE)
_URL_PREFIX_RE = re.compile(r"^https?://", re.IGNORECASE)


def looks_like_url(text: str) -> bool:
    """Return True if the user input looks like a URL."""
    s = text.strip()
    if _URL_PREFIX_RE.match(s):
        return True
    lowered = s.lower()
    return any(
        lowered.startswith(f"www.{domain}") or lowered.startswith(domain)
        for domain in ALLOWED_DOMAINS
    )


def _match_allowed_domain(hostname: str) -> Optional[StoreName]:
    host = hostname.lower().rstrip(".")
    if not host or host in _BLOCKED_SUBDOMAINS:
        return None
    for root_domain, store in ALLOWED_DOMAINS.items():
        if host == root_domain or host.endswith(f".{root_domain}"):
            return store
    return None


def detect_store_from_url(url: str) -> Optional[StoreName]:
    """Identify the whitelisted StoreName for a given URL, or None if not whitelisted."""
    if not url:
        return None
    candidate = url.strip()
    if candidate.startswith("//"):
        candidate = f"https:{candidate}"
    elif not _URL_PREFIX_RE.match(candidate):
        candidate = f"https://{candidate}"
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if not parsed.hostname:
        return None
    return _match_allowed_domain(parsed.hostname)


def is_whitelisted_url(url: str) -> bool:
    """Return True only if URL belongs to a verified official Brazilian store domain."""
    return detect_store_from_url(url) is not None


def sanitize_url(url: str) -> Optional[str]:
    """Validate against strict HTTPS whitelist and strip affiliate/tracking parameters.

    Returns a clean HTTPS URL, or None if the URL is invalid or outside the whitelist.
    """
    if not url or not isinstance(url, str):
        return None

    candidate = url.strip()
    if candidate.startswith("//"):
        candidate = f"https:{candidate}"
    elif not _URL_PREFIX_RE.match(candidate):
        # Reject javascript:, data:, ftp:, etc.
        if ":" in candidate.split("/")[0]:
            return None
        candidate = f"https://{candidate}"

    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None

    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None

    store = _match_allowed_domain(parsed.hostname)
    if store is None:
        return None

    # Force HTTPS
    scheme = "https"
    netloc = parsed.hostname.lower()
    if parsed.port and parsed.port not in (80, 443):
        netloc = f"{netloc}:{parsed.port}"

    path = parsed.path or "/"

    # Store-specific canonicalization
    if store == StoreName.AMAZON:
        asin_match = _AMAZON_ASIN_RE.search(path)
        if asin_match:
            asin = asin_match.group(1).upper()
            return f"https://www.amazon.com.br/dp/{asin}"
        path = _AMAZON_REF_PATH_RE.sub("", path)

    # Filter out affiliate / tracking query parameters
    clean_params: list[tuple[str, str]] = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=False):
        k_lower = key.lower()
        if k_lower in _STRIP_PARAMS:
            continue
        if any(k_lower.startswith(prefix) for prefix in _STRIP_PARAM_PREFIXES):
            continue
        clean_params.append((key, value))

    # Mercado Livre product URLs (/MLB-... or /p/MLB...) don't need query params at all
    if store == StoreName.MERCADO_LIVRE and (
        "/p/MLB" in path or "MLB-" in path or "MLB" in path.split("/")[-1]
    ):
        clean_params = []

    # KaBuM! product URLs (/produto/12345/...) don't need query params
    if store == StoreName.KABUM and "/produto/" in path:
        clean_params = []

    # TerabyteShop, Carrefour, Magalu, Pichau, FastShop, Casas Bahia, Ponto Frio, Shopee product URLs
    if store == StoreName.TERABYTESHOP and "/produto/" in path:
        clean_params = []
    elif store == StoreName.MAGALU and "/p/" in path:
        clean_params = []
    elif store == StoreName.CARREFOUR and ("/produto/" in path or path.endswith("/p")):
        clean_params = []
    elif store == StoreName.PICHAU and path not in ("/", "/search") and not path.startswith("/search"):
        clean_params = []
    elif store in (StoreName.CASASBAHIA, StoreName.PONTOFRIO) and "/p/" in path:
        clean_params = []
    elif store == StoreName.FASTSHOP and path.endswith("/p"):
        clean_params = []
    elif store == StoreName.SHOPEE and "-i." in path:
        clean_params = []
    elif store == StoreName.ALIEXPRESS:
        m_ali = re.search(r"/item/(\d+)\.html", path, re.IGNORECASE)
        if m_ali:
            return f"https://pt.aliexpress.com/item/{m_ali.group(1)}.html"
        if "/item/" in path:
            clean_params = []

    clean_query = urlencode(clean_params)
    return urlunparse((scheme, netloc, path, "", clean_query, ""))
