from __future__ import annotations

from models import PriceInfo, ProductOffer, SellerTier, StoreName
from similarity.alternative_finder import build_similar_query, rank_similar_offers
from similarity.spec_extractor import extract_spec_from_html, extract_spec_from_text


def test_extract_spec_and_brand_stripping_monitor_arm():
    spec = extract_spec_from_text("Suporte Articulado ELG F80N", reference_price=215.00)
    assert spec.brand == "ELG"
    assert spec.model == "F80N"
    assert spec.category == "suporte_monitor"
    assert "pistão a gás" in spec.specs.get("mechanism", "").lower()

    similar_q = build_similar_query(spec)
    lower_q = similar_q.lower()
    assert "elg" not in lower_q
    assert "f80n" not in lower_q
    assert "suporte" in lower_q
    assert "articulado" in lower_q
    assert "pistão a gás" in lower_q or "pistao a gas" in lower_q
    assert "17 a 35 polegadas" in lower_q


def test_extract_spec_and_brand_stripping_gpu():
    spec = extract_spec_from_text("Placa de Vídeo Gigabyte RTX 4060 Windforce OC 8GB GDDR6")
    assert spec.brand == "Gigabyte"
    assert spec.category == "placa_video"
    assert spec.specs.get("chipset") == "RTX 4060"

    similar_q = build_similar_query(spec).lower()
    assert "gigabyte" not in similar_q
    assert "windforce" not in similar_q
    assert "rtx 4060" in similar_q
    assert "8gb" in similar_q


def test_extract_spec_from_html_json_ld():
    sample_html = """
    <html><head>
      <script type="application/ld+json">
      {
        "@context": "https://schema.org/",
        "@type": "Product",
        "name": "Suporte Articulado de Mesa com Pistão a Gás ELG F80N 17 a 35 Polegadas VESA 75x75/100x100 2kg a 9kg",
        "brand": {"@type": "Brand", "name": "ELG"},
        "gtin13": "7898378704223",
        "offers": {"@type": "Offer", "price": "199.90"}
      }
      </script>
    </head><body><h1>Suporte ELG F80N</h1></body></html>
    """
    spec = extract_spec_from_html(sample_html, "https://www.kabum.com.br/produto/12345")
    assert spec.brand == "ELG"
    assert spec.model == "F80N"
    assert spec.ean == "7898378704223"
    assert spec.reference_price == 199.90
    assert spec.specs.get("screen_size") == "17 a 35 polegadas"
    assert "75x75" in (spec.specs.get("vesa") or "")
    assert "2kg" in (spec.specs.get("load") or "")


def test_rank_similar_offers_excludes_original_brand_and_computes_savings():
    original_spec = extract_spec_from_text("Suporte Articulado ELG F80N", reference_price=215.00)
    similar_q = build_similar_query(original_spec)

    offers = [
        ProductOffer(
            id="1",
            title="Suporte Articulado ELG F80N Pistão a Gás 17 a 35 Polegadas",
            store=StoreName.KABUM,
            store_display_name="KaBuM!",
            url="https://www.kabum.com.br/produto/1",
            price=PriceInfo(pix_price=189.00),
            seller_tier=SellerTier.OFFICIAL_1P,
        ),
        ProductOffer(
            id="2",
            title="Suporte Articulado de Mesa North Bayou F80 Pistão a Gás 17 a 35 Polegadas VESA",
            store=StoreName.MERCADO_LIVRE,
            store_display_name="Mercado Livre",
            url="https://www.mercadolivre.com.br/p/MLB2",
            price=PriceInfo(pix_price=150.00),
            seller_tier=SellerTier.OFFICIAL_1P,
        ),
        ProductOffer(
            id="3",
            title="Suporte Articulado Monitor Zinnia Nimbo Pistão a Gás 17 a 32 Polegadas",
            store=StoreName.AMAZON,
            store_display_name="Amazon BR",
            url="https://www.amazon.com.br/dp/B000000003",
            price=PriceInfo(pix_price=169.90),
            seller_tier=SellerTier.OFFICIAL_1P,
        ),
    ]

    # Default: exclude ELG
    ranked = rank_similar_offers(offers, original_spec, similar_q, include_same_brand=False)
    assert len(ranked) == 2
    assert all((o.brand or "").lower() != "elg" for o in ranked)
    assert ranked[0].id == "2"  # Cheaper + high similarity
    assert ranked[0].savings_vs_original == 65.00
    assert ranked[0].savings_label == "R$ 65,00 cheaper than original"

    # Toggle include_same_brand=True
    ranked_all = rank_similar_offers(offers, original_spec, similar_q, include_same_brand=True)
    assert len(ranked_all) == 3
