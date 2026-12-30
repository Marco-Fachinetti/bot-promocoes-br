"""Export utilities for Exact Product and Similar Products results (CSV and JSON)."""
from __future__ import annotations

import csv
import io
import json
from typing import Any

from models import ProductOffer

EXPORT_CSV_COLUMNS: tuple[str, ...] = (
    "result_type",
    "store",
    "title",
    "brand",
    "original_price",
    "strikethrough_price",
    "verified_coupon_code",
    "verified_coupon_discount",
    "verified_coupon_tier",
    "final_verified_price",
    "seller_type",
    "seller_name",
    "similarity_score",
    "savings_vs_original",
    "clean_url",
)


def offers_to_export_rows(
    offers: list[ProductOffer],
    *,
    result_type: str = "exact",
) -> list[dict[str, Any]]:
    """Convert ProductOffer instances into flat, standardized export records."""
    rows: list[dict[str, Any]] = []
    for o in offers:
        base_price = o.price.effective_price
        final_price = o.effective_final_price
        vc = o.verified_coupon if (o.verified_coupon and o.verified_coupon.verified) else None

        rows.append({
            "result_type": result_type,
            "store": o.store_display_name,
            "title": o.title,
            "brand": o.brand or "",
            "original_price": round(base_price, 2) if base_price is not None else "",
            "strikethrough_price": round(o.price.original_price, 2) if o.price.original_price is not None else "",
            "verified_coupon_code": (vc.code or ("ON-PAGE CHECKBOX" if vc.is_checkbox else "")) if vc else "",
            "verified_coupon_discount": round(vc.computed_discount, 2) if vc and vc.computed_discount > 0 else 0.0,
            "verified_coupon_tier": vc.verification_tier.value if vc else "",
            "final_verified_price": round(final_price, 2) if final_price is not None else "",
            "seller_type": o.seller_tier.value,
            "seller_name": o.seller_name or "",
            "similarity_score": round(o.similarity_score, 4) if o.similarity_score is not None else "",
            "savings_vs_original": round(o.savings_vs_original, 2) if o.savings_vs_original is not None else "",
            "clean_url": o.url,
        })
    return rows


def export_offers_csv(
    offers: list[ProductOffer],
    *,
    result_type: str = "exact",
) -> str:
    """Serialize offers into RFC-4180 CSV with UTF-8 BOM for clean Excel compatibility."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(EXPORT_CSV_COLUMNS), extrasaction="ignore")
    writer.writeheader()
    for row in offers_to_export_rows(offers, result_type=result_type):
        writer.writerow(row)
    return "\ufeff" + buf.getvalue()


def export_offers_json(
    offers: list[ProductOffer],
    *,
    result_type: str = "exact",
    query: str = "",
) -> str:
    """Serialize offers into pretty-printed UTF-8 JSON."""
    payload = {
        "result_type": result_type,
        "query": query,
        "count": len(offers),
        "offers": offers_to_export_rows(offers, result_type=result_type),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)
