from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from typing import Optional

import httpx

from models import ProductOffer, StoreName

logger = logging.getLogger("bot_promocoes.scrapers")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br",
    "Cache-Control": "no-cache",
    "Upgrade-Insecure-Requests": "1",
}

_CAPTCHA_MARKERS = (
    "validatecaptcha",
    "opfcaptcha",
    "robot check",
    "digite os caracteres",
    "enter the characters you see below",
    "verify you are human",
    "cf-challenge",
    "just a moment...",
    "px-captcha",
    "hcaptcha",
    "g-recaptcha",
    "access denied",
)


class BrowserManager:
    """Shared Playwright Chromium lifecycle manager with concurrency semaphore."""

    _lock = asyncio.Lock()
    _semaphore = asyncio.Semaphore(2)
    _playwright = None
    _browser = None

    @classmethod
    async def get_browser(cls):
        async with cls._lock:
            if cls._browser is not None and cls._browser.is_connected():
                return cls._browser
            from playwright.async_api import async_playwright

            cls._playwright = await async_playwright().start()
            launch_args = [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ]
            last_exc = None
            for channel in (None, "msedge", "chrome"):
                try:
                    kwargs = {"headless": True, "args": launch_args}
                    if channel:
                        kwargs["channel"] = channel
                    cls._browser = await cls._playwright.chromium.launch(**kwargs)
                    if channel:
                        logger.info("Using system browser channel '%s' for Playwright.", channel)
                    return cls._browser
                except Exception as exc:
                    last_exc = exc
            raise last_exc  # type: ignore[misc]

    @classmethod
    async def fetch_html(
        cls,
        url: str,
        *,
        wait_selector: Optional[str] = None,
        timeout_ms: int = 18000,
    ) -> tuple[Optional[str], Optional[str]]:
        """Render a page with Playwright under semaphore concurrency control."""
        async with cls._semaphore:
            context = None
            page = None
            try:
                browser = await cls.get_browser()
                context = await browser.new_context(
                    user_agent=DEFAULT_USER_AGENT,
                    locale="pt-BR",
                    timezone_id="America/Sao_Paulo",
                    viewport={"width": 1366, "height": 900},
                )
                page = await context.new_page()

                # Block heavy media/fonts to keep Playwright lean and fast
                async def _route_filter(route):
                    if route.request.resource_type in ("font", "media"):
                        await route.abort()
                    else:
                        await route.continue_()

                await page.route("**/*", _route_filter)
                response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                if wait_selector:
                    try:
                        await page.wait_for_selector(wait_selector, timeout=6000)
                    except Exception:
                        pass
                else:
                    await page.wait_for_timeout(1200)

                html = await page.content()
                status = response.status if response else 200
                if BaseScraper.is_blocked_or_captcha(html, status):
                    return None, f"Blocked or CAPTCHA challenge detected (HTTP {status})"
                return html, None
            except asyncio.TimeoutError:
                return None, "Playwright navigation timed out"
            except Exception as exc:
                return None, f"Playwright error: {type(exc).__name__}"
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

    @classmethod
    async def fetch_html_with_session(
        cls,
        session_dir,
        url: str,
        *,
        wait_selector: Optional[str] = None,
        timeout_ms: int = 18000,
    ) -> tuple[Optional[str], Optional[str]]:
        """Render a page using a saved local Playwright persistent profile (with Edge/Chrome fallback)."""
        from coupons.safety import attach_dry_run_network_interceptor

        async with cls._semaphore:
            pw = None
            context = None
            page = None
            try:
                from playwright.async_api import async_playwright

                pw = await async_playwright().start()
                launch_args = [
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ]
                last_exc = None
                for channel in (None, "msedge", "chrome"):
                    try:
                        kwargs = {
                            "user_data_dir": str(session_dir),
                            "headless": True,
                            "user_agent": DEFAULT_USER_AGENT,
                            "locale": "pt-BR",
                            "timezone_id": "America/Sao_Paulo",
                            "viewport": {"width": 1366, "height": 900},
                            "args": launch_args,
                        }
                        if channel:
                            kwargs["channel"] = channel
                        context = await pw.chromium.launch_persistent_context(**kwargs)
                        break
                    except Exception as exc:
                        last_exc = exc
                if context is None:
                    raise last_exc  # type: ignore[misc]

                await attach_dry_run_network_interceptor(context, block_media=True)
                page = context.pages[0] if context.pages else await context.new_page()
                response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                if wait_selector:
                    try:
                        await page.wait_for_selector(wait_selector, timeout=6000)
                    except Exception:
                        pass
                else:
                    await page.wait_for_timeout(1200)

                html = await page.content()
                status = response.status if response else 200
                if BaseScraper.is_blocked_or_captcha(html, status):
                    return None, f"Blocked or CAPTCHA challenge detected (HTTP {status})"
                return html, None
            except asyncio.TimeoutError:
                return None, "Playwright session navigation timed out"
            except Exception as exc:
                return None, f"Playwright session error: {type(exc).__name__}"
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

    @classmethod
    async def close(cls):
        async with cls._lock:
            if cls._browser is not None:
                try:
                    await cls._browser.close()
                except Exception:
                    pass
                cls._browser = None
            if cls._playwright is not None:
                try:
                    await cls._playwright.stop()
                except Exception:
                    pass
                cls._playwright = None


class BaseScraper(ABC):
    """Abstract base scraper for Brazilian e-commerce stores."""

    store: StoreName
    store_display_name: str
    default_timeout: float = 15.0

    @staticmethod
    def is_blocked_or_captcha(html: Optional[str], status_code: int = 200) -> bool:
        if status_code in (403, 429):
            return True
        if not html:
            return False
        sample = html[:25000].lower()
        return any(marker in sample for marker in _CAPTCHA_MARKERS)

    def create_http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            headers=DEFAULT_HEADERS,
            timeout=httpx.Timeout(self.default_timeout),
            follow_redirects=True,
            http2=False,
        )

    @abstractmethod
    async def search(self, query: str, limit: int = 15) -> tuple[list[ProductOffer], Optional[str]]:
        """Search the store for `query` and return (offers, optional_warning)."""
        raise NotImplementedError

    async def fetch_product_page(self, url: str) -> tuple[Optional[str], Optional[str]]:
        """Fetch raw HTML for a single product page (httpx first, Playwright fallback)."""
        try:
            async with self.create_http_client() as client:
                resp = await client.get(url)
                if resp.status_code == 200 and not self.is_blocked_or_captcha(resp.text, resp.status_code):
                    return resp.text, None
        except Exception as exc:
            logger.debug("[%s] httpx product fetch failed: %s", self.store.value, exc)

        return await BrowserManager.fetch_html(url)
