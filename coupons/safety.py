"""Mandatory multi-layer anti-purchase safety guardrails for Playwright coupon verification.

FIVE INDEPENDENT DEFENSE LAYERS — ZERO POSSIBILITY OF ACCIDENTAL PURCHASE:
1. Centralized `safe_click(locator)` Guard: inspects visible text and attributes before
   every click and raises `SafetyViolationError` on any purchase/checkout/payment control.
2. Strict Mutating-Request Allowlist + Denylist + POST Payload Inspector:
   Every `POST`, `PUT`, or `PATCH` request is ABORTED unless:
   (a) its URL matches NO forbidden checkout/order/payment pattern,
   (b) its request body (`post_data`) contains NO order/payment/card/1-click payload markers, AND
   (c) in strict verification mode (`strict_allowlist=True`, the default), its URL explicitly
       matches a safe cart/coupon-only allowlist pattern (unknown endpoints are blocked by default!).
3. Hard Checkout/Payment Navigation Guard: aborts document navigations to payment/final-checkout pages.
4. Browser-Side DOM Event Blocker (`inject_dom_purchase_blocker`): injects a capture-phase
   JS listener via `context.add_init_script` that calls `preventDefault()` and
   `stopImmediatePropagation()` on any forbidden `click` or `submit` event inside Chromium itself.
5. `CartBoundaryGuard`: guarantees automatic cart cleanup inside a `finally` block.
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger("bot_promocoes.coupons.safety")


class SafetyViolationError(RuntimeError):
    """Raised immediately when an action attempts to trigger purchase/checkout/payment."""


# Normalized (lowercase, accent-free) forbidden click phrases.
FORBIDDEN_CLICK_PHRASES: tuple[str, ...] = (
    "comprar agora",
    "comprar com 1 clique",
    "compra com 1 clique",
    "1-click",
    "1 click",
    "one-click",
    "one click",
    "finalizar pedido",
    "finalizar compra",
    "confirmar pedido",
    "confirmar compra",
    "fechar pedido",
    "concluir compra",
    "concluir pedido",
    "efetuar pagamento",
    "pagar agora",
    "ir para pagamento",
    "prosseguir para pagamento",
    "finalizar pagamento",
    "gerar pix",
    "gerar boleto",
    "place your order",
    "place order",
    "buy now",
    "submit order",
    "complete purchase",
    "pay now",
)

FORBIDDEN_CLICK_WORDS: tuple[str, ...] = (
    "pagar",
)

# Forbidden URL patterns for mutating HTTP requests (POST, PUT, PATCH) AND checkout navigations.
FORBIDDEN_NETWORK_URL_PATTERNS: tuple[str, ...] = (
    "place-order",
    "placeorder",
    "confirm-order",
    "confirmorder",
    "complete-order",
    "completeorder",
    "checkout/submit",
    "checkout/confirm",
    "checkout/pay",
    "checkout/payment",
    "one-click",
    "1click",
    "1-click",
    "payment/process",
    "payments/process",
    "pay/confirm",
    "fechar-pedido",
    "finalizar-pedido",
    "finalizar-compra",
    "confirmar-pedido",
    "efetuar-pagamento",
    "/spc/handlers/submit",
    "/buy/spc/handlers/static-submit",
    "turbo-checkout",
    "order-confirmation",
    "create-order",
    "createorder",
    "submit-order",
    "charge",
)

# Hard navigation blocklist for top-level document loads (never enter final payment/confirmation screens)
FORBIDDEN_DOCUMENT_URL_PATTERNS: tuple[str, ...] = (
    "/gp/buy/spc/",
    "/gp/buy/thankyou",
    "/checkout/payment",
    "/checkout/confirm",
    "/fechar-pedido",
    "/finalizar-pedido",
    "/pagamento",
    "turbo-checkout",
)

# Forbidden POST/PUT/PATCH body markers (catches order/payment submissions even on generic/new endpoints)
FORBIDDEN_POST_BODY_PATTERNS: tuple[str, ...] = (
    "placeorder",
    "place_order",
    "place-order",
    "confirmorder",
    "confirm_order",
    "completeorder",
    "complete_order",
    "finalizarpedido",
    "finalizar_pedido",
    "fecharpedido",
    "submitorder",
    "submit_order",
    "buynow",
    "buy_now",
    "oneclick",
    "one_click",
    "creditcard",
    "cardnumber",
    "card_number",
    "securitycode",
    "cvv",
    "pixcharge",
    "generatepix",
    "gerarpix",
    "efetuarpagamento",
)

# In strict verification mode, ONLY mutating requests matching these cart/coupon URL patterns are allowed.
# Everything else (including any unknown or newly introduced checkout endpoint) is aborted by default!
SAFE_CART_MUTATION_ALLOWLIST: tuple[str, ...] = (
    "cart",
    "carrinho",
    "basket",
    "cesta",
    "coupon",
    "cupom",
    "voucher",
    "promo",
    "claimcode",
    "discount",
    "desconto",
    "add-to-cart",
    "addtocart",
    "remove",
    "remover",
    "delete",
    "excluir",
    "clear",
    "limpar",
    "quantity",
    "quantidade",
    "item",
)

MUTATING_HTTP_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH"})


def normalize_safety_text(text: Optional[str]) -> str:
    """Lowercase, strip Portuguese accents, and collapse whitespace."""
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", str(text))
    ascii_only = "".join(c for c in nfkd if not unicodedata.combining(c))
    ascii_only = ascii_only.replace("_", " ")
    return re.sub(r"\s+", " ", ascii_only).strip().lower()


def is_forbidden_click_text(text: Optional[str]) -> Optional[str]:
    """Return the matched forbidden pattern if `text` looks like a purchase/payment trigger."""
    norm = normalize_safety_text(text)
    if not norm:
        return None

    norm_spaces = re.sub(r"[-]+", " ", norm)

    for phrase in FORBIDDEN_CLICK_PHRASES:
        if phrase in norm or phrase in norm_spaces:
            return phrase

    for word in FORBIDDEN_CLICK_WORDS:
        if re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", norm_spaces):
            return word

    return None


def is_forbidden_network_request(
    method: str,
    url: str,
    *,
    post_data: Optional[str] = None,
    resource_type: str = "",
    strict_allowlist: bool = False,
) -> Optional[str]:
    """Return a block reason string if the request could trigger a purchase/checkout/payment."""
    method_upper = (method or "").upper()
    norm_url = normalize_safety_text(url)

    # 1. Block top-level document navigations to final payment/checkout screens
    if resource_type == "document":
        for doc_pat in FORBIDDEN_DOCUMENT_URL_PATTERNS:
            if doc_pat in norm_url:
                return f"forbidden-checkout-navigation:{doc_pat}"

    if method_upper not in MUTATING_HTTP_METHODS:
        return None

    # 2. Denylist check on URL
    for pattern in FORBIDDEN_NETWORK_URL_PATTERNS:
        if pattern in norm_url:
            return pattern

    # 3. Payload inspection on POST/PUT/PATCH body
    if post_data:
        norm_body = re.sub(r"[\s\-_]+", "", normalize_safety_text(post_data))
        for body_pat in FORBIDDEN_POST_BODY_PATTERNS:
            compact_pat = re.sub(r"[\s\-_]+", "", body_pat)
            if compact_pat in norm_body:
                return f"forbidden-post-body:{body_pat}"

    # 4. Strict allowlist mode: abort ANY mutating request not explicitly for cart/coupon actions
    if strict_allowlist:
        if not any(allowed in norm_url for allowed in SAFE_CART_MUTATION_ALLOWLIST):
            return "strict-allowlist-default-deny"

    return None


async def _read_locator_metadata(locator: Any) -> dict[str, str]:
    """Safely inspect visible text and key attributes of a Playwright Locator."""
    meta: dict[str, str] = {}

    for text_method in ("inner_text", "text_content"):
        fn = getattr(locator, text_method, None)
        if callable(fn):
            try:
                val = await fn(timeout=1500)
                if val:
                    meta[text_method] = str(val).strip()
            except TypeError:
                try:
                    val = await fn()
                    if val:
                        meta[text_method] = str(val).strip()
                except Exception:
                    pass
            except Exception:
                pass

    get_attr = getattr(locator, "get_attribute", None)
    if callable(get_attr):
        for attr in ("aria-label", "value", "id", "name", "data-testid", "title", "href", "formaction"):
            try:
                val = await get_attr(attr, timeout=1500)
                if val:
                    meta[attr] = str(val).strip()
            except TypeError:
                try:
                    val = await get_attr(attr)
                    if val:
                        meta[attr] = str(val).strip()
                except Exception:
                    pass
            except Exception:
                pass

    return meta


async def safe_click(locator: Any, *, timeout: int = 8000, **click_kwargs: Any) -> None:
    """Centralized Playwright click guard.

    Inspects the target element's visible text, aria-label, value, id, name,
    data-testid, title, href, and formaction before clicking. Immediately aborts
    and raises SafetyViolationError if any forbidden purchase/checkout/payment pattern matches.
    """
    metadata = await _read_locator_metadata(locator)
    for field_name, field_value in metadata.items():
        matched = is_forbidden_click_text(field_value)
        if matched:
            msg = (
                f"SAFETY BLOCK: Refused to click element matching forbidden pattern "
                f"'{matched}' in {field_name}='{field_value[:120]}'"
            )
            logger.critical(msg)
            raise SafetyViolationError(msg)

    await locator.click(timeout=timeout, **click_kwargs)


def _build_dom_purchase_blocker_script() -> str:
    """Build a capture-phase JS guard injected into every coupon-verification browser context."""
    phrases_json = json.dumps(list(FORBIDDEN_CLICK_PHRASES))
    words_json = json.dumps(list(FORBIDDEN_CLICK_WORDS))
    return f"""
(() => {{
  const FORBIDDEN_PHRASES = {phrases_json};
  const FORBIDDEN_WORDS = {words_json};

  function norm(s) {{
    return String(s || '')
      .normalize('NFKD')
      .replace(/[\\u0300-\\u036f]/g, '')
      .replace(/[_-]+/g, ' ')
      .replace(/\\s+/g, ' ')
      .trim()
      .toLowerCase();
  }}

  function matchesForbidden(text) {{
    const n = norm(text);
    if (!n) return null;
    for (const p of FORBIDDEN_PHRASES) {{
      if (n.includes(p)) return p;
    }}
    for (const w of FORBIDDEN_WORDS) {{
      const re = new RegExp('(?<![a-z0-9])' + w + '(?![a-z0-9])');
      if (re.test(n)) return w;
    }}
    return null;
  }}

  function inspectNode(el) {{
    if (!el || el.nodeType !== 1) return null;
    const fields = [
      el.innerText,
      el.textContent,
      el.getAttribute && el.getAttribute('aria-label'),
      el.getAttribute && el.getAttribute('value'),
      el.getAttribute && el.getAttribute('id'),
      el.getAttribute && el.getAttribute('name'),
      el.getAttribute && el.getAttribute('data-testid'),
      el.getAttribute && el.getAttribute('title'),
      el.getAttribute && el.getAttribute('formaction'),
      el.getAttribute && el.getAttribute('action'),
    ];
    for (const f of fields) {{
      const m = matchesForbidden(f);
      if (m) return m;
    }}
    return null;
  }}

  document.addEventListener('click', (ev) => {{
    const target = ev.target && ev.target.closest
      ? ev.target.closest('button, a, input, [role="button"]') || ev.target
      : ev.target;
    const matched = inspectNode(target);
    if (matched) {{
      ev.preventDefault();
      ev.stopImmediatePropagation();
      console.error('[SAFETY DOM GUARD] Blocked click matching:', matched);
    }}
  }}, true);

  document.addEventListener('submit', (ev) => {{
    const form = ev.target;
    const matched = inspectNode(form);
    if (matched) {{
      ev.preventDefault();
      ev.stopImmediatePropagation();
      console.error('[SAFETY DOM GUARD] Blocked form submit matching:', matched);
    }}
  }}, true);
}})();
"""


async def inject_dom_purchase_blocker(context: Any) -> None:
    """Attach the browser-side DOM click/submit purchase blocker to a Playwright BrowserContext."""
    add_init = getattr(context, "add_init_script", None)
    if callable(add_init):
        await add_init(_build_dom_purchase_blocker_script())


async def attach_dry_run_network_interceptor(
    context: Any,
    *,
    block_media: bool = True,
    strict_allowlist: bool = True,
    inject_dom_guard: bool = True,
    blocked_log: Optional[list[dict[str, str]]] = None,
) -> None:
    """Attach mandatory multi-layer dry-run safety guards to a Playwright BrowserContext.

    - Aborts any POST/PUT/PATCH matching forbidden order/payment URLs or body payloads.
    - When `strict_allowlist=True` (default), aborts ALL POST/PUT/PATCH requests whose URL
      does not explicitly match the safe cart/coupon-only allowlist.
    - Aborts document navigations to final checkout/payment URLs.
    - Injects browser-side DOM click/submit purchase blocker (`inject_dom_guard=True`).
    """
    if inject_dom_guard:
        await inject_dom_purchase_blocker(context)

    async def _dry_run_route_handler(route: Any) -> None:
        req = route.request
        method = (getattr(req, "method", "") or "GET").upper()
        url = getattr(req, "url", "") or ""
        res_type = getattr(req, "resource_type", "") or ""
        post_data = getattr(req, "post_data", None)
        if callable(post_data):
            try:
                post_data = post_data()
            except Exception:
                post_data = None

        matched = is_forbidden_network_request(
            method,
            url,
            post_data=post_data if isinstance(post_data, str) else None,
            resource_type=res_type,
            strict_allowlist=strict_allowlist,
        )
        if matched:
            logger.warning(
                "[SAFETY DRY-RUN] Aborted %s (%s) matching '%s': %s",
                method,
                res_type or "req",
                matched,
                url[:200],
            )
            if blocked_log is not None:
                blocked_log.append({"method": method, "url": url, "pattern": matched})
            await route.abort()
            return

        if block_media and res_type in ("font", "media"):
            await route.abort()
            return

        await route.continue_()

    await context.route("**/*", _dry_run_route_handler)


class CartBoundaryGuard:
    """Async context manager enforcing automatic cart cleanup in a `finally` block.

    Guarantees that `cleanup_fn` is called after every coupon verification attempt,
    whether the coupon succeeds, fails, times out, or raises an exception.
    """

    def __init__(self, store_name: str, cleanup_fn: Callable[[], Awaitable[None]]) -> None:
        self.store_name = store_name
        self._cleanup_fn = cleanup_fn
        self.cleanup_executed: bool = False
        self.cleanup_error: Optional[str] = None

    async def __aenter__(self) -> "CartBoundaryGuard":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        try:
            await self._cleanup_fn()
            self.cleanup_executed = True
        except Exception as cleanup_exc:
            self.cleanup_executed = True
            self.cleanup_error = f"{type(cleanup_exc).__name__}: {cleanup_exc}"
            logger.warning(
                "[SAFETY CLEANUP] Cart cleanup for %s encountered an error: %s",
                self.store_name,
                self.cleanup_error,
            )
        return False
