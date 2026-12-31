"""Phase 3 Unit Tests: Expanded Stores, Guest Cart Safety, SerpAPI Fallback & Export."""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from coupons.cart_verifier import GUEST_CART_STORES, _GUEST_CART_CONFIGS, get_session_status
from coupons.safety import SafetyViolationError, safe_click
from models import (
    CouponDiscountType,
    CouponInfo,
    CouponVerificationTier,
    PriceInfo,
    ProductOffer,
    SellerTier,
    StoreName,
)
from scrapers.aliexpress import AliExpressScraper
from scrapers.carrefour import CarrefourScraper
from scrapers.fallback_search import SerpAPIFallbackClient, load_dotenv_key
from scrapers.magalu import MagazineLuizaScraper
from scrapers.pichau import PichauScraper
from scrapers.secondary_stores import (
    CasasBahiaScraper,
    FastShopScraper,
    PontoFrioScraper,
    ShopeeScraper,
)
from scrapers.terabyteshop import TerabyteShopScraper
from utils.exporter import EXPORT_CSV_COLUMNS, export_offers_csv, export_offers_json
from utils.updater import (
    is_newer_version,
    is_trusted_github_asset_url,
    parse_version_tuple,
    select_windows_asset,
)
from utils.url_sanitizer import detect_store_from_url, is_whitelisted_url, sanitize_url
from version import APP_VERSION


# ---------------------------------------------------------------------------
# 1. Expanded Domain Whitelist & URL Sanitization
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw_url,expected_store,expected_clean",
    [
        (
            "http://www.pichau.com.br/ssd-kingston-1tb-12345?utm_source=google&gclid=abc",
            StoreName.PICHAU,
            "https://www.pichau.com.br/ssd-kingston-1tb-12345",
        ),
        (
            "https://www.terabyteshop.com.br/produto/44036/ssd-1tb?p=123&utm_medium=cpc",
            StoreName.TERABYTESHOP,
            "https://www.terabyteshop.com.br/produto/44036/ssd-1tb",
        ),
        (
            "https://www.magazineluiza.com.br/ssd-1tb/p/234567800/in/ssds/?partner=aff&utm_campaign=x",
            StoreName.MAGALU,
            "https://www.magazineluiza.com.br/ssd-1tb/p/234567800/in/ssds/",
        ),
        (
            "https://www.carrefour.com.br/produto/ssd-1tb-339684991?utm_source=fb",
            StoreName.CARREFOUR,
            "https://www.carrefour.com.br/produto/ssd-1tb-339684991",
        ),
        (
            "https://site.fastshop.com.br/iphone-15/p?utm_source=ads",
            StoreName.FASTSHOP,
            "https://site.fastshop.com.br/iphone-15/p",
        ),
        (
            "https://www.casasbahia.com.br/tv-4k/p/55001234?utm_source=x",
            StoreName.CASASBAHIA,
            "https://www.casasbahia.com.br/tv-4k/p/55001234",
        ),
        (
            "https://www.pontofrio.com.br/tv-4k/p/55001234?fbclid=xyz",
            StoreName.PONTOFRIO,
            "https://www.pontofrio.com.br/tv-4k/p/55001234",
        ),
        (
            "https://shopee.com.br/SSD-1TB-i.12345.67890?sp_atk=abc&utm_source=z",
            StoreName.SHOPEE,
            "https://shopee.com.br/SSD-1TB-i.12345.67890",
        ),
        (
            "//pt.aliexpress.com/item/1005007614526322.html?algo_pvid=abc&spm=a2g0o",
            StoreName.ALIEXPRESS,
            "https://pt.aliexpress.com/item/1005007614526322.html",
        ),
    ],
)
def test_phase3_whitelist_and_sanitization(raw_url, expected_store, expected_clean):
    assert is_whitelisted_url(raw_url) is True
    assert detect_store_from_url(raw_url) == expected_store
    assert sanitize_url(raw_url) == expected_clean


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://pichau.com.br.evil.com/ssd",
        "https://fake-terabyteshop.com.br/produto/1",
        "https://lojasuspeita.com.br/oferta",
        "javascript:alert(1)",
        "ftp://www.magazineluiza.com.br/p/1",
    ],
)
def test_phase3_rejects_unwhitelisted_domains(bad_url):
    assert is_whitelisted_url(bad_url) is False
    assert sanitize_url(bad_url) is None


# ---------------------------------------------------------------------------
# 2. Priority & Secondary Store Parsers
# ---------------------------------------------------------------------------

def test_pichau_parser_pix_installment_and_native_coupon():
    html = """
    <main>
      <a href="/ssd-kingston-nv3-1tb-55555?utm_source=test">
        <img src="https://media.pichau.com.br/ssd.jpg" />
        <h2>SSD Kingston NV3, 1TB, M.2 2280, PCIe NVMe</h2>
        <span>de R$ 699,99 por R$ 419,99 a partir de 15% de desconto no PIX R$ 494,11 Em até 12x de R$ 41,18 Sem juros no cartão</span>
        <div class="promo-cupom">Use o cupom PICHAU10 para 10% OFF</div>
      </a>
    </main>
    """
    offers = PichauScraper()._parse_html_cards(html, limit=5)
    assert len(offers) == 1
    o = offers[0]
    assert o.store == StoreName.PICHAU
    assert o.url == "https://www.pichau.com.br/ssd-kingston-nv3-1tb-55555"
    assert o.price.pix_price == 419.99
    assert o.price.regular_price == 494.11
    assert o.price.original_price == 699.99
    assert o.price.installment_count == 12
    assert o.price.installment_value == 41.18
    assert o.price.interest_free is True
    assert o.seller_tier == SellerTier.OFFICIAL_1P
    assert o.verified_coupon is not None
    assert o.verified_coupon.code == "PICHAU10"
    assert o.final_verified_price == pytest.approx(377.99, abs=0.02)


def test_terabyteshop_parser_pix_installment_and_rating():
    html = """
    <div class="product-item">
      <a class="product-item__name" href="/produto/44036/ssd-rise-mode-1tb" title="SSD Rise Mode Z Series 1TB NVMe">
        SSD Rise Mode Z Series 1TB NVMe
      </a>
      <img data-src="https://img.terabyteshop.com.br/ssd.jpg" />
      <span>5.0 (12) De: R$ 799,99 por: R$ 399,99 à vista no Pix 12x de R$ 39,21 sem juros no cartão</span>
    </div>
    """
    offers = TerabyteShopScraper()._parse_html_cards(html, limit=5)
    assert len(offers) == 1
    o = offers[0]
    assert o.store == StoreName.TERABYTESHOP
    assert o.id == "terabyteshop_44036"
    assert o.price.pix_price == 399.99
    assert o.price.original_price == 799.99
    assert o.price.installment_count == 12
    assert o.rating == 5.0
    assert o.review_count == 12
    assert o.seller_tier == SellerTier.OFFICIAL_1P


def test_magalu_parser_1p_vs_3p_detection():
    next_data = {
        "props": {
            "pageProps": {
                "products": [
                    {
                        "title": "SSD Kingston 1TB NVMe",
                        "path": "/ssd-kingston-1tb/p/111111/in/ssds/",
                        "price": {"bestPrice": 389.90, "price": 429.90, "listPrice": 529.90},
                        "seller": {"description": "Magalu"},
                        "image": "https://a-static.mlcdn.com.br/{w}x{h}/ssd.jpg",
                    },
                    {
                        "title": "SSD Kingston 1TB NVMe Marketplace",
                        "path": "/ssd-kingston-1tb/p/222222/in/ssds/",
                        "price": {"bestPrice": 409.90, "price": 449.90},
                        "seller": {"description": "TechStore BR"},
                        "image": "https://a-static.mlcdn.com.br/{w}x{h}/ssd2.jpg",
                    },
                ]
            }
        }
    }
    html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script>'
    offers = MagazineLuizaScraper()._parse_next_data(html, limit=5)
    assert len(offers) == 2
    assert offers[0].seller_tier == SellerTier.OFFICIAL_1P
    assert offers[0].seller_name == "Magalu"
    assert offers[0].price.pix_price == 389.90
    assert offers[1].seller_tier == SellerTier.VERIFIED_3P
    assert offers[1].seller_name == "TechStore BR"


def test_carrefour_parser_pix_and_installments():
    html = """
    <article>
      <a href="/produto/ssd-kingston-nv3-1tb-339684991?utm_source=test">
        <img src="https://carrefourbr.vtexassets.com/ssd.jpg" />
        <h3>SSD NVMe Kingston NV3 1TB</h3>
        <span>R$ 449,90 à vista no Pix ou R$ 499,90 em 10x sem juros</span>
        <span>Vendido e entregue por Carrefour</span>
      </a>
    </article>
    """
    offers = CarrefourScraper()._parse_html_cards(html, limit=5)
    assert len(offers) == 1
    o = offers[0]
    assert o.store == StoreName.CARREFOUR
    assert o.price.pix_price == 449.90
    assert o.price.regular_price == 499.90
    assert o.price.installment_count == 10
    assert o.seller_tier == SellerTier.OFFICIAL_1P


@pytest.mark.asyncio
async def test_fallback_only_stores_degrade_gracefully():
    for cls in (CasasBahiaScraper, PontoFrioScraper, ShopeeScraper):
        offers, warning = await cls().search("ssd 1tb", limit=5)
        assert offers == []
        assert warning is not None
        assert "fallback-only" in warning.lower()


# ---------------------------------------------------------------------------
# 3. Guest Cart Configs & Safety Guardrails
# ---------------------------------------------------------------------------

def test_guest_cart_stores_registered_and_configured():
    assert StoreName.KABUM in GUEST_CART_STORES
    assert StoreName.PICHAU in GUEST_CART_STORES
    assert StoreName.TERABYTESHOP in GUEST_CART_STORES
    assert StoreName.MAGALU in GUEST_CART_STORES
    for st in (StoreName.PICHAU, StoreName.TERABYTESHOP, StoreName.MAGALU):
        cfg = _GUEST_CART_CONFIGS[st]
        assert cfg.cart_url.startswith("https://")
        assert len(cfg.add_to_cart_selectors) > 0
        assert len(cfg.remove_item_selectors) > 0

    sessions = get_session_status()
    assert sessions["pichau"] is True
    assert sessions["terabyteshop"] is True
    assert sessions["magalu"] is True


# ---------------------------------------------------------------------------
# 4. Optional SerpAPI Google Shopping BR Fallback
# ---------------------------------------------------------------------------

def test_serpapi_fallback_strict_domain_whitelist():
    client = SerpAPIFallbackClient(api_key="test-key")
    assert client.is_configured() is True

    fake_payload = {
        "shopping_results": [
            {
                "title": "SSD Kingston NV3 1TB Magalu",
                "product_link": "https://www.magazineluiza.com.br/ssd-1tb/p/999999/in/ssds/?utm_source=google",
                "source": "Magazine Luiza",
                "extracted_price": 399.90,
                "extracted_old_price": 499.90,
                "rating": 4.8,
                "reviews": 45,
            },
            {
                "title": "SSD Barato Demais Scam Site",
                "product_link": "https://golpe-barato.com.br/ssd-1tb",
                "source": "Golpe Barato",
                "extracted_price": 49.90,
            },
            {
                "title": "SSD Casas Bahia Oficial",
                "product_link": "https://www.casasbahia.com.br/ssd-1tb/p/55009999?gclid=123",
                "source": "Casas Bahia",
                "extracted_price": 419.00,
            },
        ]
    }
    grouped = client.parse_shopping_results(
        fake_payload,
        target_stores={StoreName.MAGALU, StoreName.CASASBAHIA},
    )
    assert len(grouped[StoreName.MAGALU]) == 1
    assert grouped[StoreName.MAGALU][0].url == "https://www.magazineluiza.com.br/ssd-1tb/p/999999/in/ssds/"
    assert "Google Shopping BR" in (grouped[StoreName.MAGALU][0].seller_badge or "")

    assert len(grouped[StoreName.CASASBAHIA]) == 1
    assert grouped[StoreName.CASASBAHIA][0].url == "https://www.casasbahia.com.br/ssd-1tb/p/55009999"


def test_load_dotenv_key_reads_file(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("SERPAPI_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text('# comment\nSERPAPI_KEY="my-secret-key"\n', encoding="utf-8")
    assert load_dotenv_key("SERPAPI_KEY", env_path=env_file) == "my-secret-key"


# ---------------------------------------------------------------------------
# 5. CSV & JSON Export + API Endpoints
# ---------------------------------------------------------------------------

def _sample_offer() -> ProductOffer:
    return ProductOffer(
        id="pichau_test1",
        title="SSD Kingston NV3 1TB M.2 NVMe",
        store=StoreName.PICHAU,
        store_display_name="Pichau",
        url="https://www.pichau.com.br/ssd-kingston-nv3-1tb-12345",
        price=PriceInfo(pix_price=400.0, regular_price=470.0, original_price=550.0),
        seller_name="Pichau",
        seller_tier=SellerTier.OFFICIAL_1P,
        brand="Kingston",
        similarity_score=0.92,
        savings_vs_original=80.0,
        verified_coupon=CouponInfo(
            code="PICHAU10",
            label="Cupom PICHAU10 (10% OFF)",
            discount_type=CouponDiscountType.PERCENT,
            discount_value=10.0,
            verification_tier=CouponVerificationTier.VERIFIED_IN_CART,
            verified=True,
            computed_discount=40.0,
            source="pichau_guest_cart",
        ),
        final_verified_price=360.0,
    )


def test_export_csv_and_json_fields():
    offer = _sample_offer()
    csv_out = export_offers_csv([offer], result_type="exact")
    reader = csv.DictReader(io.StringIO(csv_out.lstrip("\ufeff")))
    rows = list(reader)
    assert tuple(reader.fieldnames or ()) == EXPORT_CSV_COLUMNS
    assert len(rows) == 1
    row = rows[0]
    assert row["store"] == "Pichau"
    assert float(row["original_price"]) == 400.0
    assert row["verified_coupon_code"] == "PICHAU10"
    assert float(row["verified_coupon_discount"]) == 40.0
    assert float(row["final_verified_price"]) == 360.0
    assert row["seller_type"] == "1P Official"
    assert row["clean_url"] == "https://www.pichau.com.br/ssd-kingston-nv3-1tb-12345"

    json_out = export_offers_json([offer], result_type="similar", query="ssd 1tb")
    parsed = json.loads(json_out)
    assert parsed["result_type"] == "similar"
    assert parsed["count"] == 1
    assert parsed["offers"][0]["final_verified_price"] == 360.0
    assert parsed["offers"][0]["similarity_score"] == 0.92


def test_aliexpress_parser_brl_installments_and_choice():
    html = """
    <div>
      <a href="//pt.aliexpress.com/item/1005012447904093.html?algo_pvid=xyz">
        <img src="//ae-pic-a1.aliexpress-media.com/kf/ssd.jpg" alt="SSD SATA III 1TB Netac" />
        <h3>SSD SATA III 1TB Netac Entrega Rápida</h3>
        <span>Choice 28 vendido(s) 4.9 ( 10 ) R$210,00 3 X R$70 sem juros</span>
      </a>
    </div>
    """
    offers = AliExpressScraper()._parse_html_cards(html, limit=5)
    assert len(offers) == 1
    o = offers[0]
    assert o.store == StoreName.ALIEXPRESS
    assert o.id == "aliexpress_1005012447904093"
    assert o.url == "https://pt.aliexpress.com/item/1005012447904093.html"
    assert o.image_url == "https://ae-pic-a1.aliexpress-media.com/kf/ssd.jpg"
    assert o.price.regular_price == 210.0
    assert o.price.installment_count == 3
    assert o.price.installment_value == 70.0
    assert o.price.interest_free is True
    assert o.rating == 4.9
    assert o.review_count == 10
    assert o.seller_tier == SellerTier.OFFICIAL_1P


def test_api_health_stores_and_export_endpoints():
    client = TestClient(app)

    h = client.get("/api/health")
    assert h.status_code == 200
    hdata = h.json()
    assert hdata["version"] == APP_VERSION
    assert "pichau" in hdata["stores"]
    assert "terabyteshop" in hdata["stores"]
    assert "magalu" in hdata["stores"]
    assert "carrefour" in hdata["stores"]
    assert "aliexpress" in hdata["stores"]
    assert len(hdata["store_registry"]) == 12

    s = client.get("/api/stores")
    assert s.status_code == 200
    assert len(s.json()["stores"]) == 12

    offer_payload = _sample_offer().model_dump(mode="json")

    r_csv = client.post("/api/export/csv", json={"query": "ssd 1tb", "result_type": "exact", "offers": [offer_payload]})
    assert r_csv.status_code == 200
    assert "text/csv" in r_csv.headers["content-type"]
    assert "PICHAU10" in r_csv.text

    r_json = client.post("/api/export/json", json={"query": "ssd 1tb", "result_type": "similar", "offers": [offer_payload]})
    assert r_json.status_code == 200
    assert r_json.json()["offers"][0]["clean_url"] == "https://www.pichau.com.br/ssd-kingston-nv3-1tb-12345"


# ---------------------------------------------------------------------------
# 6. Auto-Updater Security & Version Logic
# ---------------------------------------------------------------------------

def test_updater_version_comparison_and_trusted_urls():
    assert parse_version_tuple("v0.3.2") == (0, 3, 2)
    assert is_newer_version("0.3.3", "0.3.2") is True
    assert is_newer_version("v1.0.0", "0.3.2") is True
    assert is_newer_version("0.3.2", "0.3.2") is False
    assert is_newer_version("0.3.1", "0.3.2") is False

    assert is_trusted_github_asset_url("https://github.com/Marco-Fachinetti/bot-promocoes-br/releases/download/v0.3.3/BotPromocoesBR.zip") is True
    assert is_trusted_github_asset_url("https://objects.githubusercontent.com/abc/file.zip") is True
    assert is_trusted_github_asset_url("http://github.com/insecure.zip") is False
    assert is_trusted_github_asset_url("https://evil.com/BotPromocoesBR.exe") is False

    assets = [
        {"name": "BotPromocoesBR.exe", "browser_download_url": "https://github.com/o/r/releases/download/v1/BotPromocoesBR.exe"},
        {"name": "BotPromocoesBR-v0.3.3-Windows.zip", "browser_download_url": "https://github.com/o/r/releases/download/v1/BotPromocoesBR-v0.3.3-Windows.zip"},
    ]
    name, url = select_windows_asset(assets)
    assert name == "BotPromocoesBR-v0.3.3-Windows.zip"
    assert url is not None and url.endswith(".zip")
