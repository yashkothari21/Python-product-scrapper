# Product Variation Price Scraper

A Playwright-based scraper that extracts all product variations (size, color, etc.) along with their prices and availability from e-commerce product pages. It supports **Amazon**, **Flipkart**, and **generic e-commerce sites** — the site is auto-detected from the URL.

---

## Setup

### 1. Clone / open the project folder

```
python scraper product (Copy)/
├── scraper.py         # core scraping engine
├── main.py            # CLI entry point
├── requirements.txt   # dependencies
└── result.json        # sample output (auto-generated when -o is used)
```

### 2. Create and activate a virtual environment

```bash
python -m venv .venv
source .venv/bin/activate        # Linux / macOS
# .venv\Scripts\activate         # Windows
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 4. Install Playwright browsers (one-time only)

```bash
python -m playwright install
```

---

## Running the Scraper

Basic usage — just pass a product URL:

```bash
python main.py "https://www.amazon.in/dp/ASIN_HERE"
python main.py "https://www.flipkart.com/some-product/p/itm123"
python main.py "https://any-other-ecommerce-site.com/product-page"
```

The site is detected automatically from the URL — no extra configuration needed.

### Available flags

| Flag | Description |
|---|---|
| `-o output.json` | Save JSON output to a file instead of printing |
| `--headful` | Open a visible browser window (useful for debugging) |
| `--profile-dir PATH` | Custom browser profile directory (default: `.pw-profile`, only used with `--headful`) |
| `--max-retries N` | Retry if no variations are found (default: 2) |

### Examples

```bash
# Print to terminal
python main.py "https://www.amazon.in/dp/B0DP5H8Y82"

# Save to file
python main.py "https://www.amazon.in/dp/B0DP5H8Y82" -o result.json

# Debug with a visible browser
python main.py "https://www.amazon.in/dp/B0DP5H8Y82" --headful

# Flipkart product
python main.py "https://www.flipkart.com/nike-t-shirt/p/itm456abc" -o result.json
```

---

## Output Format

The output is JSON — either printed to the terminal or saved to a file.

```json
{
  "product_name": "Nike Dri-FIT T-Shirt",
  "variations": [
    {
      "attributes": { "color": "Black", "size": "M" },
      "price": "₹1,299",
      "availability": "In Stock"
    },
    {
      "attributes": { "color": "White", "size": "L" },
      "price": "₹1,399",
      "availability": "Out of Stock"
    }
  ],
  "final_url": "https://www.amazon.in/dp/B0DP5H8Y82",
  "page_title": "Nike Dri-FIT Men's T-Shirt"
}
```

- Each entry in `variations` is one specific combination (e.g. a particular color + size).
- `final_url` reflects the URL the browser actually landed on (useful when Amazon redirects).
- If no variation selectors are found on the page, you still get a single default record with the current price and availability.

---

## How It Works

1. **Auto-detects the site** from the URL and picks the right configuration (Amazon, Flipkart, or generic).
2. **Loads the product page once** using Playwright — no repeated requests.
3. **Dismisses popups** (location overlays, login modals, cookie banners) before reading anything.
4. **Scrolls the page** to trigger lazy-loaded content on JS-heavy sites like Flipkart.
5. **Explores all variation combinations** by simulating clicks on size/color swatches and dropdowns, just like a user would.
6. **Records price and availability** for each combination after the page updates.
7. **Retries automatically** (up to `--max-retries` times) if variations come back empty.

---

## Important Notes

> **Amazon popups/overlays**: Amazon often shows region or delivery popups immediately after the page loads. The scraper waits up to ~12 seconds dismissing these before reading any data. If you're getting empty results, try `--headful` to see what's happening in the browser.

> **Flipkart login modal**: Flipkart sometimes shows a login prompt. The scraper automatically closes it using its known CSS selector. If Flipkart changes this in future, the selector in `scraper.py` may need updating.

> **Headless vs. headful**: Headless mode (default) is faster but more likely to trigger bot detection. If a site is blocking you, run with `--headful` — the scraper will use the persistent `.pw-profile` directory to keep browser session/cookies across runs.

> **`.pw-profile` directory**: This is the persistent browser profile used in headful mode. It stores cookies, session data, and cache. Don't delete it if your scraper depends on a saved login session. It's safe to delete if you want a fresh browser state.

> **Generic sites**: For URLs that aren't Amazon or Flipkart, the scraper uses a best-effort approach — it reads structured data (tables, JSON-LD), scans page text for prices, and infers availability from button text. Results may vary depending on how the site is built.

> **Disabled options are skipped**: If a variation option is greyed out or disabled (e.g. a size that's out of stock for a selected color), it's automatically skipped to avoid wasting time on unavailable combinations.

> **Price formatting**: Prices from Amazon India are normalized to INR format (e.g. `₹1,299`). Generic sites return prices as-is from the page.

---

## Files

| File | Purpose |
|---|---|
| `scraper.py` | Core engine — `ProductVariationScraper`, `ScrapeConfig`, all site configs |
| `main.py` | CLI wrapper — parses arguments, picks config, runs the scraper |
| `requirements.txt` | Python dependencies (only `playwright`) |
| `result.json` | Sample output from a previous run |
| `.pw-profile/` | Playwright persistent browser profile (headful mode only) |
| `.specstory/` | VS Code AI conversation history (can be deleted safely) |
