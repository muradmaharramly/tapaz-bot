"""Async Tap.az listings scraper with bounded pagination and detail lookups."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime
from urllib.parse import urlencode, urljoin
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from config import request_headers

logger = logging.getLogger(__name__)
LISTINGS_URL = "https://tap.az/elanlar/elektronika/telefonlar"
GRAPHQL_URL = "https://tap.az/graphql"
PHONE_CATEGORY_ID = "190"
PHONE_CATEGORY_GID = "Z2lkOi8vdGFwL0NhdGVnb3J5LzYxOQ"
PAGE_SIZE = 50

LISTINGS_QUERY = """query PhoneListings($keywords: String, $after: String, $first: Int, $filters: AdFilterInput) {
  adSearch(
    keywords: $keywords,
    source: DESKTOP,
    filters: $filters
  ) {
    ads(first: $first, after: $after) {
      nodes { legacyResourceId path price region title updatedAt }
      pageInfo { endCursor hasNextPage }
    }
  }
}"""


class TapAzScrapeError(RuntimeError):
    """Raised when Tap.az could not be read reliably for a scan."""


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return stamp.replace(tzinfo=ZoneInfo("Asia/Baku")) if stamp.tzinfo is None else stamp
    except ValueError:
        return None


def _jsonld_timestamps(value):
    if isinstance(value, dict):
        # Prefer publication/availability dates; dateModified can change when
        # a seller edits an old listing and must not make it look newly posted.
        for key in ("datePublished", "availabilityStarts", "dateCreated"):
            stamp = _parse_timestamp(value.get(key))
            if stamp:
                yield stamp
        for child in value.values():
            yield from _jsonld_timestamps(child)
    elif isinstance(value, list):
        for child in value:
            yield from _jsonld_timestamps(child)


def _text(node) -> str:
    return " ".join(node.stripped_strings) if node else ""


def _detail_attribute(soup: BeautifulSoup, label: str) -> str:
    """Read Tap.az's label/value detail rows (for example, Rəng → Black)."""
    values = list(soup.stripped_strings)
    normalized_label = label.casefold().replace("ə", "e").replace("ı", "i").strip()
    for index, value in enumerate(values[:-1]):
        normalized = value.casefold().replace("ə", "e").replace("ı", "i").strip(" :")
        if normalized == normalized_label:
            return values[index + 1]
    return ""


def _price(value: str) -> int | None:
    # Tap.az formats fractional AZN as e.g. "2 149,99 ₼". Filters use
    # whole AZN, so discard the fractional part instead of turning it into 214999.
    match = re.search(r"\d[\d\s\u00a0]*(?:[,.]\d{1,2})?", value)
    if not match:
        return None
    amount = match.group(0).replace("\u00a0", " ").strip()
    if "," in amount:
        amount = amount.split(",", 1)[0]
    elif "." in amount:
        whole, fraction = amount.rsplit(".", 1)
        amount = whole if len(fraction) <= 2 else amount.replace(".", "")
    digits = re.sub(r"\D", "", amount)
    return int(digits) if digits else None


def parse_listings(html: str, base_url: str = LISTINGS_URL) -> list[dict[str, str | int | None]]:
    soup = BeautifulSoup(html, "lxml")
    results: list[dict[str, str | int | None]] = []
    seen: set[str] = set()
    # Current Tap.az cards expose stable test IDs; keep legacy selectors as a fallback.
    cards = soup.select("a[data-testid='ad-card'][href], a[data-stat='ad-card-link'][href]")
    if not cards:
        cards = soup.select(".products-i, .products-i__link, .products a[href*='/elanlar/']")
    for card in cards:
        anchor = card if card.name == "a" and card.get("href") else card.select_one("a[href]")
        if not anchor:
            continue
        link = urljoin(base_url, anchor.get("href", ""))
        match = re.search(r"/(\d{5,})(?:/?(?:\?.*)?)$", anchor.get("href", ""))
        # Older links sometimes end with a numeric ID after a slug.
        if not match:
            match = re.search(r"(?:/|[-_])(\d{5,})(?:/)?(?:\?.*)?$", anchor.get("href", ""))
        if not match:
            continue
        ad_id = match.group(1)
        if ad_id in seen:
            continue
        seen.add(ad_id)
        scope = card if card.name != "a" else card.parent or card
        title = (
            _text(scope.select_one("[data-testid='ad-card-title']"))
            or _text(scope.select_one(".products-name, .products-i__name, .title, h3, h2"))
            or (scope.select_one("img[alt]").get("alt", "") if scope.select_one("img[alt]") else "")
            or _text(anchor)
        )
        price_text = _text(scope.select_one("[data-testid='ad-card-price'], .price, .products-price, .products-i__price, [class*='price']"))
        if not title:
            continue
        additional = _text(scope.select_one("[data-testid='ad-card-additional']"))
        if additional:
            city, _, date = additional.partition(",")
            city, date = city.strip(), date.strip()
        else:
            city = _text(scope.select_one(".products-region, .products-i__description, .region, [class*='region']"))
            date = _text(scope.select_one(".products-date, .products-i__datetime, time, [class*='date']"))
        results.append({"id": ad_id, "title": title, "price": _price(price_text), "link": link, "city": city, "date": date})
    return results


class TapAzScraper:
    def __init__(self, timeout: float = 20.0, delay: float = 1.0, max_pages: int = 3):
        self.timeout = timeout
        self.delay = delay
        self.max_pages = max_pages

    async def _get(self, client: httpx.AsyncClient, url: str) -> str | None:
        try:
            response = await client.get(url, headers=request_headers())
            if response.status_code == 429:
                retry = response.headers.get("Retry-After", "")
                wait = min(float(retry), 30.0) if retry.isdigit() else 10.0
                logger.warning("Tap.az rate limited request; waiting %.1fs", wait)
                await asyncio.sleep(wait)
                return None
            response.raise_for_status()
            return response.text
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Tap.az request failed for %s: %s", url, exc)
            return None

    async def fetch_listings(self, search_terms: list[str] | None = None) -> list[dict[str, str | int | None]]:
        """Fetch Tap.az listings using its cursor-based GraphQL pagination.

        Tap.az's HTML ``page=2`` parameter repeats the same promoted cards;
        GraphQL ``after`` is required to reach the next actual result page.
        An empty keyword search gives the newest phone-category feed, which
        catches recent ads that keyword indexing has not surfaced yet.
        """
        keywords = " ".join(search_terms) if search_terms else None
        found: dict[str, dict[str, str | int | None]] = {}
        after: str | None = None
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
            for page in range(self.max_pages):
                try:
                    response = await client.post(
                        GRAPHQL_URL,
                        json={
                            "query": LISTINGS_QUERY,
                            "operationName": "PhoneListings",
                            "variables": {
                                "keywords": keywords,
                                "after": after,
                                "first": PAGE_SIZE,
                                "filters": {"categoryId": PHONE_CATEGORY_GID},
                            },
                        },
                        headers={**request_headers(), "Referer": LISTINGS_URL, "Origin": "https://tap.az"},
                    )
                    if response.status_code == 429:
                        retry = response.headers.get("Retry-After", "")
                        wait = min(float(retry), 30.0) if retry.isdigit() else 10.0
                        logger.warning("Tap.az GraphQL rate limited; waiting %.1fs", wait)
                        await asyncio.sleep(wait)
                        if page == 0:
                            raise TapAzScrapeError("Tap.az sorğusuna limit qoydu.")
                        break
                    response.raise_for_status()
                    payload = response.json()
                    if payload.get("errors"):
                        raise TapAzScrapeError(f"Tap.az GraphQL xətası: {payload['errors'][0].get('message', 'naməlum xəta')}")
                    connection = payload.get("data", {}).get("adSearch", {}).get("ads", {})
                    nodes = connection.get("nodes", [])
                    if not nodes:
                        break
                    for node in nodes:
                        ad_id = str(node.get("legacyResourceId") or "")
                        path = str(node.get("path") or "")
                        if not ad_id:
                            match = re.search(r"/(\d{5,})(?:/)?$", path)
                            ad_id = match.group(1) if match else ""
                        if not ad_id or not node.get("title"):
                            continue
                        price_value = node.get("price")
                        found[ad_id] = {
                            "id": ad_id,
                            "title": str(node["title"]),
                            "price": int(float(price_value)) if price_value is not None else None,
                            "link": urljoin("https://tap.az", path),
                            "city": str(node.get("region") or ""),
                            "date": "",
                            "published_at": node.get("updatedAt"),
                        }
                    page_info = connection.get("pageInfo", {})
                    next_cursor = page_info.get("endCursor")
                    if not page_info.get("hasNextPage") or not next_cursor or next_cursor == after:
                        break
                    after = str(next_cursor)
                    if self.delay and page + 1 < self.max_pages:
                        await asyncio.sleep(self.delay)
                except TapAzScrapeError:
                    if not found:
                        raise
                    logger.exception("Tap.az cursor pagination stopped after a partial result")
                    break
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    logger.warning("Tap.az GraphQL request failed: %s", exc)
                    if not found:
                        raise TapAzScrapeError("Tap.az-dan elanları oxumaq alınmadı.") from exc
                    break
        if found:
            return list(found.values())
        # Keep the HTML path as a defensive fallback if the API changes.
        if search_terms:
            logger.info("Tap.az GraphQL returned no cards; trying the HTML search fallback")
            return await self._fetch_html_listings(search_terms)
        raise TapAzScrapeError("Tap.az telefon kateqoriyası hazırda boş cavab verdi.")

    async def _fetch_html_listings(self, search_terms: list[str] | None = None) -> list[dict[str, str | int | None]]:
        found: dict[str, dict[str, str | int | None]] = {}
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
            for page in range(1, self.max_pages + 1):
                if search_terms:
                    params = {"q[category_id]": PHONE_CATEGORY_ID, "q[keywords]": " ".join(search_terms)}
                    if page > 1:
                        params["page"] = str(page)
                    url = f"{LISTINGS_URL}?{urlencode(params)}"
                else:
                    url = LISTINGS_URL if page == 1 else f"{LISTINGS_URL}?page={page}"
                html = await self._get(client, url)
                if html is None:
                    if not found:
                        raise TapAzScrapeError("Tap.az-a qoşulmaq alınmadı.")
                    break
                ads = parse_listings(html)
                if not ads:
                    # Tap.az returns an empty result card for an unmatched search.
                    # Fall back to the recent category cards, then apply our own
                    # strict matcher instead of misreporting a fetch failure.
                    if page == 1 and search_terms:
                        logger.info("Tap.az keyword search returned no cards; using recent phone cards as fallback")
                        return await self.fetch_listings()
                    if not found:
                        raise TapAzScrapeError("Tap.az açıldı, amma elan kartları oxuna bilmədi.")
                    break
                for ad in ads:
                    found[str(ad["id"])] = ad
                if self.delay and page < self.max_pages:
                    await asyncio.sleep(self.delay)
        # Keep Tap.az's own search order. IDs do not encode a reliable publish
        # time, and VIP/promoted cards can appear in a different order.
        return list(found.values())

    async def fetch_ad_info(self, url: str) -> dict[str, str | datetime | None] | None:
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
            html = await self._get(client, url)
        if not html:
            return None
        soup = BeautifulSoup(html, "lxml")
        description_node = soup.select_one("[data-testid='ad-description'], .product-description, .description, [itemprop='description'], .product__description")
        description = _text(description_node)
        page_text = _text(soup.body)
        folded_page = page_text.casefold().replace("ə", "e").replace("ı", "i")
        # Tap.az store listings expose a "Mağazaya keç" link/button. Listings
        # without that store marker are treated as individual sellers.
        seller_type = "shop" if any(marker in folded_page for marker in ("magazaya kec", "magazaya keç", "magaza profili")) else "individual"
        color = _detail_attribute(soup, "Rəng")

        timestamps: list[datetime] = []
        for script in soup.select("script[type='application/ld+json']"):
            try:
                timestamps.extend(_jsonld_timestamps(json.loads(script.string or script.get_text())))
            except (json.JSONDecodeError, TypeError):
                continue
        if not timestamps:
            meta = soup.select_one("meta[property='og:updated_time']")
            parsed_meta = _parse_timestamp(meta.get("content") if meta else None)
            if parsed_meta:
                timestamps.append(parsed_meta)
        return {
            "description": description,
            "published_at": max(timestamps) if timestamps else None,
            "seller_type": seller_type,
            "color": color,
        }

    async def fetch_description(self, url: str) -> str | None:
        info = await self.fetch_ad_info(url)
        return str(info["description"]) if info is not None else None
