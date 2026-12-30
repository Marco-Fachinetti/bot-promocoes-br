"""Strict Brazilian coupon math & final verified price calculator."""
from __future__ import annotations

from typing import Optional

from models import (
    CouponDiscountType,
    CouponInfo,
    CouponVerificationTier,
    PriceInfo,
    ProductOffer,
)

VERIFIED_TIERS = frozenset({
    CouponVerificationTier.NATIVE_ON_PAGE,
    CouponVerificationTier.VERIFIED_IN_CART,
})


def compute_coupon_discount(
    price: PriceInfo,
    coupon: CouponInfo,
) -> tuple[float, Optional[float], bool]:
    """Compute exact BRL discount and final price respecting Brazilian PIX stacking rules.

    Returns:
        (effective_savings_vs_effective_price, final_price, eligible)
    """
    eff_price = price.effective_price
    if eff_price is None or eff_price <= 0:
        return 0.0, eff_price, False

    # Choose the price base the coupon applies to
    if coupon.stacks_with_pix:
        base_price = price.pix_price if (price.pix_price and price.pix_price > 0) else eff_price
    else:
        # Non-PIX-stacking coupon applies to regular/card price
        base_price = (
            price.regular_price
            if (price.regular_price and price.regular_price > 0)
            else (price.installment_total if (price.installment_total and price.installment_total > 0) else eff_price)
        )

    if base_price is None or base_price <= 0:
        return 0.0, eff_price, False

    # Check minimum spend (pedido mínimo)
    if coupon.min_spend is not None and base_price < coupon.min_spend:
        return 0.0, eff_price, False

    # Compute raw discount
    if coupon.discount_type == CouponDiscountType.FLAT:
        raw_discount = coupon.discount_value
    elif coupon.discount_type == CouponDiscountType.PERCENT:
        raw_discount = base_price * (coupon.discount_value / 100.0)
    else:
        return 0.0, eff_price, False

    # Apply max discount cap (teto de desconto)
    if coupon.max_discount is not None:
        raw_discount = min(raw_discount, coupon.max_discount)

    # Cap at base price so final price never goes negative
    raw_discount = round(min(raw_discount, base_price), 2)
    if raw_discount <= 0:
        return 0.0, eff_price, False

    candidate_final = round(max(0.0, base_price - raw_discount), 2)

    # Strictly verify that applying the coupon actually beats the store's effective (e.g. PIX) price
    if candidate_final >= eff_price:
        return 0.0, eff_price, False

    net_savings = round(eff_price - candidate_final, 2)
    return net_savings, candidate_final, True


def apply_coupons_to_offer(
    offer: ProductOffer,
    verified_candidates: list[CouponInfo],
    unverified_candidates: Optional[list[CouponInfo]] = None,
) -> ProductOffer:
    """Attach the best strictly verified coupon to `offer` and compute `final_verified_price`.

    - ONLY coupons with `verified=True` and `verification_tier in (NATIVE_ON_PAGE, VERIFIED_IN_CART)`
      may alter `final_verified_price`.
    - `unverified_candidates` are stored in `offer.unverified_coupons` ONLY for collapsed display
      and NEVER alter `final_verified_price`.
    """
    eff_price = offer.price.effective_price
    best_coupon: Optional[CouponInfo] = None
    best_final: Optional[float] = eff_price

    for c in verified_candidates:
        if not c.verified or c.verification_tier not in VERIFIED_TIERS:
            continue

        # If cart verification already measured an exact BRL discount directly from cart DOM,
        # keep it if valid; otherwise calculate from discount_type/value/cap/min_spend/PIX rules.
        if (
            c.verification_tier == CouponVerificationTier.VERIFIED_IN_CART
            and c.computed_discount > 0
            and eff_price is not None
        ):
            discount = round(min(c.computed_discount, eff_price), 2)
            final_p = round(max(0.0, eff_price - discount), 2)
            eligible = discount > 0 and final_p < eff_price
        else:
            discount, final_p, eligible = compute_coupon_discount(offer.price, c)

        if not eligible or final_p is None:
            continue

        if best_final is None or final_p < best_final:
            best_final = final_p
            best_coupon = c.model_copy(update={"computed_discount": discount})

    offer.verified_coupon = best_coupon
    offer.final_verified_price = best_final if best_final is not None else eff_price

    # Attach unverified candidates strictly without altering final_verified_price
    clean_unverified: list[CouponInfo] = []
    if unverified_candidates:
        seen_codes: set[str] = set()
        for uc in unverified_candidates:
            key = (uc.code or uc.label).strip().upper()
            if key in seen_codes:
                continue
            seen_codes.add(key)
            clean_unverified.append(
                uc.model_copy(
                    update={
                        "verified": False,
                        "verification_tier": CouponVerificationTier.UNVERIFIED_CANDIDATE,
                    }
                )
            )
    offer.unverified_coupons = clean_unverified[:5]
    return offer
