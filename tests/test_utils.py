from __future__ import annotations

import pytest

from models import PriceInfo, ProductOffer, SellerTier, StoreName
from utils.anti_noise import (
    compute_keyword_relevance,
    exact_match_sort_key,
    filter_offers,
    is_accessory_noise,
    is_out_of_stock,
)
from utils.brl_parser import format_brl, parse_brl_amount, parse_price_info
from utils.url_sanitizer import detect_store_from_url, is_whitelisted_url, sanitize_url


# ---- BRL Price Parser ----

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("R$ 3.499,90", 3499.90),
        ("R$189,00", 189.00),
        ("1.200", 1200.00),
        ("R$ 99,95", 99.95),
        ("299.90", 299.90),
        ("R$\xa012.450,50", 12450.50),
        ("", None),
        ("Indisponível", None),
    ],
)
def test_parse_brl_amount(raw: str, expected: float | None):
    assert parse_brl_amount(raw) == expected


def test_parse_price_info_pix_and_installments():
    info = parse_price_info(
        "R$ 179,90 à vista no PIX ou em até 10x de R$ 19,99 sem juros",
        regular_price=199.90,
        original_price=249.90,
    )
    assert info.pix_price == 179.90
    assert info.regular_price == 199.90
    assert info.original_price == 249.90
    assert info.installment_count == 10
    assert info.installment_value == 19.99
    assert info.installment_total == 199.90
    assert info.interest_free is True
    assert info.effective_price == 179.90


def test_format_brl():
    assert format_brl(3499.9) == "R$ 3.499,90"
    assert format_brl(65.0) == "R$ 65,00"
    assert format_brl(None) == "—"


# ---- URL Sanitizer & Strict Domain Whitelist ----

def test_sanitize_url_strips_affiliate_and_tracking():
    amazon_dirty = (
        "http://www.amazon.com.br/Suporte-Articulado-ELG-F80N/dp/B07654W3B8/ref=sr_1_1"
        "?tag=affiliate-20&utm_source=telegram&qid=12345&sr=8-1"
    )
    assert sanitize_url(amazon_dirty) == "https://www.amazon.com.br/dp/B07654W3B8"

    ml_dirty = (
        "https://produto.mercadolivre.com.br/MLB-123456789-suporte-elg-f80n-_JM"
        "?matt_tool=9999&utm_campaign=promo&position=1"
    )
    assert (
        sanitize_url(ml_dirty)
        == "https://produto.mercadolivre.com.br/MLB-123456789-suporte-elg-f80n-_JM"
    )

    kabum_dirty = "https://www.kabum.com.br/produto/123456/suporte-elg?utm_source=ig&parceiro=abc"
    assert sanitize_url(kabum_dirty) == "https://www.kabum.com.br/produto/123456/suporte-elg"


def test_domain_whitelist_rejects_unverified_and_spoofed_domains():
    assert is_whitelisted_url("https://www.amazon.com.br/dp/B07654W3B8") is True
    assert is_whitelisted_url("https://www.mercadolivre.com.br/p/MLB123") is True
    assert is_whitelisted_url("https://www.kabum.com.br/produto/123") is True

    assert sanitize_url("https://amazon.com.br.evil.com/dp/B07654W3B8") is None
    assert sanitize_url("https://amzn.to/3xyz123") is None
    assert sanitize_url("https://bit.ly/promo") is None
    assert sanitize_url("javascript:alert(1)") is None
    assert sanitize_url("https://click1.mercadolivre.com.br/mclics/clicks") is None
    assert detect_store_from_url("https://www.kabum.com.br/produto/999") == StoreName.KABUM


# ---- Anti-Noise, Stock & Outlier Filter ----

def test_accessory_noise_detection():
    assert is_accessory_noise("Suporte para Placa de Vídeo GPU RTX 4060 Anti-Sag", "RTX 4060") is True
    assert is_accessory_noise("Kit Parafusos VESA M4 para Suporte ELG F80N", "Suporte Articulado ELG F80N") is True
    assert is_accessory_noise("Placa de Vídeo Gigabyte GeForce RTX 4060 8GB", "RTX 4060") is False
    assert is_accessory_noise("Suporte Articulado de Mesa ELG F80N Pistão a Gás", "Suporte Articulado ELG F80N") is False
    # If the user explicitly asks for screws, don't filter them out
    assert is_accessory_noise("Kit Parafusos VESA M4 10mm", "Kit Parafusos VESA") is False


def test_out_of_stock_detection():
    assert is_out_of_stock("Produto Indisponível no momento") is True
    assert is_out_of_stock("Avise-me quando chegar") is True
    assert is_out_of_stock("Em estoque • Envio imediato") is False


def _make_offer(id_: str, title: str, price: float, tier: SellerTier = SellerTier.OFFICIAL_1P, in_stock: bool = True):
    return ProductOffer(
        id=id_,
        title=title,
        store=StoreName.KABUM,
        store_display_name="KaBuM!",
        url=f"https://www.kabum.com.br/produto/{id_}",
        price=PriceInfo(pix_price=price, regular_price=price),
        seller_tier=tier,
        in_stock=in_stock,
    )


def test_filter_offers_removes_noise_outliers_out_of_stock_and_applies_filters():
    offers = [
        _make_offer("1", "Placa de Vídeo MSI GeForce RTX 4060 8GB", 1899.00, SellerTier.OFFICIAL_1P),
        _make_offer("2", "Placa de Vídeo Gigabyte RTX 4060 8GB", 1999.00, SellerTier.OFFICIAL_1P),
        _make_offer("3", "Placa de Vídeo Galax RTX 4060 8GB", 1849.00, SellerTier.VERIFIED_3P),
        _make_offer("4", "Suporte para Placa de Vídeo RTX 4060 RGB", 45.00, SellerTier.OFFICIAL_1P),
        _make_offer("5", "RTX 4060 Peça Barata Outlier", 59.00, SellerTier.OFFICIAL_1P),
        _make_offer("6", "Placa de Vídeo ASUS RTX 4060 8GB", 2100.00, SellerTier.OFFICIAL_1P, in_stock=False),
    ]

    kept, filtered = filter_offers(offers, "RTX 4060")
    assert [o.id for o in kept] == ["1", "2", "3"]
    assert filtered == 3

    kept_1p, _ = filter_offers(offers, "RTX 4060", official_only=True, max_price=1950.00)
    assert [o.id for o in kept_1p] == ["1"]


def test_exact_keyword_relevance_prioritizes_full_match_over_generic():
    query = "teclado razer huntsman"
    offers = [
        _make_offer("generic_cheap", "Teclado Gamer Mancer Shade RGB Switch Blue", 99.90),
        _make_offer("razer_other", "Teclado Mecânico Razer BlackWidow V3", 599.90),
        _make_offer("huntsman_high", "Teclado Gamer Razer Huntsman V3 Pro TKL", 1499.90),
        _make_offer("huntsman_low", "Teclado Mecânico Gamer Razer Huntsman Mini 60%", 649.90),
        _make_offer("unrelated", "Mouse Gamer Logitech G203", 129.90),
    ]

    kept, filtered_out = filter_offers(
        offers,
        query,
        enable_outlier_filter=False,
        enforce_keyword_relevance=True,
    )
    kept.sort(key=lambda o: exact_match_sort_key(o, query))

    # Generic single-word match ("Teclado Mancer") and unrelated mouse are filtered out
    assert [o.id for o in kept] == ["huntsman_low", "huntsman_high", "razer_other"]
    assert filtered_out == 2
    assert compute_keyword_relevance("Teclado Razer Huntsman Mini", query)[0] == 3
    assert compute_keyword_relevance("Teclado Gamer Mancer", query)[0] == 1
