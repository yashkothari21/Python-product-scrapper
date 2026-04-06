import asyncio
import json
import re
import time
from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional

from playwright.async_api import async_playwright, Page, Locator


@dataclass
class VariationDimension:
    name: str
    selector: str  # selector for all options in this dimension
    option_attribute: Optional[str] = None  # e.g. "aria-label" or "title"
    # If set, we will use page.select_option(...) for this dimension instead of clicking options.
    # This is useful for Amazon variant dropdowns.
    select_parent_selector: Optional[str] = None


@dataclass
class VariationResult:
    attributes: Dict[str, str]
    price: Optional[str]
    availability: Optional[str]


@dataclass
class ScrapeConfig:
    site: str  # e.g. "amazon", "flipkart", "generic"
    product_name_selector: str
    price_selector: str
    availability_selector: str
    variation_dimensions: List[VariationDimension]
    wait_for_network_idle: bool = True
    screenshot_each: bool = False
    scroll_before_extract: bool = True


class ProductVariationScraper:
    """
    Generic product variation scraper using Playwright.

    The scraper is intentionally configuration-driven so it can
    support multiple e‑commerce sites (including Amazon) by
    changing only selectors in ScrapeConfig.
    """

    def __init__(
        self,
        headless: bool = True,
        timeout_ms: int = 30000,
        user_data_dir: Optional[str] = None,
    ) -> None:
        self._headless = headless
        self._timeout_ms = timeout_ms
        self._user_data_dir = user_data_dir

    async def scrape(self, url: str, config: ScrapeConfig) -> Dict[str, Any]:
        async with async_playwright() as p:
            browser = None
            # Amazon content (currency, region) is locale/timezone dependent.
            # Using India defaults improves chances of INR pricing for Amazon India flows.
            if self._user_data_dir:
                context = await p.chromium.launch_persistent_context(
                    user_data_dir=self._user_data_dir,
                    headless=self._headless,
                    locale="en-IN",
                    timezone_id="Asia/Kolkata",
                )
            else:
                browser = await p.chromium.launch(headless=self._headless)
                context = await browser.new_context(locale="en-IN", timezone_id="Asia/Kolkata")

            page = await context.new_page()

            # Reduce bot-check triggers by navigating to a canonical product URL when possible.
            target_url = self._canonicalize_url(url, config)
            await page.goto(target_url, wait_until="domcontentloaded", timeout=self._timeout_ms)
            await self._wait_for_stable_state(page, config)

            # Amazon (and other sites) sometimes show a modal overlay that blocks
            # selectors/clicks (e.g. "We're showing you items that ship to India").
            await self._handle_optional_popups(page)
            if config.scroll_before_extract:
                await self._scroll_page(page)
            await self._wait_for_stable_state(page, config)

            if config.site == "generic":
                await self._expand_generic_sections(page)

            blocked_reason = await self._detect_blocked(page)
            if blocked_reason:
                final_url = page.url
                try:
                    page_title = await page.title()
                except Exception:
                    page_title = None
                try:
                    await context.close()
                finally:
                    if browser:
                        await browser.close()
                return {
                    "product_name": None,
                    "variations": [],
                    "final_url": final_url,
                    "page_title": page_title,
                    "error": "blocked_by_site",
                    "error_detail": blocked_reason,
                }

            # For non-Amazon sites, wait a bit longer for key selectors to appear.
            # Many pages are JS-rendered and may not be ready at domcontentloaded.
            if config.site != "amazon":
                await self._wait_for_any_selector(
                    page,
                    [config.product_name_selector, config.price_selector],
                    timeout_ms=min(15000, self._timeout_ms),
                )

            if config.site == "generic":
                product_name = await self._get_generic_product_name(page)
            else:
                product_name = await self._get_text_safe(page, config.product_name_selector)

            results: List[VariationResult] = []
            seen_keys: set[str] = set()

            # Dynamically drop dimensions that don't exist on the page.
            active_dimensions: List[VariationDimension] = []
            active_locators: List[Locator] = []
            for dim in config.variation_dimensions:
                loc = page.locator(dim.selector)
                try:
                    count = await loc.count()
                except Exception:
                    count = 0
                if count > 0:
                    active_dimensions.append(dim)
                    active_locators.append(loc)

            async def explore_dimension(
                depth: int, current_attrs: Dict[str, str]
            ) -> None:
                if depth == len(active_dimensions):
                    # Leaf: capture price & availability for this combination.
                    key = "|".join(f"{k}={v}" for k, v in sorted(current_attrs.items()))
                    if key in seen_keys:
                        return
                    seen_keys.add(key)

                    price = await self._get_text_safe(page, config.price_selector)
                    if config.site == "amazon":
                        # Leaf values are often updated asynchronously after selection.
                        # 1) sync using the hidden twister price (ensures the UI selection applied)
                        # 2) read the final price from the main visible Amazon price element
                        #    so currency formatting (₹/INR vs $) matches the user-visible UI.
                        await self._get_amazon_twister_price_stable(page)
                        if not price:
                            price = await self._get_amazon_price_fallback(page)
                        price = self._format_inr(price)
                    else:
                        price = self._clean_price_text_general(price) or price

                    availability = await self._get_text_safe(
                        page, config.availability_selector
                    )
                    if config.site == "amazon" and not availability:
                        availability = await self._get_amazon_availability_fallback(page)

                    results.append(
                        VariationResult(
                            attributes=dict(current_attrs),
                            price=price,
                            availability=availability,
                        )
                    )
                    return

                dim = active_dimensions[depth]
                options = active_locators[depth]

                count = await options.count()
                for i in range(count):
                    option = options.nth(i)

                    # Some UIs disable unavailable options depending on previous selections.
                    # For robustness, skip disabled options when we can detect them.
                    try:
                        if not await option.is_enabled():
                            continue
                    except Exception:
                        # If is_enabled() isn't reliable for this element type, proceed.
                        pass

                    attr_value = await self._extract_option_value(option, dim)
                    if not attr_value:
                        # Fall back to visible text.
                        try:
                            attr_value = (await option.inner_text()).strip()
                        except Exception:
                            attr_value = None

                    # Avoid polluting results with non-option UI like "See available options".
                    if attr_value and "see available options" in attr_value.lower():
                        continue
                    if not attr_value:
                        continue

                    if dim.select_parent_selector:
                        # Dropdown-style dimension.
                        await self._select_option_value(
                            page, dim.select_parent_selector, option, dim
                        )
                    else:
                        # Swatch/button-style dimension.
                        try:
                            await option.scroll_into_view_if_needed(timeout=3000)
                        except Exception:
                            pass
                        # After scrolling, skip anything still not visible to avoid long click waits.
                        try:
                            if not await option.is_visible():
                                continue
                        except Exception:
                            pass
                        try:
                            await self._click_option_best_effort(
                                option, timeout_ms=min(1800, self._timeout_ms)
                            )
                        except Exception:
                            # If this swatch cannot be clicked (DOM re-render/race),
                            # skip and continue exploring other options.
                            continue

                    # Wait for dependent dimensions to update after selection.
                    # Amazon variant widgets are JS-driven and may update async.
                    await asyncio.sleep(0.2)

                    current_attrs[dim.name] = attr_value
                    await explore_dimension(depth + 1, current_attrs)

            await explore_dimension(0, {})

            # If the product has no variations matching our selectors/config, return
            # a single "default" record so the response is still useful/valid.
            if not results:
                await self._wait_for_stable_state(page, config)
                price = await self._get_text_safe(page, config.price_selector)
                if config.site == "amazon":
                    await self._get_amazon_twister_price_stable(page)
                    if not price:
                        price = await self._get_amazon_price_fallback(page)
                    price = self._format_inr(price)
                    if not price:
                        price = await self._get_amazon_price_fallback(page)
                else:
                    # Generic fallback: attempt to find a currency-like value in page text.
                    if not price:
                        price = await self._extract_price_from_page_text(page)
                    price = self._clean_price_text_general(price) or price
                    if not price:
                        # Sometimes selector matches non-price nodes; fallback to text scan.
                        price = await self._extract_price_from_page_text(page)
                        price = self._clean_price_text_general(price) or price

                availability = await self._get_text_safe(page, config.availability_selector)
                if config.site == "amazon" and not availability:
                    availability = await self._get_amazon_availability_fallback(page)
                if config.site == "generic" and not availability:
                    availability = await self._get_generic_availability(page)

                results.append(
                    VariationResult(
                        attributes=await self._get_generic_attributes(page) if config.site == "generic" else {},
                        price=price,
                        availability=availability,
                    )
                )

            # Generic fallback: derive a reasonable product name if we didn't find one.
            if not product_name and config.site != "amazon":
                try:
                    product_name = self._normalize_title_to_product_name(await page.title())
                except Exception:
                    product_name = None

            # Post-process generic pages: ensure we attempt to populate attributes/availability
            # even if we already produced a default record.
            if config.site == "generic":
                try:
                    generic_attrs = await self._get_generic_attributes(page)
                except Exception:
                    generic_attrs = {}
                try:
                    generic_avail = await self._get_generic_availability(page)
                except Exception:
                    generic_avail = None

                for r in results:
                    if not r.attributes and generic_attrs:
                        r.attributes = dict(generic_attrs)
                    if not r.availability and generic_avail:
                        r.availability = generic_avail

            final_url = page.url
            try:
                page_title = await page.title()
            except Exception:
                page_title = None

            await context.close()
            if browser:
                await browser.close()

            return {
                "product_name": product_name,
                "variations": [asdict(r) for r in results],
                "final_url": final_url,
                "page_title": page_title,
            }

    def _canonicalize_url(self, url: str, config: ScrapeConfig) -> str:
        """
        Keep CLI usage unchanged, but normalize known noisy ecommerce URLs.
        For Amazon, strip tracking/query params and normalize to /dp/<ASIN>.
        """
        if not url:
            return url
        if config.site != "amazon":
            return url

        try:
            # Example inputs:
            # - https://www.amazon.com/.../dp/B0DP5H8Y82/ref=...?...&th=1
            # - https://www.amazon.com/dp/B0DP5H8Y82?th=1
            m = re.search(r"/dp/([A-Z0-9]{10})", url)
            if not m:
                m = re.search(r"/gp/product/([A-Z0-9]{10})", url)
            if not m:
                return url
            asin = m.group(1)

            # Preserve the original hostname (amazon.com, amazon.in, etc.).
            host_m = re.match(r"^(https?://[^/]+)", url.strip())
            base = host_m.group(1) if host_m else "https://www.amazon.com"
            return f"{base}/dp/{asin}"
        except Exception:
            return url

    async def _click_option_best_effort(self, option: Locator, timeout_ms: int) -> None:
        """
        Amazon variation UI elements are sometimes wrapped inside non-interactive containers.
        This helper tries to click the most likely interactive child first.
        """
        child_selectors = [
            "a",
            "button",
            "[role='button']",
            "div[role='button']",
            "span[role='button']",
        ]
        for sel in child_selectors:
            try:
                child = option.locator(sel).first
                if await child.count() > 0:
                    await child.click(timeout=timeout_ms)
                    return
            except Exception:
                continue

        # Fallback: click the option itself.
        await option.click(timeout=timeout_ms)

    async def _wait_for_stable_state(self, page: Page, config: ScrapeConfig) -> None:
        if config.wait_for_network_idle:
            try:
                await page.wait_for_load_state("networkidle", timeout=self._timeout_ms)
            except Exception:
                # Not all sites reliably reach networkidle; ignore timeouts.
                pass
        # Small debounce to allow price DOM updates after clicking.
        await asyncio.sleep(0.15)

    async def _handle_optional_popups(self, page: Page) -> None:
        # Best-effort popup dismissal.
        # Amazon often injects overlays shortly after navigation, so we retry
        # for a short window instead of attempting once.
        candidate_button_texts = [
            "Dismiss",
            "No thanks",
            "No Thanks",
            "Got it",
            "Gotcha",
            "Continue",
            "Continue shopping",
            "Close",
            "Accept Cookies",
            "Accept",
            "✕",
        ]
        candidate_link_texts = ["Dismiss", "No thanks", "Change Address", "Close"]

        start = time.monotonic()
        while time.monotonic() - start < 12:
            clicked = False

            # Buttons first.
            for text in candidate_button_texts:
                try:
                    btn = page.get_by_role("button", name=text)
                    if await btn.count() > 0:
                        await btn.first.click()
                        clicked = True
                        await asyncio.sleep(0.5)
                        break
                except Exception:
                    continue

            if clicked:
                # Give any follow-up overlays a moment to appear/disappear.
                await asyncio.sleep(0.8)
                continue

            # Some modals use a plain link instead of a button.
            for text in candidate_link_texts:
                try:
                    link = page.get_by_role("link", name=text)
                    if await link.count() > 0:
                        await link.first.click()
                        clicked = True
                        await asyncio.sleep(0.5)
                        break
                except Exception:
                    continue

            if clicked:
                await asyncio.sleep(0.8)
                continue

            # Known CSS close buttons (Flipkart login modal etc).
            css_selectors = [
                "button._2KpZ6l._2doB4z",  # Flipkart login modal close
                "[aria-label='Close']",
                "button[aria-label='Close']",
            ]
            for sel in css_selectors:
                try:
                    btn = page.locator(sel)
                    if await btn.count() > 0 and await btn.first.is_visible():
                        await btn.first.click()
                        clicked = True
                        await asyncio.sleep(0.6)
                        break
                except Exception:
                    continue

            if clicked:
                await asyncio.sleep(0.8)
                continue

            await asyncio.sleep(0.4)

    async def _scroll_page(self, page: Page) -> None:
        """
        Scroll the page to trigger lazy-loading and JS-rendered sections.
        Many ecommerce sites (including Flipkart) only render key elements
        after some scroll/idle time.
        """
        try:
            await page.wait_for_timeout(600)
            # Incremental scrolls
            for y in (400, 900, 1400, 2000, 2800, 3600):
                await page.evaluate("(yy) => window.scrollTo(0, yy)", y)
                await page.wait_for_timeout(350)
            # Scroll back a bit
            await page.evaluate("() => window.scrollTo(0, 0)")
            await page.wait_for_timeout(350)
        except Exception:
            pass

    async def _extract_price_from_page_text(self, page: Page) -> Optional[str]:
        """
        Generic price extraction for sites where we don't have stable selectors.
        Uses visible text to find the first currency-like amount.
        """
        try:
            text = await page.evaluate("() => document.body ? document.body.innerText : ''")
        except Exception:
            return None
        if not text:
            return None
        # Prefer INR/₹, then generic currency patterns.
        patterns = [
            r"(₹\s*[0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]{1,2})?)",
            r"\b(INR)\s*([0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]{1,2})?)\b",
            r"(\$)\s*([0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]{1,2})?)",
            r"(€)\s*([0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]{1,2})?)",
        ]
        for pat in patterns:
            m = re.search(pat, text, flags=re.I)
            if not m:
                continue
            if len(m.groups()) == 1:
                return m.group(1).strip()
            cur = m.group(1).strip().upper()
            num = m.group(2).strip()
            return f"{cur} {num}" if cur == "INR" else f"{cur}{num}"
        return None

    async def _get_generic_product_name(self, page: Page) -> Optional[str]:
        """
        More robust product name extraction for generic ecommerce pages.
        Avoids picking promo banners / price widgets as the name.
        """
        # Prefer explicit product-name like elements.
        selectors = [
            "h1",
            "[itemprop='name']",
            "meta[property='og:title']",
            "meta[name='twitter:title']",
        ]
        for sel in selectors:
            try:
                if sel.startswith("meta["):
                    loc = page.locator(sel).first
                    if await loc.count() > 0:
                        content = await loc.get_attribute("content")
                        name = (content or "").strip()
                    else:
                        name = ""
                else:
                    name = (await self._get_text_safe(page, sel)) or ""
                name = " ".join(name.split()).strip()
                if not name:
                    continue
                # Normalize marketing-like strings (many sites put "Buy ..." in og:title).
                name = self._normalize_title_to_product_name(name) or name
                lowered = name.lower()
                # Filter out obvious non-names.
                if "₹" in name or "$" in name or "inr" in lowered:
                    continue
                if lowered.startswith("get it for"):
                    continue
                if lowered.startswith("buy "):
                    name = name[4:].strip()
                if len(name) < 6:
                    continue
                return name
            except Exception:
                continue

        # Fallback to title normalization.
        try:
            normalized = self._normalize_title_to_product_name(await page.title())
            # Avoid returning marketing "Buy ..." phrasing as product name.
            if normalized and normalized.lower().startswith("buy "):
                return normalized[4:].strip() or None
            return normalized
        except Exception:
            return None

    async def _get_generic_availability(self, page: Page) -> Optional[str]:
        """
        Generic stock detection based on common button text/state.
        """
        try:
            # 1) Semantic buttons.
            buttons = page.get_by_role("button")
            count = await buttons.count()
            for i in range(min(count, 80)):
                b = buttons.nth(i)
                try:
                    txt = (await b.inner_text()).strip()
                except Exception:
                    continue
                lowered = " ".join(txt.split()).lower()
                if not lowered:
                    continue
                if any(k in lowered for k in ["out of stock", "sold out", "currently unavailable", "unavailable"]):
                    return txt.strip()
                if any(k in lowered for k in ["add to bag", "add to cart", "add to basket", "buy now"]):
                    try:
                        if await b.is_enabled():
                            return "In Stock"
                    except Exception:
                        return "In Stock"

            # 2) Non-button clickable elements used by some sites (div/span/a).
            candidates = page.locator("a, button, [role='button'], div[role='button']")
            ccount = await candidates.count()
            for i in range(min(ccount, 120)):
                el = candidates.nth(i)
                try:
                    txt = (await el.inner_text()).strip()
                except Exception:
                    continue
                lowered = " ".join(txt.split()).lower()
                if not lowered:
                    continue
                if any(k in lowered for k in ["out of stock", "sold out"]):
                    return txt.strip()
                if any(k in lowered for k in ["add to bag", "add to cart", "add to basket", "buy now"]):
                    # If element is visible and not aria-disabled, assume in stock.
                    try:
                        if not await el.is_visible():
                            continue
                    except Exception:
                        pass
                    try:
                        aria_disabled = await el.get_attribute("aria-disabled")
                        if aria_disabled and aria_disabled.lower() == "true":
                            continue
                    except Exception:
                        pass
                    return "In Stock"
        except Exception:
            pass

        # 3) Last-resort: if the text exists anywhere, assume purchasable.
        try:
            add_any = page.locator("text=/add to bag|add to cart|buy now/i")
            if await add_any.count() > 0:
                return "In Stock"
        except Exception:
            pass
        return None

    async def _expand_generic_sections(self, page: Page) -> None:
        """
        Expand common accordions/collapsibles so attributes/specs become visible.
        Inspired by the approach in your universal scraper.
        """
        try:
            # Expand <details> blocks
            await page.evaluate(
                """() => {
                  document.querySelectorAll('details:not([open])').forEach(d => d.setAttribute('open',''));
                }"""
            )
        except Exception:
            pass
        # Click common accordion triggers by text
        for name in ["Product Attributes", "Product Details", "Details", "Specifications", "More Information"]:
            try:
                loc = page.get_by_text(name, exact=False)
                if await loc.count() > 0:
                    try:
                        await loc.first.scroll_into_view_if_needed(timeout=1500)
                    except Exception:
                        pass
                    try:
                        await loc.first.click(timeout=1500)
                        await page.wait_for_timeout(500)
                    except Exception:
                        pass
            except Exception:
                continue

    async def _get_generic_attributes(self, page: Page) -> Dict[str, str]:
        """
        Extract key/value attributes from common structures:
        - tables
        - definition lists
        - labeled rows under a "Product Attributes" section
        """
        attrs: Dict[str, str] = {}
        # 1) Tables and definition lists via DOM evaluation.
        try:
            extracted = await page.evaluate(
                """() => {
                  const out = [];
                  // Tables
                  document.querySelectorAll('table').forEach(t => {
                    t.querySelectorAll('tr').forEach(tr => {
                      const cells = tr.querySelectorAll('th,td');
                      if (cells.length >= 2) {
                        const k = (cells[0].innerText || '').trim();
                        const v = (cells[1].innerText || '').trim();
                        if (k && v) out.push([k, v]);
                      }
                    });
                  });
                  // Definition lists
                  document.querySelectorAll('dl').forEach(dl => {
                    const dts = dl.querySelectorAll('dt');
                    const dds = dl.querySelectorAll('dd');
                    for (let i=0;i<Math.min(dts.length, dds.length);i++) {
                      const k = (dts[i].innerText || '').trim();
                      const v = (dds[i].innerText || '').trim();
                      if (k && v) out.push([k, v]);
                    }
                  });
                  return out;
                }"""
            )
            for k, v in extracted or []:
                k2 = " ".join(str(k).split()).strip()
                v2 = " ".join(str(v).split()).strip()
                if not k2 or not v2:
                    continue
                if len(k2) > 80 or len(v2) > 200:
                    continue
                attrs.setdefault(k2, v2)
        except Exception:
            pass

        # 2) Bewakoof-like "Product Attributes" section (text-based).
        # Look for nearby key/value lines in body text.
        if not attrs:
            try:
                text = await page.evaluate("() => document.body ? document.body.innerText : ''")
                lines = [l.strip() for l in text.splitlines() if l.strip()]
                # Find section marker
                idx = None
                for i, line in enumerate(lines):
                    if line.lower() == "product attributes":
                        idx = i
                        break
                if idx is not None:
                    # Parse the next ~40 lines for "Key: Value" or alternating key/value.
                    window = lines[idx + 1 : idx + 41]
                    for ln in window:
                        if ":" in ln:
                            k, v = ln.split(":", 1)
                            k = k.strip()
                            v = v.strip()
                            if k and v:
                                attrs.setdefault(k, v)
            except Exception:
                pass

        # 3) Structured data (JSON-LD) fallback.
        if not attrs:
            try:
                ld_json_list = await page.evaluate(
                    """() => Array.from(document.querySelectorAll('script[type="application/ld+json"]'))
                      .map(s => s.textContent || '')
                      .filter(Boolean)"""
                )
                for raw in ld_json_list or []:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except Exception:
                        # Some pages embed multiple JSON objects; skip if invalid.
                        continue

                    def harvest(o: Any) -> None:
                        if isinstance(o, list):
                            for it in o:
                                harvest(it)
                            return
                        if not isinstance(o, dict):
                            return
                        # Product-ish fields
                        for k in ["brand", "color", "material", "pattern", "size"]:
                            v = o.get(k)
                            if isinstance(v, dict):
                                v = v.get("name")
                            if isinstance(v, str) and v.strip():
                                attrs.setdefault(k, v.strip())
                        # Offers / availability
                        offers = o.get("offers")
                        if isinstance(offers, dict):
                            av = offers.get("availability")
                            if isinstance(av, str) and av.strip():
                                attrs.setdefault("availability_raw", av.strip())
                        # Recurse into nested objects
                        for vv in o.values():
                            harvest(vv)

                    harvest(obj)
            except Exception:
                pass

        # 4) URL-based fallback (very heuristic, but works on many SEO-friendly product URLs).
        if not attrs:
            try:
                url = page.url or ""
                slug = url.split("?")[0].rstrip("/").split("/")[-1]
                slug = slug.replace("-", " ").lower()
                # common colors list (extend as needed)
                colors = [
                    "black","white","red","blue","green","yellow","pink","purple","orange","brown",
                    "grey","gray","maroon","navy","beige","cream","olive","teal","brick red",
                ]
                for c in colors:
                    if c in slug:
                        attrs["color"] = c.title()
                        break
                if "mens" in slug or "/mens" in url:
                    attrs.setdefault("gender", "Men")
                if "womens" in slug or "/womens" in url:
                    attrs.setdefault("gender", "Women")
            except Exception:
                pass

        return attrs

    def _clean_price_text_general(self, price_text: Optional[str]) -> Optional[str]:
        """
        Given a blob of text that may include multiple lines (MRP, discount, etc.),
        extract the first currency-like amount.
        """
        if not price_text:
            return None
        t = " ".join(price_text.split())
        patterns = [
            r"(₹\s*[0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]{1,2})?)",
            r"\b(INR)\s*([0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]{1,2})?)\b",
            r"(\$)\s*([0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]{1,2})?)",
            r"(€)\s*([0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]{1,2})?)",
        ]
        for pat in patterns:
            m = re.search(pat, t, flags=re.I)
            if not m:
                continue
            if len(m.groups()) == 1:
                return m.group(1).strip()
            cur = m.group(1).strip().upper()
            num = m.group(2).strip()
            return f"{cur} {num}" if cur == "INR" else f"{cur}{num}"
        return None

    def _normalize_title_to_product_name(self, title: str) -> Optional[str]:
        if not title:
            return None
        t = " ".join(title.split()).strip()
        # Common patterns: "Buy X Online at Y", "X Price in India - Buy X online..."
        if t.lower().startswith("buy "):
            t = t[4:].strip()
        for sep in [" Online at ", " online at ", " Price in India", " - Buy ", " | "]:
            if sep in t:
                t = t.split(sep, 1)[0].strip()
        # If a site prefixes brand/store in title like "Brand - Product", keep RHS.
        if " - " in t and len(t.split(" - ", 1)[0]) <= 25:
            t = t.split(" - ", 1)[1].strip() or t
        # If it still includes an "Online at <store>" tail, strip it.
        for tail in [" online at ", " Online at "]:
            if tail in t:
                t = t.split(tail, 1)[0].strip()
        return t or None

    async def _detect_blocked(self, page: Page) -> Optional[str]:
        """
        Best-effort detection of bot blocks / access denied pages.
        Flipkart frequently serves CAPTCHA/Access Denied to automated browsers.
        """
        # URL-level checks (fast, reliable for Amazon).
        try:
            current_url = page.url or ""
        except Exception:
            current_url = ""
        lowered_url = current_url.lower()
        if "validatecaptcha" in lowered_url or "/errors/validatecaptcha" in lowered_url:
            return "Amazon validateCaptcha detected"

        try:
            html = await page.content()
        except Exception:
            return None
        lowered = html.lower()
        if "access denied" in lowered:
            return "Access Denied page detected"
        if "captcha" in lowered:
            return "CAPTCHA detected"
        # Avoid broad "robot" keyword checks (can appear in legitimate product pages).
        # Instead, match more specific bot-check phrases.
        if "are you a human" in lowered:
            return "Bot-check prompt detected"
        if "robot check" in lowered:
            return "Amazon Robot Check detected"
        if "enter the characters you see" in lowered or "type the characters you see" in lowered:
            return "CAPTCHA challenge text detected"
        return None
    async def _get_text_safe(self, page: Page, selector: str) -> Optional[str]:
        if not selector:
            return None
        locator = page.locator(selector)
        if not await locator.count():
            return None
        try:
            text = (await locator.first.inner_text()).strip()
            return text if text else None
        except Exception:
            return None

    async def _wait_for_any_selector(
        self, page: Page, selectors: List[str], timeout_ms: int
    ) -> None:
        selectors = [s for s in selectors if s]
        if not selectors:
            return
        start = time.monotonic()
        while (time.monotonic() - start) * 1000 < timeout_ms:
            for sel in selectors:
                try:
                    if await page.locator(sel).count() > 0:
                        return
                except Exception:
                    continue
            await asyncio.sleep(0.25)

    async def _extract_option_value(
        self, option: Locator, dim: VariationDimension
    ) -> Optional[str]:
        # Special-case: Amazon inline twister swatches store the variant label
        # in a descendant image's `alt` attribute.
        if dim.option_attribute == "__IMG_ALT__":
            try:
                img = option.locator("img").first
                alt = await img.get_attribute("alt")
                if alt:
                    return alt.strip()
            except Exception:
                pass
            return None

        if dim.option_attribute:
            try:
                val = await option.get_attribute(dim.option_attribute)
                if val:
                    return val.strip()
            except Exception:
                pass
        return None

    async def _select_option_value(
        self,
        page: Page,
        select_parent_selector: str,
        option: Locator,
        dim: VariationDimension,
    ) -> None:
        # For dropdowns, extract the actual "value" attribute from the <option>.
        # Then set it via select_option so Amazon updates price/availability correctly.
        value = None
        try:
            if dim.option_attribute:
                value = await option.get_attribute(dim.option_attribute)
            if not value:
                value = await option.get_attribute("value")
        except Exception:
            value = None

        if value is None:
            # If we can't find a value, fall back to clicking.
            await option.click()
            return

        await page.select_option(select_parent_selector, value=value)
        # Allow the UI to update price/availability after the select change.
        await asyncio.sleep(0.3)

    async def _get_amazon_price_fallback(self, page: Page) -> Optional[str]:
        # Common Amazon price locations for different page types (digital, retail).
        # For Amazon inline "twister" widgets, the selected price is stored in a hidden input.
        try:
            twister_price = page.locator("#twister-plus-price-data-price").first
            twister_unit = page.locator("#twister-plus-price-data-price-unit").first
            if await twister_price.count() > 0:
                v = await twister_price.get_attribute("value")
                if v:
                    v = v.strip()
                    unit = None
                    try:
                        if await twister_unit.count() > 0:
                            unit = await twister_unit.get_attribute("value")
                    except Exception:
                        unit = None
                    if unit:
                        unit = unit.strip()
                        # Example units: "$", "₹", "INR", etc.
                        # We keep it simple: unit + numeric value.
                        return f"{unit}{v}"
                    return v
        except Exception:
            pass

        selectors = [
            "#priceblock_ourprice",
            "#priceblock_dealprice",
            ".a-price .a-offscreen",
            "#corePriceDisplay_desktop_feature_div .a-offscreen",
            ".a-price.a-text-price .a-offscreen",
        ]
        for sel in selectors:
            price = await self._get_text_safe(page, sel)
            if price:
                return price
        return None

    async def _get_amazon_twister_price_stable(
        self, page: Page, max_wait_s: float = 1.2
    ) -> Optional[str]:
        """
        After selecting a twister option, Amazon updates pricing async.
        This helper waits briefly until the hidden twister price stabilizes.
        """
        price_loc = page.locator("#twister-plus-price-data-price").first
        unit_loc = page.locator("#twister-plus-price-data-price-unit").first
        try:
            initial_v = await price_loc.get_attribute("value")
            initial_u = await unit_loc.get_attribute("value")
        except Exception:
            initial_v, initial_u = None, None

        start = asyncio.get_event_loop().time()
        last_formatted = None
        stable_count = 0
        saw_change = False

        def format(u: Optional[str], v: Optional[str]) -> Optional[str]:
            if not v:
                return None
            if not u:
                return v
            u = u.strip()
            v = v.strip()
            if u.upper() == "INR":
                return f"INR {v}"
            return f"{u}{v}" if not u.endswith(" ") else f"{u}{v}"

        while asyncio.get_event_loop().time() - start < max_wait_s:
            try:
                v = await price_loc.get_attribute("value")
                u = await unit_loc.get_attribute("value")
            except Exception:
                v, u = None, None

            formatted = format(u, v)
            if formatted and initial_v and v and formatted != format(initial_u, initial_v):
                saw_change = True

            if formatted and formatted == last_formatted:
                if saw_change:
                    stable_count += 1
                    if stable_count >= 2:
                        return formatted
            else:
                stable_count = 0
                last_formatted = formatted

            await asyncio.sleep(0.1)

        # If it never changed, return whatever we last saw.
        return last_formatted or format(initial_u, initial_v)

    def _parse_money_from_text(self, text: str) -> Optional[str]:
        """
        Extract a money-like value from Amazon swatch tile text.
        Examples we might see:
        - "$245.99"
        - "₹11,826.07"
        - "INR 11,826.07"
        """
        if not text:
            return None

        patterns = [
            # Indian rupee symbol
            r"(₹)\s*([0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]+)?)",
            # USD symbol
            r"(\$)\s*([0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]+)?)",
            # INR keyword
            r"\b(INR)\s*([0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]+)?)\b",
        ]
        for pat in patterns:
            m = re.search(pat, text, flags=re.I)
            if not m:
                continue
            cur = m.group(1).strip().upper()
            num = m.group(2).strip()
            if cur == "INR":
                return f"INR {num}"
            return f"{cur}{num}"

        # Fallback: just number (no currency). We keep as-is.
        m2 = re.search(r"([0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]+)?)", text)
        return m2.group(1).strip() if m2 else None

    def _format_inr(self, price: Optional[str]) -> Optional[str]:
        if not price:
            return price
        p = price.strip()
        # If it's already formatted with commas/spaces, keep it.
        if "," in p or "INR " in p:
            return p.replace("INR", "INR").strip()

        m = re.match(r"^(INR)\s*([0-9]+)(\.[0-9]+)?$", p, flags=re.I)
        if not m:
            return price
        prefix = "INR"
        int_part = m.group(2)
        dec_part = m.group(3) or ""
        try:
            formatted_int = f"{int(int_part):,}"
        except ValueError:
            return price
        return f"{prefix} {formatted_int}{dec_part}"

    async def _get_amazon_option_price(
        self,
        page: Page,
        dim: VariationDimension,
        target_value: str,
    ) -> Optional[str]:
        """
        For Amazon inline twister widgets, option elements often contain
        the per-option price inside their innerText (swatch tiles).
        """
        loc = page.locator(dim.selector)
        count = await loc.count()
        for i in range(count):
            opt = loc.nth(i)

            # Use our existing label extraction to find the matching option.
            opt_value = await self._extract_option_value(opt, dim)
            if not opt_value:
                try:
                    opt_value = (await opt.inner_text()).strip()
                except Exception:
                    opt_value = None
            if not opt_value:
                continue

            if target_value not in opt_value:
                continue

            try:
                txt = (await opt.inner_text()).strip()
            except Exception:
                txt = ""
            return self._parse_money_from_text(txt)
        return None

    async def _get_amazon_availability_fallback(self, page: Page) -> Optional[str]:
        selectors = [
            "#availability .a-color-success",
            "#availability .a-color-price",
            "#availability span",
            ".a-size-medium.a-color-success",
        ]
        for sel in selectors:
            txt = await self._get_text_safe(page, sel)
            if txt:
                # Heuristic: keep it readable by collapsing whitespace.
                return " ".join(txt.split())
        return None


# Example: Amazon product configuration (works for many categories).
#
# Uses Amazon "inline twister" (common on electronics/phones) for:
# - model_name
# - color
# - configuration (e.g. 64GB/128GB)
#
# Also keeps a size dropdown option for clothing-style pages.
AMAZON_CLOTHING_CONFIG = ScrapeConfig(
    site="amazon",
    product_name_selector="#productTitle",
    price_selector="#corePriceDisplay_desktop_feature_div .a-offscreen",
    availability_selector="#availability .a-color-success, #availability .a-color-price",
    wait_for_network_idle=False,
    variation_dimensions=[
        VariationDimension(
            name="variant",
            selector=(
                "div[id*='twister-dim-values-container'] "
                "li.inline-twister-swatch:not(:has(img[alt])):not(:has-text('GB'))"
            ),
        ),
        VariationDimension(
            name="color",
            selector=(
                "div[id*='twister-dim-values-container'] "
                "li.inline-twister-swatch:has(img[alt])"
            ),
            option_attribute="__IMG_ALT__",
        ),
        VariationDimension(
            name="configuration",
            selector=(
                "div[id*='twister-dim-values-container'] "
                "li.inline-twister-swatch:not(:has(img[alt])):has-text('GB')"
            ),
        ),
        VariationDimension(
            name="size",
            selector="select#native_size_name option:not([value='-1'])",
            option_attribute="value",
            select_parent_selector="select#native_size_name",
        ),
    ],
)


# Flipkart product configuration (basic, works for many product pages).
# Flipkart’s DOM varies by category; we start with robust title/price selectors
# and return a single default variation if explicit swatches are not detectable.
FLIPKART_PRODUCT_CONFIG = ScrapeConfig(
    site="flipkart",
    product_name_selector="span.B_NuCI, h1 span",
    # Flipkart price often appears in a div with "_30jeq3" class.
    price_selector="div._30jeq3._16Jk6d, div._30jeq3",
    # Availability is not consistently exposed; keep empty selector to avoid false positives.
    availability_selector="",
    wait_for_network_idle=False,
    variation_dimensions=[],
)


# Generic fallback configuration for other ecommerce sites.
GENERIC_ECOM_CONFIG = ScrapeConfig(
    site="generic",
    # Many sites don't have an <h1>; we fall back to page title normalization.
    product_name_selector="h1, [itemprop='name'], [data-testid*='title'], [class*='title'], [class*='Title']",
    # Try a handful of common price hooks, but we also regex-fallback.
    price_selector=(
        "[itemprop='price'], [data-testid*='price'], [data-testid*='Price'], "
        "[class*='price'], [class*='Price'], [id*='price'], [id*='Price']"
    ),
    availability_selector="",
    wait_for_network_idle=False,
    variation_dimensions=[],
)

