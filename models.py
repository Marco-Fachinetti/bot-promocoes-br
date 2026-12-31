from __future__ import annotations

from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field


class StoreName(str, Enum):
    MERCADO_LIVRE = "mercadolivre"
    AMAZON = "amazon"
    KABUM = "kabum"
    PICHAU = "pichau"
    TERABYTESHOP = "terabyteshop"
    MAGALU = "magalu"
    CARREFOUR = "carrefour"
    FASTSHOP = "fastshop"
    CASASBAHIA = "casasbahia"
    PONTOFRIO = "pontofrio"
    SHOPEE = "shopee"
    ALIEXPRESS = "aliexpress"


class SellerTier(str, Enum):
    OFFICIAL_1P = "1P Official"
    VERIFIED_3P = "3P Verified Marketplace"
    STANDARD_3P = "3P Marketplace"


class CouponDiscountType(str, Enum):
    FLAT = "flat"
    PERCENT = "percent"


class CouponVerificationTier(str, Enum):
    NATIVE_ON_PAGE = "Native On-Page"
    VERIFIED_IN_CART = "Verified in Cart"
    UNVERIFIED_CANDIDATE = "Unverified — Test at Checkout"


class CouponInfo(BaseModel):
    """Structured coupon metadata and verification state."""
    code: Optional[str] = Field(default=None, description="Coupon code to type, or None for checkbox coupons")
    label: str = Field(..., description="Human-readable coupon summary")
    discount_type: CouponDiscountType = CouponDiscountType.FLAT
    discount_value: float = Field(..., gt=0, description="BRL amount if flat, or percentage (e.g. 10.0) if percent")
    max_discount: Optional[float] = Field(default=None, gt=0, description="Maximum discount cap (teto de desconto)")
    min_spend: Optional[float] = Field(default=None, gt=0, description="Minimum order value (pedido mínimo)")
    stacks_with_pix: bool = Field(default=True, description="True if coupon stacks on top of PIX cash price")
    conditions: Optional[str] = Field(default=None, description="Extra conditions (Prime, App-only, category, etc.)")
    verification_tier: CouponVerificationTier = CouponVerificationTier.NATIVE_ON_PAGE
    verified: bool = Field(default=False, description="True ONLY if Tier 1 native on-page or Tier 2 confirmed in cart")
    computed_discount: float = Field(default=0.0, ge=0.0, description="Exact BRL discount computed for this offer")
    source: Optional[str] = Field(default=None, description="Origin of the coupon (store page, pelando, cart, etc.)")
    is_checkbox: bool = Field(default=False, description="True if applied via an on-page checkbox (no code to type)")


class PriceInfo(BaseModel):
    """Brazilian pricing breakdown (PIX/cash vs installment)."""
    pix_price: Optional[float] = Field(default=None, description="Cash / PIX price in BRL")
    regular_price: Optional[float] = Field(default=None, description="Regular/card price in BRL")
    original_price: Optional[float] = Field(default=None, description="Strikethrough/list price in BRL")
    installment_count: Optional[int] = Field(default=None, description="Number of installments")
    installment_value: Optional[float] = Field(default=None, description="Value per installment in BRL")
    installment_total: Optional[float] = Field(default=None, description="Total installment price in BRL")
    interest_free: bool = Field(default=False, description="True if 'sem juros'")
    raw_price_text: Optional[str] = None

    @property
    def effective_price(self) -> Optional[float]:
        """Lowest valid cash/display price for sorting and comparisons."""
        candidates = [p for p in (self.pix_price, self.regular_price, self.installment_total) if p and p > 0]
        return min(candidates) if candidates else None


class ProductSpec(BaseModel):
    """Normalized product identity and functional specifications."""
    raw_input: str
    normalized_title: str
    brand: Optional[str] = None
    model: Optional[str] = None
    ean: Optional[str] = None
    category: Optional[str] = None
    specs: dict[str, str] = Field(default_factory=dict)
    spec_tokens: list[str] = Field(default_factory=list)
    reference_price: Optional[float] = None
    source_url: Optional[str] = None


class ProductOffer(BaseModel):
    """A verified, sanitized product offer from a whitelisted Brazilian store."""
    id: str
    title: str
    store: StoreName
    store_display_name: str
    url: str
    image_url: Optional[str] = None
    price: PriceInfo
    seller_name: Optional[str] = None
    seller_tier: SellerTier = SellerTier.STANDARD_3P
    seller_badge: Optional[str] = None
    in_stock: bool = True
    brand: Optional[str] = None
    extracted_specs: list[str] = Field(default_factory=list)
    rating: Optional[float] = None
    review_count: Optional[int] = None
    # Similarity / alternative product fields
    similarity_score: Optional[float] = None
    savings_vs_original: Optional[float] = None
    savings_label: Optional[str] = None
    # Phase 2: Verified & unverified coupon fields
    verified_coupon: Optional[CouponInfo] = None
    unverified_coupons: list[CouponInfo] = Field(default_factory=list)
    final_verified_price: Optional[float] = None
    raw_meta: dict[str, Any] = Field(default_factory=dict, exclude=True)

    @property
    def effective_final_price(self) -> Optional[float]:
        """Lowest strictly verified price (after verified coupons only)."""
        if self.final_verified_price is not None and self.final_verified_price > 0:
            return self.final_verified_price
        return self.price.effective_price


class StoreStatus(BaseModel):
    store: StoreName
    store_display_name: str
    ok: bool = True
    count: int = 0
    warning: Optional[str] = None
    elapsed_ms: int = 0
    status_type: str = "success"  # "success" | "timeout" | "captcha" | "fallback" | "error"
    via_fallback: bool = False


DEFAULT_ENABLED_STORES: list[StoreName] = [
    StoreName.MERCADO_LIVRE,
    StoreName.AMAZON,
    StoreName.KABUM,
    StoreName.PICHAU,
    StoreName.TERABYTESHOP,
    StoreName.MAGALU,
    StoreName.CARREFOUR,
    StoreName.ALIEXPRESS,
]


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=2, description="Product name/keywords or direct product URL")
    stores: list[StoreName] = Field(
        default_factory=lambda: list(DEFAULT_ENABLED_STORES)
    )
    max_price: Optional[float] = Field(default=None, gt=0)
    official_only: bool = False
    working_coupons_only: bool = False
    enable_deep_cart_verification: bool = False
    limit_per_store: int = Field(default=15, ge=1, le=40)


class SimilarSearchRequest(BaseModel):
    query: str = Field(..., min_length=2, description="Original product title, query, or URL")
    reference_price: Optional[float] = Field(default=None, gt=0)
    reference_brand: Optional[str] = None
    stores: list[StoreName] = Field(
        default_factory=lambda: list(DEFAULT_ENABLED_STORES)
    )
    max_price: Optional[float] = Field(default=None, gt=0)
    official_only: bool = False
    working_coupons_only: bool = False
    enable_deep_cart_verification: bool = False
    include_same_brand: bool = False
    limit_per_store: int = Field(default=15, ge=1, le=40)


class SearchResponse(BaseModel):
    query: str
    extracted_spec: ProductSpec
    generated_similar_query: Optional[str] = None
    offers: list[ProductOffer] = Field(default_factory=list)
    filtered_out_count: int = 0
    store_statuses: list[StoreStatus] = Field(default_factory=list)
    dry_run_safe_mode: bool = True
    deep_cart_verification_enabled: bool = False
    coupon_summary: dict[str, Any] = Field(default_factory=dict)
