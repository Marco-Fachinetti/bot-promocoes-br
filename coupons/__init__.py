"""Phase 2: Real Working Coupon Discovery & Verification Engine."""

from coupons.safety import (
    CartBoundaryGuard,
    SafetyViolationError,
    attach_dry_run_network_interceptor,
    is_forbidden_click_text,
    is_forbidden_network_request,
    safe_click,
)

__all__ = [
    "CartBoundaryGuard",
    "SafetyViolationError",
    "attach_dry_run_network_interceptor",
    "is_forbidden_click_text",
    "is_forbidden_network_request",
    "safe_click",
]
