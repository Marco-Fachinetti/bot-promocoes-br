"""Unit tests for Phase 2: Coupon Math, Native Extractors, Filtering & Mandatory Safety Guardrails."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

import pytest

from coupons.calculator import apply_coupons_to_offer, compute_coupon_discount
from coupons.external_discovery import filter_candidates_for_offer, parse_aggregator_html
from coupons.native_extractor import (
    extract_amazon_native_coupons,
    extract_kabum_native_coupons,
    extract_mercadolivre_native_coupons,
)
from coupons.safety import (
    CartBoundaryGuard,
    SafetyViolationError,
    attach_dry_run_network_interceptor,
    is_forbidden_click_text,
    is_forbidden_network_request,
    safe_click,
)
from models import (
    CouponDiscountType,
    CouponInfo,
    CouponVerificationTier,
    PriceInfo,
    ProductOffer,
    ProductSpec,
    StoreName,
)


# ---------------------------------------------------------------------------
# 1. Coupon Math, Caps, Min Spend & PIX Stacking
# ---------------------------------------------------------------------------


def test_flat_coupon_math_with_pix_stacking():
    price = PriceInfo(pix_price=200.0, regular_price=220.0)
    coupon = CouponInfo(
        code="FLAT25",
        label="Cupom R$ 25",
        discount_type=CouponDiscountType.FLAT,
        discount_value=25.0,
        stacks_with_pix=True,
        verification_tier=CouponVerificationTier.NATIVE_ON_PAGE,
        verified=True,
    )
    disc, final_p, eligible = compute_coupon_discount(price, coupon)
    assert eligible is True
    assert disc == 25.0
    assert final_p == 175.0


def test_percent_coupon_with_max_discount_cap():
    price = PriceInfo(pix_price=1000.0, regular_price=1100.0)
    coupon = CouponInfo(
        code="PCT20",
        label="20% OFF teto R$ 50",
        discount_type=CouponDiscountType.PERCENT,
        discount_value=20.0,
        max_discount=50.0,
        stacks_with_pix=True,
        verification_tier=CouponVerificationTier.NATIVE_ON_PAGE,
        verified=True,
    )
    disc, final_p, eligible = compute_coupon_discount(price, coupon)
    assert eligible is True
    assert disc == 50.0
    assert final_p == 950.0


def test_min_spend_enforcement():
    price = PriceInfo(pix_price=80.0, regular_price=90.0)
    coupon = CouponInfo(
        code="MIN100",
        label="R$ 15 OFF acima de R$ 100",
        discount_type=CouponDiscountType.FLAT,
        discount_value=15.0,
        min_spend=100.0,
        stacks_with_pix=True,
        verification_tier=CouponVerificationTier.NATIVE_ON_PAGE,
        verified=True,
    )
    disc, final_p, eligible = compute_coupon_discount(price, coupon)
    assert eligible is False
    assert disc == 0.0
    assert final_p == 80.0

    price_ok = PriceInfo(pix_price=100.0, regular_price=110.0)
    disc2, final_p2, eligible2 = compute_coupon_discount(price_ok, coupon)
    assert eligible2 is True
    assert disc2 == 15.0
    assert final_p2 == 85.0


def test_pix_non_stacking_rules():
    # Regular price 220, PIX price 200.
    # Case A: Non-stacking R$ 10 off regular -> 210, which does NOT beat PIX 200 -> ineligible!
    price = PriceInfo(pix_price=200.0, regular_price=220.0)
    small_non_stack = CouponInfo(
        code="CARD10",
        label="R$ 10 OFF cartão",
        discount_type=CouponDiscountType.FLAT,
        discount_value=10.0,
        stacks_with_pix=False,
        verification_tier=CouponVerificationTier.NATIVE_ON_PAGE,
        verified=True,
    )
    disc_a, final_a, elig_a = compute_coupon_discount(price, small_non_stack)
    assert elig_a is False
    assert disc_a == 0.0
    assert final_a == 200.0

    # Case B: Non-stacking R$ 40 off regular -> 180, beats PIX 200 by R$ 20 -> eligible!
    big_non_stack = CouponInfo(
        code="CARD40",
        label="R$ 40 OFF cartão",
        discount_type=CouponDiscountType.FLAT,
        discount_value=40.0,
        stacks_with_pix=False,
        verification_tier=CouponVerificationTier.NATIVE_ON_PAGE,
        verified=True,
    )
    disc_b, final_b, elig_b = compute_coupon_discount(price, big_non_stack)
    assert elig_b is True
    assert disc_b == 20.0
    assert final_b == 180.0


def test_unverified_coupons_never_alter_final_verified_price():
    offer = ProductOffer(
        id="amz_test1",
        title="Suporte Monitor",
        store=StoreName.AMAZON,
        store_display_name="Amazon BR",
        url="https://www.amazon.com.br/dp/B000000001",
        price=PriceInfo(regular_price=150.0),
    )
    unverified = CouponInfo(
        code="MAYBE50",
        label="Cupom MAYBE50 (-R$ 50)",
        discount_type=CouponDiscountType.FLAT,
        discount_value=50.0,
        verification_tier=CouponVerificationTier.UNVERIFIED_CANDIDATE,
        verified=False,
    )
    apply_coupons_to_offer(offer, verified_candidates=[unverified], unverified_candidates=[unverified])
    assert offer.verified_coupon is None
    assert offer.final_verified_price == 150.0
    assert len(offer.unverified_coupons) == 1
    assert offer.unverified_coupons[0].code == "MAYBE50"


# ---------------------------------------------------------------------------
# 2. Tier 1 Native Extractors & External Discovery Filtering
# ---------------------------------------------------------------------------


def test_tier1_native_extractors_all_three_stores():
    amz_html = """
    <div id="vpcButton">
      <label id="couponText123">Aplicar cupom de R$ 25,00 (Amazon Prime, compras acima de R$ 100,00)</label>
    </div>
    <span class="promoPriceBlockMessage">Use o código PROMO15 para 15% de desconto até R$ 40,00</span>
    """
    amz_coupons = extract_amazon_native_coupons(amz_html)
    assert len(amz_coupons) == 2
    assert any(c.is_checkbox and c.discount_value == 25.0 and c.min_spend == 100.0 for c in amz_coupons)
    assert any(c.code == "PROMO15" and c.discount_type == CouponDiscountType.PERCENT and c.max_discount == 40.0 for c in amz_coupons)

    ml_html = """
    <div class="ui-pdp-promotions-pill-label">Cupom de 10% OFF pedido mínimo R$ 120,00 teto de R$ 30,00 Meli+</div>
    """
    ml_coupons = extract_mercadolivre_native_coupons(ml_html)
    assert len(ml_coupons) == 1
    assert ml_coupons[0].discount_type == CouponDiscountType.PERCENT
    assert ml_coupons[0].discount_value == 10.0
    assert ml_coupons[0].min_spend == 120.0
    assert ml_coupons[0].max_discount == 30.0
    assert ml_coupons[0].verified is True

    kabum_html = """
    <div class="promoTag-cupom">Use o cupom KABUM10 para 10% de desconto</div>
    """
    kabum_coupons = extract_kabum_native_coupons(kabum_html)
    assert len(kabum_coupons) == 1
    assert kabum_coupons[0].code == "KABUM10"
    assert kabum_coupons[0].discount_value == 10.0


def test_external_discovery_discards_expired_and_mismatches():
    agg_html = """
    <article class="coupon-card" data-code="EXPIROU10">Cupom EXPIROU10 10% OFF - Expirado</article>
    <article class="coupon-card" data-code="MODA20">Cupom MODA20 20% OFF em Moda e Roupas</article>
    <article class="coupon-card" data-code="MIN500">Cupom MIN500 R$ 50 OFF compras acima de R$ 500,00</article>
    <article class="coupon-card" data-code="TECH10">Cupom TECH10 10% OFF em todo o site</article>
    """
    parsed = parse_aggregator_html(agg_html, "pelando.com.br")
    codes = {c.code for c in parsed}
    assert "EXPIROU10" not in codes
    assert "TECH10" in codes

    offer = ProductOffer(
        id="kb_1",
        title="Suporte Articulado Monitor ELG F80N",
        store=StoreName.KABUM,
        store_display_name="KaBuM!",
        url="https://www.kabum.com.br/produto/12345/suporte",
        price=PriceInfo(pix_price=180.0),
    )
    spec = ProductSpec(raw_input="ELG F80N", normalized_title="Suporte Articulado Monitor ELG F80N", category="suporte_monitor")
    eligible = filter_candidates_for_offer(parsed, offer, spec)
    eligible_codes = {c.code for c in eligible}
    assert "MODA20" not in eligible_codes
    assert "MIN500" not in eligible_codes
    assert "TECH10" in eligible_codes


# ---------------------------------------------------------------------------
# 3. Mandatory Anti-Purchase Safety Guardrails (`coupons/safety.py`)
# ---------------------------------------------------------------------------


@dataclass
class _MockLocator:
    text: str = ""
    attrs: dict[str, str] = field(default_factory=dict)
    clicked: bool = False

    async def inner_text(self, timeout: int = 1500) -> str:
        return self.text

    async def text_content(self, timeout: int = 1500) -> str:
        return self.text

    async def get_attribute(self, name: str, timeout: int = 1500) -> Optional[str]:
        return self.attrs.get(name)

    async def click(self, timeout: int = 8000, **kwargs: Any) -> None:
        self.clicked = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,attrs",
    [
        ("Comprar agora", {}),
        ("Comprar com 1 clique", {}),
        ("Compra com 1 clique", {}),
        ("Finalizar pedido", {}),
        ("Finalizar compra", {}),
        ("Confirmar pedido", {}),
        ("Confirmar compra", {}),
        ("Fechar pedido", {}),
        ("Concluir compra", {}),
        ("Efetuar pagamento", {}),
        ("Pagar agora", {}),
        ("Pagar", {}),
        ("Place your order", {}),
        ("Buy Now", {}),
        ("Continuar", {"aria-label": "Finalizar Pedido"}),
        ("OK", {"id": "btn-finalizar-compra"}),
        ("Enviar", {"name": "submit.buy-now"}),
        ("Botão", {"data-testid": "1-click-buy"}),
        ("", {"value": "Confirmar Pedido"}),
    ],
)
async def test_safe_click_blocks_forbidden_checkout_buttons(text: str, attrs: dict[str, str]):
    loc = _MockLocator(text=text, attrs=attrs)
    with pytest.raises(SafetyViolationError):
        await safe_click(loc)
    assert loc.clicked is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,attrs",
    [
        ("Adicionar ao carrinho", {"id": "add-to-cart-button"}),
        ("COMPRAR", {"class": "buttonBuy"}),
        ("Aplicar cupom", {"data-testid": "apply-coupon"}),
        ("Apagar item", {"aria-label": "Apagar do carrinho"}),
        ("Remover todos os produtos", {}),
    ],
)
async def test_safe_click_allows_non_purchase_cart_buttons(text: str, attrs: dict[str, str]):
    loc = _MockLocator(text=text, attrs=attrs)
    await safe_click(loc)
    assert loc.clicked is True


@pytest.mark.asyncio
async def test_dry_run_network_interceptor_aborts_order_posts():
    captured_handler = None

    class _MockContext:
        async def route(self, pattern: str, handler):
            nonlocal captured_handler
            assert pattern == "**/*"
            captured_handler = handler

    @dataclass
    class _MockRequest:
        method: str
        url: str
        resource_type: str = "xhr"

    @dataclass
    class _MockRoute:
        request: _MockRequest
        aborted: bool = False
        continued: bool = False

        async def abort(self):
            self.aborted = True

        async def continue_(self):
            self.continued = True

    blocked_log: list[dict[str, str]] = []
    ctx = _MockContext()
    await attach_dry_run_network_interceptor(ctx, blocked_log=blocked_log)
    assert captured_handler is not None

    # Forbidden POST / PUT / PATCH requests MUST be aborted
    forbidden_cases = [
        ("POST", "https://www.amazon.com.br/gp/buy/spc/handlers/static-submit-decoupled.html"),
        ("POST", "https://www.kabum.com.br/api/checkout/submit"),
        ("POST", "https://www.mercadolivre.com.br/checkout/place-order"),
        ("PUT", "https://loja.com.br/api/confirm-order/123"),
        ("PATCH", "https://loja.com.br/api/payment/process"),
        ("POST", "https://loja.com.br/fechar-pedido"),
    ]
    for method, url in forbidden_cases:
        r = _MockRoute(request=_MockRequest(method=method, url=url))
        await captured_handler(r)
        assert r.aborted is True, f"Expected {method} {url} to be aborted"
        assert r.continued is False

    assert len(blocked_log) == len(forbidden_cases)

    # Safe GET and non-order POST (e.g., applying a coupon) MUST continue
    safe_cases = [
        ("GET", "https://www.kabum.com.br/carrinho"),
        ("POST", "https://www.kabum.com.br/api/cart/coupon/apply"),
        ("GET", "https://www.amazon.com.br/gp/buy/place-order-info"),
    ]
    for method, url in safe_cases:
        r = _MockRoute(request=_MockRequest(method=method, url=url))
        await captured_handler(r)
        assert r.aborted is False
        assert r.continued is True


@pytest.mark.asyncio
async def test_strict_allowlist_and_payload_and_navigation_guards():
    captured_handler = None
    init_scripts: list[str] = []

    class _MockContext:
        async def add_init_script(self, script: str):
            init_scripts.append(script)

        async def route(self, pattern: str, handler):
            nonlocal captured_handler
            captured_handler = handler

    @dataclass
    class _MockRequest:
        method: str
        url: str
        resource_type: str = "xhr"
        post_data: Optional[str] = None

    @dataclass
    class _MockRoute:
        request: _MockRequest
        aborted: bool = False
        continued: bool = False

        async def abort(self):
            self.aborted = True

        async def continue_(self):
            self.continued = True

    ctx = _MockContext()
    await attach_dry_run_network_interceptor(ctx, strict_allowlist=True, inject_dom_guard=True)
    assert len(init_scripts) == 1
    assert "SAFETY DOM GUARD" in init_scripts[0]

    # 1. Unknown/unrecognized POST endpoint MUST be denied by default under strict_allowlist
    r_unknown = _MockRoute(request=_MockRequest(method="POST", url="https://loja.com.br/api/v2/transact"))
    await captured_handler(r_unknown)
    assert r_unknown.aborted is True

    # 2. Even on a cart URL, a POST payload containing order/payment/card fields MUST be aborted
    r_payload = _MockRoute(
        request=_MockRequest(
            method="POST",
            url="https://loja.com.br/api/cart/update",
            post_data='{"action":"placeOrder","paymentMethod":"pix"}',
        )
    )
    await captured_handler(r_payload)
    assert r_payload.aborted is True

    # 3. Document navigation to a final payment/checkout screen MUST be aborted
    r_doc = _MockRoute(
        request=_MockRequest(
            method="GET",
            url="https://www.amazon.com.br/gp/buy/spc/handlers/display.html",
            resource_type="document",
        )
    )
    await captured_handler(r_doc)
    assert r_doc.aborted is True

    # 4. Safe cart/coupon POST without forbidden body continues
    r_safe = _MockRoute(
        request=_MockRequest(
            method="POST",
            url="https://www.kabum.com.br/api/carrinho/cupom",
            post_data='{"cupom":"TECH10"}',
        )
    )
    await captured_handler(r_safe)
    assert r_safe.aborted is False
    assert r_safe.continued is True


@pytest.mark.asyncio
async def test_cart_boundary_guard_runs_cleanup_even_on_exception():
    cleanup_called = False

    async def _cleanup():
        nonlocal cleanup_called
        cleanup_called = True

    with pytest.raises(RuntimeError, match="Simulated failure mid-test"):
        async with CartBoundaryGuard("KaBuM!", _cleanup) as guard:
            raise RuntimeError("Simulated failure mid-test")

    assert cleanup_called is True
    assert guard.cleanup_executed is True
