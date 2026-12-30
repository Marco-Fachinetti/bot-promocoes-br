"""Live E2E tests for Phase 2: Tier 1 on-page coupon extraction & Tier 2 KaBuM! guest cart + cleanup."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from coupons.cart_verifier import verify_kabum_guest_cart
from models import (
    CouponDiscountType,
    CouponInfo,
    CouponVerificationTier,
    SearchRequest,
    StoreName,
)
from scrapers.base import BrowserManager
from scrapers.orchestrator import SearchOrchestrator


def test_phase2_ui_and_health_safe_mode():
    with TestClient(app) as client:
        res_health = client.get("/api/health")
        assert res_health.status_code == 200
        body = res_health.json()
        assert body["status"] == "ok"
        assert body["dry_run_safe_mode"] is True
        assert "sessions" in body

        res_ui = client.get("/")
        assert res_ui.status_code == 200
        assert "Dry-Run Safe Mode Active" in res_ui.text
        assert "Working Coupons Only" in res_ui.text
        assert "Deep Cart Verification" in res_ui.text


@pytest.mark.asyncio
async def test_live_e2e_phase2_tier1_and_kabum_guest_cart_cleanup():
    """Live E2E: real search -> Tier 1 pipeline -> Tier 2 KaBuM! guest cart test + automatic cart cleanup."""
    orchestrator = SearchOrchestrator()
    try:
        # 1. Run real search across KaBuM! + Amazon + ML (Tier 1 native coupon extraction runs automatically)
        res = await orchestrator.search_exact(
            SearchRequest(
                query="Suporte Articulado ELG F80N",
                stores=[StoreName.KABUM, StoreName.AMAZON, StoreName.MERCADO_LIVRE],
                limit_per_store=6,
                enable_deep_cart_verification=False,
            )
        )
        assert res.dry_run_safe_mode is True
        assert len(res.offers) > 0
        for offer in res.offers:
            assert offer.final_verified_price is not None
            assert offer.final_verified_price > 0
            # Final verified price must never exceed effective price
            if offer.price.effective_price:
                assert offer.final_verified_price <= offer.price.effective_price

        # 2. Pick a live KaBuM! product offer and run Tier 2 Guest Cart Verification with a test code
        kabum_offers = [o for o in res.offers if o.store == StoreName.KABUM]
        assert len(kabum_offers) > 0, f"Expected at least 1 live KaBuM! offer. Statuses: {res.store_statuses}"

        target_offer = kabum_offers[0]
        test_candidate = CouponInfo(
            code="TESTEINVALIDO999",
            label="Cupom TESTEINVALIDO999",
            discount_type=CouponDiscountType.PERCENT,
            discount_value=10.0,
            verification_tier=CouponVerificationTier.UNVERIFIED_CANDIDATE,
            verified=False,
            source="e2e_test",
        )

        cart_res = await verify_kabum_guest_cart(target_offer, [test_candidate], max_codes=1)
        # Invalid test code MUST NOT be falsely marked as verified
        assert len(cart_res.verified_coupons) == 0
        # Mandatory CartBoundaryGuard cleanup MUST execute in `finally`
        assert cart_res.cleanup_executed is True
    finally:
        await BrowserManager.close()
