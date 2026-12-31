"""Optional Persistent Login Session CLI Helper for Amazon BR & Mercado Livre.

Usage:
    python login_session.py --store amazon
    python login_session.py --store mercadolivre
    python login_session.py --store all
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from coupons.cart_verifier import SESSIONS_DIR, get_session_dir, get_session_status
from coupons.safety import attach_dry_run_network_interceptor
from models import StoreName
from scrapers.base import DEFAULT_USER_AGENT

STORE_LOGIN_URLS = {
    StoreName.AMAZON: "https://www.amazon.com.br/",
    StoreName.MERCADO_LIVRE: "https://www.mercadolivre.com.br/",
    StoreName.MAGALU: "https://www.magazineluiza.com.br/",
    StoreName.SHOPEE: "https://shopee.com.br/buyer/login",
    StoreName.ALIEXPRESS: "https://pt.aliexpress.com/",
}

SAFETY_WARNING_BANNER = """
================================================================================
  [!] SAFETY WARNING — READ BEFORE LOGGING IN
================================================================================
  This helper opens a local persistent Playwright browser profile so the coupon
  verifier can optionally test promo codes up to the cart/coupon input field.

  STRONGLY RECOMMENDED ACCOUNT PRECAUTIONS:
    1. Use a SECONDARY account dedicated to price/coupon checks, OR
    2. Use an account with NO saved credit/debit cards and 1-Click Buy DISABLED.

  MANDATORY GUARDRAILS ALWAYS ACTIVE DURING VERIFICATION:
    - Centralized safe_click() blocks any purchase / checkout / payment buttons.
    - Mandatory Dry-Run Network Interceptor aborts POST/PUT/PATCH order requests.
    - Cart Boundary Guard automatically clears the cart in a `finally` block.
================================================================================
"""


async def open_login_browser(store: StoreName, *, wait_for_close: bool = False) -> None:
    session_dir = get_session_dir(store)
    session_dir.mkdir(parents=True, exist_ok=True)
    url = STORE_LOGIN_URLS[store]

    print(f"\nOpening persistent Chromium window for {store.value.upper()}...")
    print(f"Profile directory: {session_dir}")
    print("1. Complete your login in the browser window.")
    if wait_for_close:
        print("2. Close the browser window when finished to save the session.\n")
    else:
        print("2. Close the browser window (or press Enter here) when finished.\n")

    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        context = None
        last_exc = None
        for channel in (None, "msedge", "chrome"):
            try:
                kwargs = {
                    "user_data_dir": str(session_dir),
                    "headless": False,
                    "user_agent": DEFAULT_USER_AGENT,
                    "locale": "pt-BR",
                    "timezone_id": "America/Sao_Paulo",
                    "viewport": {"width": 1280, "height": 860},
                    "args": ["--disable-blink-features=AutomationControlled"],
                }
                if channel:
                    kwargs["channel"] = channel
                context = await pw.chromium.launch_persistent_context(**kwargs)
                break
            except Exception as exc:
                last_exc = exc
        if context is None:
            raise last_exc  # type: ignore[misc]
        # Keep dry-run purchase network interceptor active even during login helper
        # (strict_allowlist=False here ONLY so login form POSTs can succeed, while all order/payment POSTs stay blocked)
        await attach_dry_run_network_interceptor(
            context,
            block_media=False,
            strict_allowlist=False,
            inject_dom_guard=True,
        )
        closed_event = asyncio.Event()
        context.on("close", lambda _ctx=None: closed_event.set())

        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)

        try:
            if wait_for_close:
                await closed_event.wait()
            else:
                input_task = asyncio.create_task(
                    asyncio.to_thread(
                        input,
                        f"Press [ENTER] after finishing login for {store.value} to save session and close browser... ",
                    )
                )
                close_task = asyncio.create_task(closed_event.wait())
                done, pending = await asyncio.wait(
                    {input_task, close_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
        except EOFError:
            await closed_event.wait()
        finally:
            try:
                await context.close()
            except Exception:
                pass

    print(f"Saved local session for {store.value} at: {session_dir}\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Save an optional local persistent Playwright login session for Amazon BR / Mercado Livre coupon testing."
    )
    parser.add_argument(
        "--store",
        choices=["amazon", "mercadolivre", "magalu", "shopee", "aliexpress", "blocked", "all"],
        default="all",
        help="Target store to log in to (default: all; 'blocked' opens Mercado Livre, Magalu & Shopee).",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show current local login session status and exit.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip interactive safety warning confirmation prompt.",
    )
    parser.add_argument(
        "--wait-for-close",
        action="store_true",
        help="Wait until the user closes the browser window instead of waiting for terminal Enter.",
    )
    args = parser.parse_args()

    if args.status:
        status = get_session_status()
        print(f"Sessions directory: {SESSIONS_DIR}")
        guest_stores = {"kabum", "pichau", "terabyteshop", "magalu"}
        for k, v in status.items():
            label = "READY (Guest / No login needed)" if k in guest_stores else ("SAVED" if v else "NOT LOGGED IN")
            print(f"  - {k}: {label}")
        return 0

    print(SAFETY_WARNING_BANNER)
    if not args.yes:
        try:
            confirm = input("Type 'YES' (or press Enter) to acknowledge and continue, or 'n' to abort: ").strip().lower()
        except EOFError:
            confirm = ""

        if confirm in ("n", "no", "nao", "não"):
            print("Aborted by user.")
            return 0

    if args.store == "all":
        targets = [StoreName.AMAZON, StoreName.MERCADO_LIVRE, StoreName.MAGALU, StoreName.SHOPEE, StoreName.ALIEXPRESS]
    elif args.store == "blocked":
        targets = [StoreName.MERCADO_LIVRE, StoreName.MAGALU, StoreName.SHOPEE, StoreName.ALIEXPRESS]
    else:
        targets = [StoreName(args.store)]

    for store in targets:
        asyncio.run(open_login_browser(store, wait_for_close=args.wait_for_close))

    return 0


if __name__ == "__main__":
    sys.exit(main())
