from __future__ import annotations

import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from coupons.cart_verifier import get_session_status
from models import ProductOffer, SearchRequest, SearchResponse, SimilarSearchRequest
from scrapers.base import BrowserManager
from scrapers.orchestrator import SearchOrchestrator
from utils.exporter import export_offers_csv, export_offers_json
from utils.updater import check_for_update, download_and_schedule_install
from version import APP_VERSION

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    STATIC_DIR = Path(sys._MEIPASS) / "app" / "static"
else:
    STATIC_DIR = Path(__file__).parent / "static"
orchestrator = SearchOrchestrator()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    await BrowserManager.close()


app = FastAPI(
    title="Bot Promoções BR — Multi-Store, Fallback, Export & Auto-Update",
    description="Safe Brazilian e-commerce deal finder, verified coupon engine, fallback search & export.",
    version=APP_VERSION,
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
async def health():
    registry = orchestrator.get_store_registry()
    return {
        "status": "ok",
        "stores": [s["id"] for s in registry],
        "store_registry": registry,
        "version": APP_VERSION,
        "dry_run_safe_mode": True,
        "fallback_search_configured": orchestrator.fallback_client.is_configured(),
        "sessions": get_session_status(),
    }


@app.get("/api/update/check")
async def api_update_check():
    return await check_for_update()


class UpdateInstallRequest(BaseModel):
    asset_url: str
    asset_name: str


@app.post("/api/update/install")
async def api_update_install(req: UpdateInstallRequest):
    result = await download_and_schedule_install(req.asset_url, req.asset_name)
    if result.get("restarting"):
        async def _exit_soon():
            await asyncio.sleep(0.8)
            os._exit(0)
        asyncio.create_task(_exit_soon())
    return result


@app.get("/api/stores")
async def list_stores():
    return {
        "stores": orchestrator.get_store_registry(),
        "fallback_search_configured": orchestrator.fallback_client.is_configured(),
    }


class ExportRequest(BaseModel):
    query: str = ""
    result_type: str = Field(default="exact", pattern="^(exact|similar)$")
    offers: list[ProductOffer] = Field(default_factory=list)


@app.post("/api/export/csv")
async def api_export_csv(req: ExportRequest):
    csv_text = export_offers_csv(req.offers, result_type=req.result_type)
    filename = f"bot-promocoes-{req.result_type}.csv"
    return Response(
        content=csv_text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/export/json")
async def api_export_json(req: ExportRequest):
    json_text = export_offers_json(req.offers, result_type=req.result_type, query=req.query)
    filename = f"bot-promocoes-{req.result_type}.json"
    return Response(
        content=json_text.encode("utf-8"),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/search", response_model=SearchResponse)
async def api_search(req: SearchRequest):
    try:
        return await orchestrator.search_exact(req)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/similar", response_model=SearchResponse)
async def api_similar(req: SimilarSearchRequest):
    try:
        return await orchestrator.search_similar(req)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
