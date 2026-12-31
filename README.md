# Bot Promoções BR

A safe, local **Brazilian e-commerce deal finder, verified coupon engine, and equivalent alternative-brand product searcher** with a standalone Windows `.exe` launcher.

## Features

- **12 Whitelisted Stores:** Strict HTTPS domain whitelist with automatic affiliate & tracking parameter stripping (`tag`, `utm_*`, `matt_*`, `gclid`, `fbclid`, `ref`, etc.).
- **Brazilian Pricing & Seller Transparency:** Parses **PIX (`à vista no PIX`)** vs. **installment (`10x/12x sem juros`)** prices, classifies `1P Official` vs. `3P Verified Marketplace`, filters out-of-stock listings, and removes accessory noise / low-price outliers.
- **Two-Tier Verified Coupon Engine (Dry-Run Safe):**
  - **Tier 1 (Native On-Page):** Extracts checkbox coupons, promo badges, and store JSON metadata directly from product pages.
  - **Tier 2 (External Discovery + Live Cart Testing):** Discovers active codes from Pelando, Promobit, Cuponomia, and Méliuz and optionally validates them in Playwright carts under **mandatory anti-purchase guardrails** (`coupons/safety.py`: `safe_click()`, strict `POST/PUT/PATCH` order blocker, browser DOM submit blocker, and unconditional `finally` cart cleanup).
- **Similar Products (Other Brands):** Strips the original brand & model code to find functionally equivalent alternatives from other brands, ranked by spec similarity + Final Verified Price, with savings vs. the original item.
- **Optional Google Shopping BR Fallback:** Set `SERPAPI_KEY` in `.env` to automatically fall back to Google Shopping Brazil whenever a store hits a CAPTCHA/WAF wall or timeout (strictly filtered against the same official store whitelist).
- **Export to CSV & JSON:** One-click export for both **Exact Product** and **Similar Products** tabs, including original price, verified coupon code/discount, final verified price, seller type (1P/3P), and clean URL.

---

## Supported Stores

| Store | Domain | Mode | Cart Coupon Verification |
| :--- | :--- | :--- | :--- |
| **Mercado Livre** | `mercadolivre.com.br` | Native | Optional Auth Session |
| **Amazon BR** | `amazon.com.br` | Native | Optional Auth Session |
| **KaBuM!** | `kabum.com.br` | Native | **Guest Cart (No Login)** |
| **Pichau** | `pichau.com.br` | Native | **Guest Cart (No Login)** |
| **TerabyteShop** | `terabyteshop.com.br` | Native | **Guest Cart (No Login)** |
| **Magazine Luiza** | `magazineluiza.com.br` | Native + WAF Fallback | **Guest Cart (when accessible)** |
| **Carrefour** | `carrefour.com.br` | Native | Native Promos |
| **Fast Shop** | `fastshop.com.br` | Native (VTEX) | Native Promos |
| **Casas Bahia** | `casasbahia.com.br` | Fallback-Only (`SERPAPI_KEY`) | — |
| **Ponto Frio** | `pontofrio.com.br` | Fallback-Only (`SERPAPI_KEY`) | — |
| **Shopee BR** | `shopee.com.br` | Fallback-Only (`SERPAPI_KEY`) | Optional Auth Session |
| **AliExpress** | `pt.aliexpress.com` | Native | Native Promos |

---

## Quick Start

### Option 1: Standalone Windows `.exe` (Easiest for Friends)
1. Download `BotPromocoesBR.exe` from the repository's **Releases** page.
2. Double-click `BotPromocoesBR.exe` — no Python or browser download required (automatically uses pre-installed Microsoft Edge or Google Chrome).
3. Your browser will automatically open `http://127.0.0.1:8000`. Close the console window to stop the app.

### Option 2: Run from Source (Developers)
```powershell
# 1. Create and activate a virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install dependencies & Playwright Chromium
pip install -r requirements.txt
playwright install chromium

# 3. Start the web app
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```
Open `http://127.0.0.1:8000` in your browser.

---

## Optional Configuration

### Google Shopping BR Fallback (`.env`)
```powershell
Copy-Item .env.example .env
# Edit .env and set:
# SERPAPI_KEY=your_serpapi_key_here
```

### Authenticated Cart Coupon Testing (Amazon BR / Mercado Livre)
```powershell
python login_session.py --store amazon
python login_session.py --store mercadolivre
python login_session.py --status
```
> **Safety Note:** Always use a secondary account or an account with no saved payment cards. `sessions/` is gitignored and stored strictly locally on your machine.

---

## Build Standalone Windows `.exe`
```powershell
pip install pyinstaller
powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
```
Output: `dist\BotPromocoesBR.exe` (upload this file to **GitHub Releases** when sharing).

---

## Project Structure
```text
├── app/
│   ├── main.py                # FastAPI server, health/stores/search/export endpoints
│   └── static/index.html      # Tailwind web UI with dynamic store badges & CSV/JSON export
├── coupons/
│   ├── safety.py              # Mandatory 5-layer anti-purchase guardrails
│   ├── native_extractor.py    # Tier 1 on-page coupon extraction
│   ├── external_discovery.py  # Tier 2 Brazilian aggregator coupon discovery
│   ├── cart_verifier.py       # Playwright guest & authenticated cart verification
│   ├── calculator.py          # Coupon stacking & Final Verified Price math
│   └── engine.py              # Two-tier coupon orchestration
├── scrapers/
│   ├── base.py                # BaseScraper & Playwright BrowserManager (Edge/Chrome fallback)
│   ├── orchestrator.py        # Concurrent multi-store search & fallback coordinator
│   ├── fallback_search.py     # Optional SerpAPI Google Shopping BR fallback
│   ├── amazon.py              # Amazon BR scraper
│   ├── aliexpress.py          # AliExpress Brazil scraper
│   ├── mercadolivre.py        # Mercado Livre scraper
│   ├── kabum.py               # KaBuM! scraper
│   ├── pichau.py              # Pichau scraper
│   ├── terabyteshop.py        # TerabyteShop scraper
│   ├── magalu.py              # Magazine Luiza scraper
│   ├── carrefour.py           # Carrefour scraper
│   └── secondary_stores.py    # Fast Shop + fallback-only adapters (Casas Bahia, Ponto Frio, Shopee)
├── similarity/
│   ├── spec_extractor.py      # Brand/model/EAN/spec extraction
│   └── alternative_finder.py  # Brand-agnostic alternative ranking & savings
├── utils/
│   ├── brl_parser.py          # PIX & installment BRL currency parser
│   ├── url_sanitizer.py       # Strict HTTPS domain whitelist & parameter stripper
│   ├── anti_noise.py          # Out-of-stock, accessory noise & outlier filters
│   └── exporter.py            # CSV & JSON export utilities
├── tests/                     # Unit & E2E test suites
├── launcher.py                # Standalone .exe entrypoint
├── login_session.py           # Optional local login helper
├── build_exe.ps1              # PyInstaller one-file EXE build script
├── models.py                  # Pydantic schemas
├── requirements.txt           # Python dependencies
└── .env.example               # Optional SERPAPI_KEY template
```

## Run Tests
```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_utils.py tests/test_similarity.py tests/test_coupons.py tests/test_phase3.py -v
```
