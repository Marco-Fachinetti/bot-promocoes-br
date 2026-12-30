from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from models import SearchRequest, SimilarSearchRequest
from scrapers.base import BrowserManager
from scrapers.orchestrator import SearchOrchestrator
from utils.url_sanitizer import is_whitelisted_url


def test_server_boots_and_serves_health_and_ui():
    with TestClient(app) as client:
        res_health = client.get("/api/health")
        assert res_health.status_code == 200
        body = res_health.json()
        assert body["status"] == "ok"
        assert set(body["stores"]) == {"mercadolivre", "amazon", "kabum"}

        res_ui = client.get("/")
        assert res_ui.status_code == 200
        assert "Find Similar (Other Brands)" in res_ui.text


@pytest.mark.asyncio
async def test_live_e2e_elg_f80n_exact_and_similar():
    """Live E2E validation: search 'Suporte Articulado ELG F80N' (exact + similar)."""
    orchestrator = SearchOrchestrator()
    try:
        # 1. Exact Product Search
        exact_res = await orchestrator.search_exact(
            SearchRequest(query="Suporte Articulado ELG F80N", limit_per_store=10)
        )
        assert exact_res.extracted_spec.brand == "ELG"
        assert exact_res.extracted_spec.model == "F80N"
        assert exact_res.generated_similar_query
        assert "elg" not in exact_res.generated_similar_query.lower()
        assert "f80n" not in exact_res.generated_similar_query.lower()

        # Verify at least 1 store returned live offers and all URLs are whitelisted HTTPS
        assert len(exact_res.offers) > 0, (
            f"Expected live offers, got 0. Statuses: {[s.model_dump() for s in exact_res.store_statuses]}"
        )
        for offer in exact_res.offers:
            assert offer.url.startswith("https://")
            assert is_whitelisted_url(offer.url)
            assert offer.price.effective_price and offer.price.effective_price > 0
            assert offer.in_stock is True

        ref_price = exact_res.extracted_spec.reference_price

        # 2. Similar Products (Other Brands) Search
        similar_res = await orchestrator.search_similar(
            SimilarSearchRequest(
                query="Suporte Articulado ELG F80N",
                reference_price=ref_price,
                reference_brand="ELG",
                include_same_brand=False,
                limit_per_store=10,
            )
        )
        assert len(similar_res.offers) > 0, (
            f"Expected similar alternative-brand offers, got 0. Statuses: {[s.model_dump() for s in similar_res.store_statuses]}"
        )
        for offer in similar_res.offers:
            assert offer.url.startswith("https://")
            assert is_whitelisted_url(offer.url)
            assert "elg" not in offer.title.lower()
            assert offer.similarity_score is not None
    finally:
        await BrowserManager.close()
