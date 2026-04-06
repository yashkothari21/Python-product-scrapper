import argparse
import asyncio
import json
from pathlib import Path
from urllib.parse import urlparse

from scraper import (
    ProductVariationScraper,
    AMAZON_CLOTHING_CONFIG,
    FLIPKART_PRODUCT_CONFIG,
    GENERIC_ECOM_CONFIG,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Product variation price scraper using Playwright."
    )
    parser.add_argument(
        "url",
        help="Product URL (e.g. Amazon product page).",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="Optional path to save JSON output.",
    )
    parser.add_argument(
        "--headful",
        action="store_true",
        help="Run browser in headed mode for debugging.",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=Path(".pw-profile"),
        help="Persistent browser profile directory (used in headed mode).",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=2,
        help="Retry scraping if variations are missing.",
    )
    return parser.parse_args()


async def run() -> None:
    args = parse_args()

    scraper = ProductVariationScraper(
        headless=not args.headful,
        user_data_dir=str(args.profile_dir) if args.headful else None,
    )
    data = None

    # Auto-detect site and pick config.
    host = urlparse(args.url).netloc.lower()
    if "flipkart.com" in host:
        config = FLIPKART_PRODUCT_CONFIG
    elif "amazon." in host:
        config = AMAZON_CLOTHING_CONFIG
    else:
        config = GENERIC_ECOM_CONFIG

    for attempt in range(args.max_retries + 1):
        data = await scraper.scrape(args.url, config)
        variations = data.get("variations", [])
        # If every returned entry has empty attributes, assume we didn't iterate.
        if variations and any(v.get("attributes") for v in variations):
            break
        # Brief pause before retrying (Amazon UI can re-render after popups).
        await asyncio.sleep(1.0)

    json_output = json.dumps(data, indent=2, ensure_ascii=False)

    if args.output:
        args.output.write_text(json_output, encoding="utf-8")
        print(f"Saved result to {args.output}")
    else:
        print(json_output)


if __name__ == "__main__":
    asyncio.run(run())
