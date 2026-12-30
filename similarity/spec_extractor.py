from __future__ import annotations

import json
import re
import unicodedata
from typing import Optional

from bs4 import BeautifulSoup

from models import ProductSpec
from utils.brl_parser import parse_brl_amount

# Known brands in Brazilian e-commerce (longest multi-word names first for greedy matching)
KNOWN_BRANDS: list[str] = sorted(
    [
        "ELG",
        "North Bayou",
        "NB",
        "Brasforma",
        "Pix",
        "Zinnia",
        "Husky",
        "KBM!",
        "KBM",
        "Pichau",
        "Rise Mode",
        "SuperFrame",
        "Mancer",
        "Tomate",
        "Multilaser",
        "Multi",
        "ASUS",
        "MSI",
        "Gigabyte",
        "Galax",
        "Zotac",
        "PNY",
        "Palit",
        "Gainward",
        "INNO3D",
        "ASRock",
        "Sapphire",
        "PowerColor",
        "XFX",
        "NVIDIA",
        "AMD",
        "Intel",
        "LG",
        "Samsung",
        "Dell",
        "AOC",
        "Acer",
        "BenQ",
        "Philips",
        "Lenovo",
        "HP",
        "Logitech",
        "Razer",
        "HyperX",
        "Corsair",
        "Redragon",
        "Fifine",
        "JBL",
        "Sony",
        "Apple",
        "Xiaomi",
        "Motorola",
        "Kingston",
        "Western Digital",
        "WD",
        "Seagate",
        "Crucial",
        "XPG",
        "Adata",
        "SanDisk",
        "Cooler Master",
        "DeepCool",
        "NZXT",
        "Lian Li",
        "Thermaltake",
        "EVGA",
        "Seasonic",
        "Pcyes",
        "Vinik",
        "C3Tech",
        "Havit",
        "Motospeed",
        "Keychron",
        "Akko",
        "Attack Shark",
        "Elements",
        "DT3",
        "ThunderX3",
        "DXRacer",
        "Flexform",
        "Comfy",
        "Targus",
        "Baseus",
        "Ugreen",
        "Anker",
        "TP-Link",
        "Intelbras",
        "Tenda",
        "Mercusys",
        "D-Link",
        "Ubiquiti",
        "Epson",
        "Canon",
        "Brother",
        "Electrolux",
        "Brastemp",
        "Consul",
        "Mondial",
        "Arno",
        "Philco",
        "Britania",
        "Midea",
        "Oster",
        "Nespresso",
        "Tramontina",
        "Stanley",
        "SBTI",
        "Vention",
        "Exbom",
        "Knup",
        "Bright",
        "Sumay",
        "Aitek",
        "Sora",
        "Fixatek",
        "Loctek",
        "Brateck",
        "ONKRON",
    ],
    key=len,
    reverse=True,
)

# Brand aliases normalized to canonical name
_BRAND_ALIASES: dict[str, str] = {
    "nb": "North Bayou",
    "north bayou": "North Bayou",
    "kbm": "KBM!",
    "kbm!": "KBM!",
    "wd": "Western Digital",
    "western digital": "Western Digital",
    "multi": "Multilaser",
    "multilaser": "Multilaser",
}

# Known popular models -> default functional spec enrichment when user passes a terse name
_KNOWN_MODEL_SPECS: dict[str, dict[str, str]] = {
    "f80n": {
        "category": "suporte_monitor",
        "mechanism": "pistão a gás",
        "mount": "articulado de mesa",
        "screen_size": "17 a 35 polegadas",
        "vesa": "VESA 75x75 / 100x100",
        "load": "2kg a 9kg",
    },
    "f160n": {
        "category": "suporte_monitor",
        "mechanism": "pistão a gás",
        "mount": "articulado duplo de mesa",
        "screen_size": "17 a 27 polegadas",
        "vesa": "VESA 75x75 / 100x100",
        "load": "2kg a 9kg",
    },
    "f80": {
        "category": "suporte_monitor",
        "mechanism": "pistão a gás",
        "mount": "articulado de mesa",
        "screen_size": "17 a 30 polegadas",
        "vesa": "VESA 75x75 / 100x100",
        "load": "2kg a 9kg",
    },
}

_EAN_RE = re.compile(r"\b(\d{13}|\d{12}|\d{8})\b")
_SCREEN_RANGE_RE = re.compile(
    r"(?:de\s*)?(\d{2})\s*(?:[\"”']|pol(?:egadas?)?)?\s*(?:a|até|-|–)\s*(\d{2})\s*(?:[\"”']|pol(?:egadas?)?)",
    re.IGNORECASE,
)
_SINGLE_SCREEN_RE = re.compile(r"\b(\d{2}(?:\.\d)?)\s*(?:[\"”']|pol(?:egadas?)?)\b", re.IGNORECASE)
_VESA_RE = re.compile(r"vesa\s*(\d{2,3}\s*x\s*\d{2,3}(?:\s*(?:/|e|a)\s*\d{2,3}\s*x\s*\d{2,3})?)", re.IGNORECASE)
_LOAD_RANGE_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(?:kg)?\s*(?:a|até|-|–)\s*(\d+(?:[.,]\d+)?)\s*kg",
    re.IGNORECASE,
)
_MAX_LOAD_RE = re.compile(r"(?:at[eé]|suporta|carga(?:\s*m[aá]xima)?)\s*(\d+(?:[.,]\d+)?)\s*kg", re.IGNORECASE)
_VRAM_RE = re.compile(r"\b(\d{1,2})\s*gb\s*(gddr\d+x?)?\b", re.IGNORECASE)
_GPU_CHIP_RE = re.compile(
    r"\b((?:rtx|gtx)\s*\d{4}(?:\s*(?:ti|super))*|rx\s*\d{4}(?:\s*(?:xt|xtx|gre))*|arc\s*[ab]\d{3})\b",
    re.IGNORECASE,
)
_REFRESH_RE = re.compile(r"\b(\d{2,3})\s*hz\b", re.IGNORECASE)
_CAPACITY_RE = re.compile(r"\b(\d{1,4})\s*(tb|gb)\b", re.IGNORECASE)
_WATTAGE_RE = re.compile(r"\b(\d{3,4})\s*w\b", re.IGNORECASE)

# Alphanumeric proprietary model token (e.g., F80N, F160N, FH8N, A02V2N, G502, B550M)
_MODEL_CODE_RE = re.compile(r"\b([A-Z]{1,4}[-]?\d{2,5}[A-Z0-9-]{0,5})\b")
_NON_MODEL_TOKENS = {
    "RTX", "GTX", "VESA", "HDMI", "USB", "DDR4", "DDR5", "GDDR6", "GDDR6X",
    "NVME", "SATA", "PCI", "PCIE", "SSD", "HDD", "LED", "IPS", "OLED", "QHD",
    "UHD", "FHD", "RGB", "ARGB", "WIFI", "DPI", "FPS", "RPM", "BTU", "PIX",
    "100X100", "75X75", "144HZ", "165HZ", "180HZ", "240HZ", "60HZ", "75HZ",
    "1080P", "1440P", "2160P", "16GB", "8GB", "12GB", "32GB", "500GB", "1TB", "2TB",
    "650W", "750W", "850W", "500W", "600W", "2KG", "9KG", "10KG",
}


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def detect_brand(text: str) -> Optional[str]:
    """Detect a known brand name from a product title or query."""
    if not text:
        return None
    norm = _strip_accents(text)
    for brand in KNOWN_BRANDS:
        brand_ascii = _strip_accents(brand)
        # Word-boundary match (case-insensitive)
        pattern = r"(?<![A-Za-z0-9])" + re.escape(brand_ascii) + r"(?![A-Za-z0-9])"
        if re.search(pattern, norm, re.IGNORECASE):
            return _BRAND_ALIASES.get(brand_ascii.lower(), brand)
    return None


def _detect_category(norm_text: str) -> Optional[str]:
    lower = norm_text.lower()
    if any(k in lower for k in ("suporte articulado", "pistao a gas", "suporte de mesa", "suporte para monitor", "suporte monitor", "f80n", "f160n")):
        return "suporte_monitor"
    if _GPU_CHIP_RE.search(lower) or "placa de video" in lower:
        return "placa_video"
    if "monitor" in lower and not "suporte" in lower:
        return "monitor"
    if "ssd" in lower or "nvme" in lower:
        return "ssd"
    if "memoria ram" in lower or "ddr4" in lower or "ddr5" in lower:
        return "memoria_ram"
    if "teclado" in lower:
        return "teclado"
    if "mouse" in lower:
        return "mouse"
    if "headset" in lower or "fone" in lower:
        return "headset"
    if "cadeira" in lower:
        return "cadeira"
    if "fonte" in lower and _WATTAGE_RE.search(lower):
        return "fonte"
    if "notebook" in lower or "laptop" in lower:
        return "notebook"
    return None


def _extract_model_code(text: str, brand: Optional[str]) -> Optional[str]:
    # Check known model keys first
    lower_tokens = re.findall(r"[a-z0-9-]+", text.lower())
    for tok in lower_tokens:
        if tok in _KNOWN_MODEL_SPECS:
            return tok.upper()

    for m in _MODEL_CODE_RE.finditer(text.upper()):
        candidate = m.group(1)
        if candidate in _NON_MODEL_TOKENS:
            continue
        if brand and candidate == brand.upper():
            continue
        # Skip GPU chipset numbers like 4060
        if re.match(r"^(?:RTX|GTX|RX)\d+$", candidate):
            continue
        # Skip screen ranges or VESA sizes
        if re.match(r"^\d+X\d+$", candidate):
            continue
        return candidate
    return None


def extract_spec_from_text(
    text: str,
    *,
    reference_price: Optional[float] = None,
    source_url: Optional[str] = None,
    explicit_brand: Optional[str] = None,
    explicit_ean: Optional[str] = None,
) -> ProductSpec:
    """Extract normalized title, brand, model, EAN, category, and functional specs from text."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    norm = _strip_accents(cleaned)
    lower = norm.lower()

    brand = explicit_brand or detect_brand(cleaned)
    model = _extract_model_code(cleaned, brand)
    category = _detect_category(norm)

    ean = explicit_ean
    if not ean:
        ean_m = _EAN_RE.search(cleaned)
        if ean_m and len(ean_m.group(1)) == 13:
            ean = ean_m.group(1)

    specs: dict[str, str] = {}
    spec_tokens: list[str] = []

    # Enrich from known model table if matched
    if model and model.lower() in _KNOWN_MODEL_SPECS:
        known = _KNOWN_MODEL_SPECS[model.lower()]
        if not category:
            category = known.get("category")
        for k, v in known.items():
            if k != "category":
                specs[k] = v

    # Category-specific functional spec extraction
    if category == "suporte_monitor" or "suporte" in lower:
        if "pistao a gas" in lower or "pistao" in lower:
            specs["mechanism"] = "pistão a gás"
        if "duplo" in lower or "2 monitores" in lower or "dois monitores" in lower:
            specs["mount"] = "articulado duplo"
        elif "articulado" in lower:
            specs.setdefault("mount", "articulado")
        if "mesa" in lower:
            specs["fixation"] = "de mesa"
        elif "parede" in lower:
            specs["fixation"] = "de parede"

        m_range = _SCREEN_RANGE_RE.search(cleaned)
        if m_range:
            specs["screen_size"] = f"{m_range.group(1)} a {m_range.group(2)} polegadas"

        m_vesa = _VESA_RE.search(cleaned)
        if m_vesa:
            specs["vesa"] = f"VESA {m_vesa.group(1).replace(' ', '')}"

        m_load = _LOAD_RANGE_RE.search(cleaned)
        if m_load:
            specs["load"] = f"{m_load.group(1)}kg a {m_load.group(2)}kg"
        else:
            m_max_load = _MAX_LOAD_RE.search(cleaned)
            if m_max_load:
                specs["load"] = f"até {m_max_load.group(1)}kg"

    elif category == "placa_video":
        m_chip = _GPU_CHIP_RE.search(lower)
        if m_chip:
            specs["chipset"] = re.sub(r"\s+", " ", m_chip.group(1).upper())
        m_vram = _VRAM_RE.search(lower)
        if m_vram:
            vram = f"{m_vram.group(1)}GB"
            if m_vram.group(2):
                vram += f" {m_vram.group(2).upper()}"
            specs["vram"] = vram
        if "triple fan" in lower or "3 fans" in lower:
            specs["cooling"] = "Triple Fan"
        elif "dual fan" in lower or "2 fans" in lower:
            specs["cooling"] = "Dual Fan"

    elif category == "monitor":
        m_inch = _SINGLE_SCREEN_RE.search(cleaned)
        if m_inch:
            specs["screen_size"] = f'{m_inch.group(1)}"'
        m_hz = _REFRESH_RE.search(lower)
        if m_hz:
            specs["refresh_rate"] = f"{m_hz.group(1)}Hz"
        for panel in ("oled", "ips", "va", "tn"):
            if re.search(rf"\b{panel}\b", lower):
                specs["panel"] = panel.upper()
                break
        for res in ("4k", "uhd", "qhd", "wqhd", "full hd", "fhd"):
            if re.search(rf"\b{re.escape(res)}\b", lower):
                specs["resolution"] = res.upper()
                break

    else:
        # Generic technical attributes (capacity, wattage, refresh rate, wireless, mechanical)
        m_cap = _CAPACITY_RE.search(lower)
        if m_cap:
            specs["capacity"] = f"{m_cap.group(1)}{m_cap.group(2).upper()}"
        m_w = _WATTAGE_RE.search(lower)
        if m_w:
            specs["wattage"] = f"{m_w.group(1)}W"
        if "sem fio" in lower or "wireless" in lower or "bluetooth" in lower:
            specs["connectivity"] = "sem fio"
        if "mecanico" in lower:
            specs["type"] = "mecânico"
        if "ergonomica" in lower or "ergonomico" in lower:
            specs["ergonomics"] = "ergonômica"

    # Build human-readable spec badges
    for val in specs.values():
        if val and val not in spec_tokens:
            spec_tokens.append(val)

    return ProductSpec(
        raw_input=text,
        normalized_title=cleaned,
        brand=brand,
        model=model,
        ean=ean,
        category=category,
        specs=specs,
        spec_tokens=spec_tokens,
        reference_price=reference_price,
        source_url=source_url,
    )


def extract_spec_from_html(html: str, url: str) -> ProductSpec:
    """Parse product metadata (brand, model, EAN, title, price, specs) from a product page HTML."""
    soup = BeautifulSoup(html, "lxml")

    title: Optional[str] = None
    brand: Optional[str] = None
    ean: Optional[str] = None
    price: Optional[float] = None
    extra_desc_parts: list[str] = []

    # 1. Inspect JSON-LD schema.org/Product blocks (most reliable, lean)
    for script in soup.find_all("script", type="application/ld+json"):
        raw_json = script.string or script.get_text()
        if not raw_json:
            continue
        try:
            data = json.loads(raw_json)
        except (json.JSONDecodeError, TypeError):
            continue

        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            item_type = item.get("@type", "")
            if isinstance(item_type, list):
                is_product = "Product" in item_type
            else:
                is_product = str(item_type).lower() == "product"
            if not is_product:
                continue

            if not title and item.get("name"):
                title = str(item["name"]).strip()
            if not brand and item.get("brand"):
                b = item["brand"]
                brand = b.get("name") if isinstance(b, dict) else str(b)
                if brand:
                    brand = brand.strip()
            for ean_key in ("gtin13", "gtin", "gtin14", "gtin12", "ean"):
                if not ean and item.get(ean_key):
                    ean = str(item[ean_key]).strip()
            if item.get("description"):
                extra_desc_parts.append(str(item["description"])[:400])

            offers = item.get("offers")
            if isinstance(offers, list) and offers:
                offers = offers[0]
            if isinstance(offers, dict) and price is None:
                raw_p = offers.get("price") or offers.get("lowPrice")
                if raw_p is not None:
                    price = parse_brl_amount(raw_p)

    # 2. Fallback to OpenGraph / H1 / <title>
    if not title:
        og = soup.find("meta", property="og:title")
        if og and og.get("content"):
            title = str(og["content"]).strip()
    if not title:
        h1 = soup.find("h1")
        if h1:
            title = h1.get_text(" ", strip=True)
    if not title and soup.title:
        title = soup.title.get_text(" ", strip=True)

    # Clean store suffixes from title
    if title:
        title = re.sub(
            r"\s*[\|\-–]\s*(?:Mercado\s*Livre|Amazon\.com\.br|KaBuM!?).*$",
            "",
            title,
            flags=re.IGNORECASE,
        ).strip()

    combined_text = " ".join(p for p in [title or "", *extra_desc_parts] if p)
    spec = extract_spec_from_text(
        combined_text or url,
        reference_price=price,
        source_url=url,
        explicit_brand=brand,
        explicit_ean=ean,
    )
    if title:
        spec.normalized_title = title
    return spec
