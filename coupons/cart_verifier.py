"""Tier 2 Live Cart Coupon Verification (Playwright with Mandatory Safety Guardrails).

- KaBuM! Guest Cart Verification: anonymous headless Chromium context (no login),
  adds product to cart, tests candidate codes, records exact discount, clears cart in `finally`.
- Amazon BR & Mercado Livre Optional Authenticated Cart Verification: uses local
  Playwright `user_data_dir` created by `login_session.py`, tests strictly up to the
  promo-code field under the mandatory dry-run network interceptor & `safe_click()`,
  always clearing the cart in `finally`.
"""
from __future__ import annotations

import asyncio
import logging
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from coupons.safety import (
    CartBoundaryGuard,
    SafetyViolationError,
    attach_dry_run_network_interceptor,
    safe_click,
)
from models import (
    CouponDiscountType,
    CouponInfo,
    CouponVerificationTier,
    ProductOffer,
    StoreName,
)
from utils.brl_parser import format_brl, parse_brl_amount

logger = logging.getLogger("bot_promocoes.coupons.cart_verifier")

_CART_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

SESSIONS_DIR = (
    Path(sys.executable).resolve().parent / "sessions"
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent.parent / "sessions"
)
_CART_SEMAPHORE = asyncio.Semaphore(2)

_INVALID_COUPON_PATTERNS = (
    "cupom invalido",
    "cupom inválido",
    "expirado",
    "nao aplicavel",
    "não aplicável",
    "nao e valido",
    "não é válido",
    "nao encontrado",
    "não encontrado",
    "codigo invalido",
    "código inválido",
    "valor minimo",
    "valor mínimo",
    "pedido minimo",
    "pedido mínimo",
    "esgotado",
    "nao pode ser aplicado",
    "não pode ser aplicado",
    "promocao encerrada",
    "promoção encerrada",
)


@dataclass
class CartVerificationResult:
    verified_coupons: list[CouponInfo] = field(default_factory=list)
    tested_codes: list[str] = field(default_factory=list)
    failed_codes: list[str] = field(default_factory=list)
    cleanup_executed: bool = False
    blocked_requests: list[dict[str, str]] = field(default_factory=list)
    warning: Optional[str] = None


def get_session_dir(store: StoreName) -> Path:
    return SESSIONS_DIR / store.value


def has_saved_session(store: StoreName) -> bool:
    """Return True if a local persistent login session exists for `store`."""
    sdir = get_session_dir(store)
    if not sdir.exists() or not sdir.is_dir():
        return False
    # Check for typical Chromium profile files created after login
    markers = (
        sdir / "Default" / "Network" / "Cookies",
        sdir / "Default" / "Cookies",
        sdir / "Local State",
    )
    return any(p.exists() for p in markers)


GUEST_CART_STORES: frozenset[StoreName] = frozenset({
    StoreName.KABUM,
    StoreName.PICHAU,
    StoreName.TERABYTESHOP,
    StoreName.MAGALU,
})

AUTH_CART_STORES: frozenset[StoreName] = frozenset({
    StoreName.AMAZON,
    StoreName.MERCADO_LIVRE,
    StoreName.SHOPEE,
})


def get_session_status() -> dict[str, bool]:
    return {
        StoreName.AMAZON.value: has_saved_session(StoreName.AMAZON),
        StoreName.MERCADO_LIVRE.value: has_saved_session(StoreName.MERCADO_LIVRE),
        StoreName.SHOPEE.value: has_saved_session(StoreName.SHOPEE),
        StoreName.KABUM.value: True,  # Guest cart requires no login
        StoreName.PICHAU.value: True,  # Guest cart requires no login
        StoreName.TERABYTESHOP.value: True,  # Guest cart requires no login
        StoreName.MAGALU.value: True,  # Guest cart requires no login (when accessible)
    }


def _is_invalid_coupon_response(text: str) -> bool:
    lower = (text or "").lower()
    return any(p in lower for p in _INVALID_COUPON_PATTERNS)


def _extract_discount_from_cart_text(text: str) -> Optional[float]:
    """Parse an explicit discount value such as '- R$ 25,00' or 'Desconto cupom: R$ 25,00'."""
    if not text:
        return None
    patterns = (
        r"(?:cupom|desconto)[^R\n]{0,40}[-–]\s*R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)",
        r"[-–]\s*R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)",
        r"(?:cupom\s*aplicado|desconto\s*do\s*cupom)[^R\n]{0,30}R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\d+(?:,\d{2})?)",
    )
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            amt = parse_brl_amount(m.group(1))
            if amt and amt > 0:
                return amt
    return None


async def _try_click_first(page, selectors: tuple[str, ...], *, timeout: int = 4000) -> bool:
    """Safely click the first visible matching selector via `safe_click`."""
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=1200):
                await safe_click(loc, timeout=timeout)
                return True
        except SafetyViolationError:
            # Never swallow safety violations
            raise
        except Exception:
            continue
    return False


async def _clear_kabum_cart(page) -> None:
    """Remove all items from KaBuM! guest cart (runs unconditionally inside `finally`)."""
    try:
        if "kabum.com.br/carrinho" not in (page.url or ""):
            await page.goto("https://www.kabum.com.br/carrinho", wait_until="domcontentloaded", timeout=12000)
            await page.wait_for_timeout(800)

        # Try bulk "Remover todos os produtos" button first
        removed = await _try_click_first(
            page,
            (
                "button:has-text('Remover todos')",
                "button:has-text('Limpar carrinho')",
                "button[aria-label*='Remover' i]",
                "button:has-text('Remover')",
                "[data-testid*='remove' i]",
            ),
            timeout=3500,
        )
        if removed:
            await page.wait_for_timeout(500)
            # Confirm removal modal if shown ("Sim" / "Remover")
            await _try_click_first(
                page,
                (
                    "button:has-text('Sim')",
                    "button:has-text('Confirmar remoção')",
                    "button:has-text('Remover')",
                ),
                timeout=2500,
            )
            await page.wait_for_timeout(500)
    except SafetyViolationError:
        raise
    except Exception as exc:
        logger.debug("[kabum] Guest cart cleanup note: %s", type(exc).__name__)


async def verify_kabum_guest_cart(
    offer: ProductOffer,
    candidates: list[CouponInfo],
    *,
    max_codes: int = 3,
    timeout_ms: int = 18000,
) -> CartVerificationResult:
    """Verify candidate coupons on KaBuM! using an anonymous headless guest cart.

    Enforces `safe_click()`, mandatory dry-run network interceptor, and `CartBoundaryGuard`
    automatic cart cleanup in `finally`.
    """
    result = CartVerificationResult()
    codes_to_test = [c for c in candidates if c.code][:max_codes]
    if not codes_to_test:
        return result


    async with _CART_SEMAPHORE:
        context = None
        page = None
        try:
            from scrapers.base import BrowserManager

            browser = await BrowserManager.get_browser()
            context = await browser.new_context(
                user_agent=_CART_USER_AGENT,
                locale="pt-BR",
                timezone_id="America/Sao_Paulo",
                viewport={"width": 1366, "height": 900},
            )
            await attach_dry_run_network_interceptor(
                context,
                block_media=True,
                blocked_log=result.blocked_requests,
            )
            page = await context.new_page()

            async with CartBoundaryGuard("KaBuM!", lambda: _clear_kabum_cart(page)) as guard:
                # 1. Navigate to product page
                await page.goto(offer.url, wait_until="domcontentloaded", timeout=timeout_ms)
                await page.wait_for_timeout(1200)

                # Dismiss cookie consent banner if present
                await _try_click_first(
                    page,
                    (
                        "#onetrust-accept-btn-handler",
                        "button:has-text('Entendi')",
                        "button:has-text('Aceitar')",
                    ),
                    timeout=2000,
                )

                # 2. Add product to guest cart via safe_click (KaBuM! uses "COMPRAR" or "Adicionar ao carrinho")
                added = await _try_click_first(
                    page,
                    (
                        "button:has-text('ADICIONAR AO CARRINHO')",
                        "button:has-text('Adicionar ao carrinho')",
                        "button[data-testid*='add-to-cart' i]",
                        "button.buttonBuy",
                        "button:has-text('COMPRAR')",
                    ),
                    timeout=5000,
                )
                if not added:
                    result.warning = "KaBuM! add-to-cart button not found"
                    return result


                await page.wait_for_timeout(1500)

                # 3. Navigate to cart page
                if "kabum.com.br/carrinho" not in (page.url or ""):
                    await page.goto("https://www.kabum.com.br/carrinho", wait_until="domcontentloaded", timeout=timeout_ms)
                    await page.wait_for_timeout(1500)

                # Read baseline cart text for price comparison
                baseline_total = await _read_kabum_cart_total(page)

                # 4. Test each candidate coupon code in the cart coupon field
                for cand in codes_to_test:
                    code = (cand.code or "").strip().upper()
                    if not code:
                        continue
                    result.tested_codes.append(code)

                    applied_ok = await _fill_and_apply_kabum_coupon(page, code)
                    if not applied_ok:
                        result.failed_codes.append(code)
                        continue

                    await page.wait_for_timeout(2000)

                    # Inspect targeted coupon feedback & summary area (never dump full HTML)
                    feedback_text = await _read_targeted_cart_feedback(page)
                    if _is_invalid_coupon_response(feedback_text):
                        result.failed_codes.append(code)
                        continue

                    discount = _extract_discount_from_cart_text(feedback_text)
                    new_total = await _read_kabum_cart_total(page)
                    if (discount is None or discount <= 0) and baseline_total and new_total and new_total < baseline_total:
                        discount = round(baseline_total - new_total, 2)

                    if discount and discount > 0:
                        verified_coupon = CouponInfo(
                            code=code,
                            label=f"Cupom {code} (-{format_brl(discount)})",
                            discount_type=CouponDiscountType.FLAT,
                            discount_value=discount,
                            stacks_with_pix=True,
                            conditions=cand.conditions,
                            verification_tier=CouponVerificationTier.VERIFIED_IN_CART,
                            verified=True,
                            computed_discount=discount,
                            source="kabum_guest_cart",
                            is_checkbox=False,
                        )
                        result.verified_coupons.append(verified_coupon)
                    else:
                        result.failed_codes.append(code)

            result.cleanup_executed = guard.cleanup_executed
        except SafetyViolationError as exc:
            result.warning = f"Safety guard triggered: {exc}"
        except asyncio.TimeoutError:
            result.warning = "KaBuM! guest cart verification timed out"
        except Exception as exc:
            result.warning = f"KaBuM! guest cart error: {type(exc).__name__}"
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass

    return result



async def _fill_and_apply_kabum_coupon(page, code: str) -> bool:
    input_selectors = (
        "input[name*='cupom' i]",
        "input[placeholder*='cupom' i]",
        "input[id*='cupom' i]",
        "input[data-testid*='cupom' i]",
        "input[name*='coupon' i]",
    )
    filled = False
    for sel in input_selectors:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=1500):
                await loc.fill("")
                await loc.fill(code)
                filled = True
                break
        except Exception:
            continue

    if not filled:
        return False

    return await _try_click_first(
        page,
        (
            "button:has-text('APLICAR CUPOM')",
            "button:has-text('APLICAR')",
            "button:has-text('Aplicar')",
            "button[data-testid*='cupom' i]",
            "button[id*='cupom' i]",
        ),
        timeout=3500,
    )


async def _read_kabum_cart_total(page) -> Optional[float]:
    for sel in (
        "[data-testid*='total' i]",
        "[class*='totalPix' i]",
        "[class*='cartTotal' i]",
        "#valorTotal",
        "section:has-text('Resumo') b, section:has-text('Resumo') strong",
    ):
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=1000):
                txt = await loc.inner_text(timeout=1000)
                val = parse_brl_amount(txt)
                if val and val > 0:
                    return val
        except Exception:
            continue
    return None


async def _read_targeted_cart_feedback(page) -> str:
    """Read only targeted coupon feedback / summary elements (never full HTML)."""
    snippets: list[str] = []
    for sel in (
        "[role='alert']",
        "[class*='cupom' i]",
        "[class*='coupon' i]",
        "[class*='desconto' i]",
        "[class*='discount' i]",
        "[class*='toast' i]",
        "[id*='resumo' i]",
    ):
        try:
            locs = page.locator(sel)
            count = min(await locs.count(), 4)
            for idx in range(count):
                txt = (await locs.nth(idx).inner_text(timeout=800) or "").strip()
                if txt and len(txt) <= 240:
                    snippets.append(txt)
        except Exception:
            continue
    return " | ".join(snippets)


async def _clear_amazon_or_ml_cart(page, store: StoreName) -> None:
    """Remove item from Amazon BR or Mercado Livre cart (always runs in `finally`)."""
    try:
        if store == StoreName.AMAZON:
            if "/gp/cart" not in (page.url or "") and "/cart" not in (page.url or ""):
                await page.goto("https://www.amazon.com.br/gp/cart/view.html", wait_until="domcontentloaded", timeout=12000)
                await page.wait_for_timeout(800)
            await _try_click_first(
                page,
                (
                    "input[value='Excluir']",
                    "input[data-action='delete']",
                    "button[aria-label*='Excluir' i]",
                    "span[data-action='delete'] input",
                ),
                timeout=3500,
            )
        elif store == StoreName.MERCADO_LIVRE:
            if "/gz/cart" not in (page.url or ""):
                await page.goto("https://www.mercadolivre.com.br/gz/cart", wait_until="domcontentloaded", timeout=12000)
                await page.wait_for_timeout(800)
            await _try_click_first(
                page,
                (
                    "button:has-text('Excluir')",
                    "a:has-text('Excluir')",
                    "button[aria-label*='Excluir' i]",
                ),
                timeout=3500,
            )
        elif store == StoreName.SHOPEE:
            if "shopee.com.br/cart" not in (page.url or ""):
                await page.goto("https://shopee.com.br/cart", wait_until="domcontentloaded", timeout=12000)
                await page.wait_for_timeout(1000)
            await _try_click_first(
                page,
                (
                    "button:has-text('Excluir')",
                    "button:has-text('Remover')",
                    "button[aria-label*='Excluir' i]",
                ),
                timeout=3500,
            )
    except SafetyViolationError:
        raise
    except Exception as exc:
        logger.debug("[%s] Auth cart cleanup note: %s", store.value, type(exc).__name__)


async def verify_authenticated_cart(
    store: StoreName,
    offer: ProductOffer,
    candidates: list[CouponInfo],
    *,
    max_codes: int = 2,
    timeout_ms: int = 18000,
) -> CartVerificationResult:
    """Verify candidate coupons on Amazon BR or Mercado Livre using a local saved session.

    - Strictly requires a pre-existing local persistent session (`login_session.py`).
    - Attaches mandatory dry-run network interceptor BEFORE any navigation.
    - All clicks go through `safe_click()`.
    - Automatically removes the item from cart inside `CartBoundaryGuard` `finally`.
    """
    result = CartVerificationResult()
    if not has_saved_session(store):
        result.warning = f"No local login session for {store.value}"
        return result


    codes_to_test = [c for c in candidates if c.code][:max_codes]
    if not codes_to_test:
        return result


    session_dir = get_session_dir(store)

    async with _CART_SEMAPHORE:
        pw = None
        context = None
        page = None
        try:
            from playwright.async_api import async_playwright

            pw = await async_playwright().start()
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(session_dir),
                headless=True,
                user_agent=_CART_USER_AGENT,
                locale="pt-BR",
                timezone_id="America/Sao_Paulo",
                viewport={"width": 1366, "height": 900},
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            await attach_dry_run_network_interceptor(
                context,
                block_media=True,
                blocked_log=result.blocked_requests,
            )
            page = context.pages[0] if context.pages else await context.new_page()

            async with CartBoundaryGuard(store.value, lambda: _clear_amazon_or_ml_cart(page, store)) as guard:
                await page.goto(offer.url, wait_until="domcontentloaded", timeout=timeout_ms)
                await page.wait_for_timeout(1200)

                if store == StoreName.AMAZON:
                    added = await _try_click_first(
                        page,
                        ("#add-to-cart-button", "input[name='submit.add-to-cart']"),
                        timeout=5000,
                    )
                    if not added:
                        result.warning = "Amazon add-to-cart button not found"
                        return result

                    await page.wait_for_timeout(1200)
                    await page.goto("https://www.amazon.com.br/gp/cart/view.html", wait_until="domcontentloaded", timeout=timeout_ms)
                    await page.wait_for_timeout(1000)

                    for cand in codes_to_test:
                        code = (cand.code or "").strip().upper()
                        result.tested_codes.append(code)
                        # Test strictly in promo code input if visible in cart (never click Place Order)
                        filled = False
                        for sel in ("input[name*='claimCode' i]", "input[placeholder*='código' i]", "input[id*='promo' i]"):
                            try:
                                loc = page.locator(sel).first
                                if await loc.is_visible(timeout=1200):
                                    await loc.fill(code)
                                    filled = True
                                    break
                            except Exception:
                                continue
                        if not filled:
                            result.failed_codes.append(code)
                            continue
                        await _try_click_first(page, ("input[value='Aplicar']", "button:has-text('Aplicar')"), timeout=3000)
                        await page.wait_for_timeout(1800)
                        fb = await _read_targeted_cart_feedback(page)
                        if _is_invalid_coupon_response(fb):
                            result.failed_codes.append(code)
                            continue
                        disc = _extract_discount_from_cart_text(fb)
                        if disc and disc > 0:
                            result.verified_coupons.append(
                                CouponInfo(
                                    code=code,
                                    label=f"Cupom {code} (-{format_brl(disc)})",
                                    discount_type=CouponDiscountType.FLAT,
                                    discount_value=disc,
                                    stacks_with_pix=True,
                                    conditions=cand.conditions,
                                    verification_tier=CouponVerificationTier.VERIFIED_IN_CART,
                                    verified=True,
                                    computed_discount=disc,
                                    source="amazon_cart",
                                )
                            )
                        else:
                            result.failed_codes.append(code)

                elif store == StoreName.MERCADO_LIVRE:
                    added = await _try_click_first(
                        page,
                        (
                            "button:has-text('Adicionar ao carrinho')",
                            "button[data-testid*='add-to-cart' i]",
                        ),
                        timeout=5000,
                    )
                    if not added:
                        result.warning = "Mercado Livre add-to-cart button not found"
                        return result

                    await page.wait_for_timeout(1200)
                    await page.goto("https://www.mercadolivre.com.br/gz/cart", wait_until="domcontentloaded", timeout=timeout_ms)
                    await page.wait_for_timeout(1000)

                    # Click "Inserir código do cupom" if present
                    await _try_click_first(
                        page,
                        (
                            "button:has-text('Inserir código do cupom')",
                            "button:has-text('Usar cupom')",
                            "a:has-text('Inserir código do cupom')",
                        ),
                        timeout=2500,
                    )
                    await page.wait_for_timeout(800)

                    for cand in codes_to_test:
                        code = (cand.code or "").strip().upper()
                        result.tested_codes.append(code)
                        filled = False
                        for sel in ("input[name*='coupon' i]", "input[placeholder*='cupom' i]", "input[id*='coupon' i]"):
                            try:
                                loc = page.locator(sel).first
                                if await loc.is_visible(timeout=1200):
                                    await loc.fill(code)
                                    filled = True
                                    break
                            except Exception:
                                continue
                        if not filled:
                            result.failed_codes.append(code)
                            continue
                        await _try_click_first(page, ("button:has-text('Aplicar')",), timeout=3000)
                        await page.wait_for_timeout(1800)
                        fb = await _read_targeted_cart_feedback(page)
                        if _is_invalid_coupon_response(fb):
                            result.failed_codes.append(code)
                            continue
                        disc = _extract_discount_from_cart_text(fb)
                        if disc and disc > 0:
                            result.verified_coupons.append(
                                CouponInfo(
                                    code=code,
                                    label=f"Cupom {code} (-{format_brl(disc)})",
                                    discount_type=CouponDiscountType.FLAT,
                                    discount_value=disc,
                                    stacks_with_pix=True,
                                    conditions=cand.conditions,
                                    verification_tier=CouponVerificationTier.VERIFIED_IN_CART,
                                    verified=True,
                                    computed_discount=disc,
                                    source="mercadolivre_cart",
                                )
                            )
                        else:
                            result.failed_codes.append(code)

                elif store == StoreName.SHOPEE:
                    added = await _try_click_first(
                        page,
                        (
                            "button:has-text('Adicionar ao carrinho')",
                            "button:has-text('Adicionar ao Carrinho')",
                            "button[class*='add-to-cart' i]",
                        ),
                        timeout=5000,
                    )
                    if not added:
                        result.warning = "Shopee add-to-cart button not found"
                        return result
                    await page.wait_for_timeout(1500)
                    await page.goto("https://shopee.com.br/cart", wait_until="domcontentloaded", timeout=timeout_ms)
                    await page.wait_for_timeout(1500)

                    # Open Shopee voucher modal if present
                    await _try_click_first(
                        page,
                        (
                            "button:has-text('Selecione ou insira o código')",
                            "button:has-text('Inserir código')",
                            "span:has-text('Selecione ou insira o código')",
                        ),
                        timeout=3000,
                    )
                    await page.wait_for_timeout(800)

                    for cand in codes_to_test:
                        code = (cand.code or "").strip().upper()
                        result.tested_codes.append(code)
                        filled = False
                        for sel in (
                            "input[placeholder*='cupom' i]",
                            "input[placeholder*='código' i]",
                            "input[placeholder*='voucher' i]",
                        ):
                            try:
                                loc = page.locator(sel).first
                                if await loc.is_visible(timeout=1200):
                                    await loc.fill("")
                                    await loc.fill(code)
                                    filled = True
                                    break
                            except Exception:
                                continue
                        if not filled:
                            result.failed_codes.append(code)
                            continue
                        await _try_click_first(page, ("button:has-text('Aplicar')", "button:has-text('APLICAR')"), timeout=3000)
                        await page.wait_for_timeout(1800)
                        fb = await _read_targeted_cart_feedback(page)
                        if _is_invalid_coupon_response(fb):
                            result.failed_codes.append(code)
                            continue
                        disc = _extract_discount_from_cart_text(fb)
                        if disc and disc > 0:
                            result.verified_coupons.append(
                                CouponInfo(
                                    code=code,
                                    label=f"Cupom {code} (-{format_brl(disc)})",
                                    discount_type=CouponDiscountType.FLAT,
                                    discount_value=disc,
                                    stacks_with_pix=True,
                                    conditions=cand.conditions,
                                    verification_tier=CouponVerificationTier.VERIFIED_IN_CART,
                                    verified=True,
                                    computed_discount=disc,
                                    source="shopee_cart",
                                )
                            )
                        else:
                            result.failed_codes.append(code)

            result.cleanup_executed = guard.cleanup_executed
        except SafetyViolationError as exc:
            result.warning = f"Safety guard triggered: {exc}"
        except Exception as exc:
            result.warning = f"{store.value} auth cart error: {type(exc).__name__}"
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if pw is not None:
                try:
                    await pw.stop()
                except Exception:
                    pass

    return result


@dataclass(frozen=True)
class GuestCartConfig:
    store_label: str
    cart_url: str
    cart_url_marker: str
    source_tag: str
    add_to_cart_selectors: tuple[str, ...]
    coupon_input_selectors: tuple[str, ...]
    apply_button_selectors: tuple[str, ...]
    remove_item_selectors: tuple[str, ...]
    total_selectors: tuple[str, ...]
    cookie_dismiss_selectors: tuple[str, ...] = (
        "#onetrust-accept-btn-handler",
        "button:has-text('Entendi')",
        "button:has-text('Aceitar')",
    )


_GUEST_CART_CONFIGS: dict[StoreName, GuestCartConfig] = {
    StoreName.PICHAU: GuestCartConfig(
        store_label="Pichau",
        cart_url="https://www.pichau.com.br/checkout/cart",
        cart_url_marker="pichau.com.br/checkout/cart",
        source_tag="pichau_guest_cart",
        add_to_cart_selectors=(
            "button[data-cy='add-to-cart']",
            "button:has-text('ADICIONAR AO CARRINHO')",
            "button:has-text('Adicionar ao carrinho')",
            "button:has-text('COMPRAR')",
        ),
        coupon_input_selectors=(
            "input[name*='coupon' i]",
            "input[name*='cupom' i]",
            "input[placeholder*='cupom' i]",
            "input[id*='cupom' i]",
            "input[data-cy*='coupon' i]",
        ),
        apply_button_selectors=(
            "button:has-text('APLICAR CUPOM')",
            "button:has-text('APLICAR')",
            "button:has-text('Aplicar')",
            "button[data-cy*='coupon' i]",
        ),
        remove_item_selectors=(
            "button:has-text('Limpar carrinho')",
            "button:has-text('Remover')",
            "button[aria-label*='Remover' i]",
            "button[aria-label*='Excluir' i]",
            "[data-cy*='remove' i]",
        ),
        total_selectors=(
            "[data-cy*='total' i]",
            "[class*='total' i]",
            "aside b, aside strong",
        ),
    ),
    StoreName.TERABYTESHOP: GuestCartConfig(
        store_label="TerabyteShop",
        cart_url="https://www.terabyteshop.com.br/checkout/cart",
        cart_url_marker="terabyteshop.com.br/checkout/cart",
        source_tag="terabyteshop_guest_cart",
        add_to_cart_selectors=(
            "#btn-comprar",
            "button:has-text('ADICIONAR AO CARRINHO')",
            "button:has-text('Adicionar ao carrinho')",
            "a.bt-comprar",
            "button:has-text('COMPRAR')",
        ),
        coupon_input_selectors=(
            "input#cupom",
            "input[name*='cupom' i]",
            "input[placeholder*='cupom' i]",
            "input[id*='cupom' i]",
            "input[name*='coupon' i]",
        ),
        apply_button_selectors=(
            "button#btn-cupom",
            "button:has-text('APLICAR CUPOM')",
            "button:has-text('Aplicar')",
            "button:has-text('VALIDAR')",
        ),
        remove_item_selectors=(
            "button:has-text('Limpar carrinho')",
            "a:has-text('Limpar carrinho')",
            "button:has-text('Remover')",
            "a:has-text('Remover')",
            "button[aria-label*='Remover' i]",
            ".remove-item",
        ),
        total_selectors=(
            "#total-pix",
            "[class*='total-pix' i]",
            "[class*='total' i]",
        ),
    ),
    StoreName.MAGALU: GuestCartConfig(
        store_label="Magazine Luiza",
        cart_url="https://sacola.magazineluiza.com.br/",
        cart_url_marker="sacola.magazineluiza.com.br",
        source_tag="magalu_guest_cart",
        add_to_cart_selectors=(
            "button[data-testid='bagButton']",
            "button:has-text('Adicionar à sacola')",
            "button:has-text('ADICIONAR À SACOLA')",
            "button:has-text('Adicionar ao carrinho')",
        ),
        coupon_input_selectors=(
            "input[data-testid*='coupon' i]",
            "input[name*='cupom' i]",
            "input[placeholder*='cupom' i]",
            "input[id*='cupom' i]",
        ),
        apply_button_selectors=(
            "button[data-testid*='coupon' i]",
            "button:has-text('Aplicar cupom')",
            "button:has-text('Aplicar')",
        ),
        remove_item_selectors=(
            "button[data-testid*='remove' i]",
            "button:has-text('Excluir')",
            "button:has-text('Remover')",
            "button[aria-label*='Excluir' i]",
        ),
        total_selectors=(
            "[data-testid*='total' i]",
            "[class*='BasketPriceBox' i]",
            "[class*='total' i]",
        ),
    ),
}


async def _clear_generic_guest_cart(page, cfg: GuestCartConfig) -> None:
    """Remove all items from a guest cart (runs unconditionally inside `finally`)."""
    try:
        if cfg.cart_url_marker not in (page.url or ""):
            await page.goto(cfg.cart_url, wait_until="domcontentloaded", timeout=12000)
            await page.wait_for_timeout(800)

        removed = await _try_click_first(page, cfg.remove_item_selectors, timeout=3500)
        if removed:
            await page.wait_for_timeout(500)
            await _try_click_first(
                page,
                (
                    "button:has-text('Sim')",
                    "button:has-text('Confirmar')",
                    "button:has-text('Remover')",
                    "button:has-text('Excluir')",
                ),
                timeout=2500,
            )
            await page.wait_for_timeout(500)
    except SafetyViolationError:
        raise
    except Exception as exc:
        logger.debug("[%s] Guest cart cleanup note: %s", cfg.store_label, type(exc).__name__)


async def _read_generic_cart_total(page, selectors: tuple[str, ...]) -> Optional[float]:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=1000):
                txt = await loc.inner_text(timeout=1000)
                val = parse_brl_amount(txt)
                if val and val > 0:
                    return val
        except Exception:
            continue
    return None


async def _verify_guest_cart_with_config(
    cfg: GuestCartConfig,
    offer: ProductOffer,
    candidates: list[CouponInfo],
    *,
    max_codes: int = 3,
    timeout_ms: int = 18000,
) -> CartVerificationResult:
    """Verify candidate coupons in an anonymous headless guest cart with mandatory safety guardrails.

    Enforces:
    1. `attach_dry_run_network_interceptor` (strict allowlist + DOM purchase blocker) BEFORE navigation.
    2. `safe_click()` for every click interaction.
    3. `CartBoundaryGuard` unconditional cart cleanup inside `finally`.
    """
    result = CartVerificationResult()
    codes_to_test = [c for c in candidates if c.code][:max_codes]
    if not codes_to_test:
        return result

    async with _CART_SEMAPHORE:
        context = None
        page = None
        try:
            from scrapers.base import BaseScraper, BrowserManager

            browser = await BrowserManager.get_browser()
            context = await browser.new_context(
                user_agent=_CART_USER_AGENT,
                locale="pt-BR",
                timezone_id="America/Sao_Paulo",
                viewport={"width": 1366, "height": 900},
            )
            await attach_dry_run_network_interceptor(
                context,
                block_media=True,
                blocked_log=result.blocked_requests,
            )
            page = await context.new_page()

            async with CartBoundaryGuard(
                cfg.store_label, lambda: _clear_generic_guest_cart(page, cfg)
            ) as guard:
                resp = await page.goto(offer.url, wait_until="domcontentloaded", timeout=timeout_ms)
                await page.wait_for_timeout(1200)

                html_sample = await page.content()
                status = resp.status if resp else 200
                if BaseScraper.is_blocked_or_captcha(html_sample, status):
                    result.warning = f"{cfg.store_label} guest cart blocked by CAPTCHA/WAF (HTTP {status})"
                    return result

                await _try_click_first(page, cfg.cookie_dismiss_selectors, timeout=2000)

                added = await _try_click_first(page, cfg.add_to_cart_selectors, timeout=5000)
                if not added:
                    result.warning = f"{cfg.store_label} add-to-cart button not found"
                    return result

                await page.wait_for_timeout(1500)

                if cfg.cart_url_marker not in (page.url or ""):
                    await page.goto(cfg.cart_url, wait_until="domcontentloaded", timeout=timeout_ms)
                    await page.wait_for_timeout(1500)

                baseline_total = await _read_generic_cart_total(page, cfg.total_selectors)

                for cand in codes_to_test:
                    code = (cand.code or "").strip().upper()
                    if not code:
                        continue
                    result.tested_codes.append(code)

                    filled = False
                    for sel in cfg.coupon_input_selectors:
                        try:
                            loc = page.locator(sel).first
                            if await loc.is_visible(timeout=1500):
                                await loc.fill("")
                                await loc.fill(code)
                                filled = True
                                break
                        except Exception:
                            continue

                    if not filled:
                        result.failed_codes.append(code)
                        continue

                    applied_ok = await _try_click_first(page, cfg.apply_button_selectors, timeout=3500)
                    if not applied_ok:
                        result.failed_codes.append(code)
                        continue

                    await page.wait_for_timeout(2000)

                    feedback_text = await _read_targeted_cart_feedback(page)
                    if _is_invalid_coupon_response(feedback_text):
                        result.failed_codes.append(code)
                        continue

                    discount = _extract_discount_from_cart_text(feedback_text)
                    new_total = await _read_generic_cart_total(page, cfg.total_selectors)
                    if (
                        (discount is None or discount <= 0)
                        and baseline_total
                        and new_total
                        and new_total < baseline_total
                    ):
                        discount = round(baseline_total - new_total, 2)

                    if discount and discount > 0:
                        result.verified_coupons.append(
                            CouponInfo(
                                code=code,
                                label=f"Cupom {code} (-{format_brl(discount)})",
                                discount_type=CouponDiscountType.FLAT,
                                discount_value=discount,
                                stacks_with_pix=True,
                                conditions=cand.conditions,
                                verification_tier=CouponVerificationTier.VERIFIED_IN_CART,
                                verified=True,
                                computed_discount=discount,
                                source=cfg.source_tag,
                                is_checkbox=False,
                            )
                        )
                    else:
                        result.failed_codes.append(code)

            result.cleanup_executed = guard.cleanup_executed
        except SafetyViolationError as exc:
            result.warning = f"Safety guard triggered: {exc}"
        except asyncio.TimeoutError:
            result.warning = f"{cfg.store_label} guest cart verification timed out"
        except Exception as exc:
            result.warning = f"{cfg.store_label} guest cart error: {type(exc).__name__}"
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass

    return result


async def verify_pichau_guest_cart(
    offer: ProductOffer,
    candidates: list[CouponInfo],
    *,
    max_codes: int = 3,
    timeout_ms: int = 18000,
) -> CartVerificationResult:
    """Verify candidate coupons on Pichau using an anonymous headless guest cart."""
    return await _verify_guest_cart_with_config(
        _GUEST_CART_CONFIGS[StoreName.PICHAU],
        offer,
        candidates,
        max_codes=max_codes,
        timeout_ms=timeout_ms,
    )


async def verify_terabyteshop_guest_cart(
    offer: ProductOffer,
    candidates: list[CouponInfo],
    *,
    max_codes: int = 3,
    timeout_ms: int = 18000,
) -> CartVerificationResult:
    """Verify candidate coupons on TerabyteShop using an anonymous headless guest cart."""
    return await _verify_guest_cart_with_config(
        _GUEST_CART_CONFIGS[StoreName.TERABYTESHOP],
        offer,
        candidates,
        max_codes=max_codes,
        timeout_ms=timeout_ms,
    )


async def verify_magalu_guest_cart(
    offer: ProductOffer,
    candidates: list[CouponInfo],
    *,
    max_codes: int = 3,
    timeout_ms: int = 18000,
) -> CartVerificationResult:
    """Verify candidate coupons on Magazine Luiza using an anonymous headless guest cart."""
    return await _verify_guest_cart_with_config(
        _GUEST_CART_CONFIGS[StoreName.MAGALU],
        offer,
        candidates,
        max_codes=max_codes,
        timeout_ms=timeout_ms,
    )


async def verify_guest_cart_for_store(
    store: StoreName,
    offer: ProductOffer,
    candidates: list[CouponInfo],
    *,
    max_codes: int = 3,
    timeout_ms: int = 18000,
) -> CartVerificationResult:
    """Dispatch guest cart coupon verification for any supported Brazilian store."""
    if store == StoreName.KABUM:
        return await verify_kabum_guest_cart(offer, candidates, max_codes=max_codes, timeout_ms=timeout_ms)
    if store == StoreName.PICHAU:
        return await verify_pichau_guest_cart(offer, candidates, max_codes=max_codes, timeout_ms=timeout_ms)
    if store == StoreName.TERABYTESHOP:
        return await verify_terabyteshop_guest_cart(offer, candidates, max_codes=max_codes, timeout_ms=timeout_ms)
    if store == StoreName.MAGALU:
        return await verify_magalu_guest_cart(offer, candidates, max_codes=max_codes, timeout_ms=timeout_ms)
    return CartVerificationResult(warning=f"Guest cart verification not supported for {store.value}")
