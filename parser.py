from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urljoin

import aiohttp
from bs4 import BeautifulSoup

from config import REQUEST_DELAY_SEC, SANTECH_BASE_URL, USER_AGENT

log = logging.getLogger(__name__)


@dataclass
class ProductSnapshot:
    article: str | None
    title: str
    url: str
    price: float | None
    quantity: float | None
    unit: str | None = None
    available_title: str | None = None


class SantechParser:
    """Парсер карточек товара santech.ru с мягким интервалом между запросами."""

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._last_request_ts = 0.0

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=30)
            self._session = aiohttp.ClientSession(
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.7",
                },
                timeout=timeout,
            )

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _get_html(self, url: str) -> str:
        if self._session is None:
            await self.start()
        assert self._session is not None

        loop = asyncio.get_running_loop()
        wait = self._last_request_ts + REQUEST_DELAY_SEC - loop.time()
        if wait > 0:
            await asyncio.sleep(wait)

        async with self._session.get(url) as response:
            self._last_request_ts = loop.time()
            response.raise_for_status()
            return await response.text(errors="replace")

    async def resolve_article(self, article: str, limit: int = 5) -> list[dict[str, Any]]:
        """Ищет товар по артикулу через подсказки сайта /catalog/autocomplete/."""
        query = quote(article.strip())
        url = f"{SANTECH_BASE_URL}/catalog/autocomplete/?term={query}"
        markup = await self._get_html(url)
        soup = BeautifulSoup(markup, "lxml")

        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for link in soup.select(".ss-search-item a[href]"):
            href = urljoin(SANTECH_BASE_URL, link.get("href", ""))
            if href in seen:
                continue
            seen.add(href)
            title_el = link.select_one(".ss-search-item__title")
            price_el = link.select_one(".ss-search-item__price")
            results.append(
                {
                    "url": href,
                    "title": title_el.get_text(" ", strip=True) if title_el else "Товар",
                    "price_text": price_el.get_text(" ", strip=True) if price_el else "",
                }
            )
            if len(results) >= limit:
                break
        return results

    async def parse_url(self, url: str) -> ProductSnapshot:
        markup = await self._get_html(url)
        return self.parse_html(markup, url)

    def parse_html(self, markup: str, url: str) -> ProductSnapshot:
        soup = BeautifulSoup(markup, "lxml")

        title_el = soup.select_one("h1.ss-category-title")
        if title_el is None:
            og = soup.find("meta", property="og:title")
            title = og.get("content", "").strip() if og else "Товар"
        else:
            title = title_el.get_text(" ", strip=True)

        price: float | None = None
        price_meta = soup.select_one(".ss-product-info__price meta[itemprop='price']")
        if price_meta and price_meta.get("content"):
            price = self._to_float(price_meta["content"])

        article: str | None = None
        for prop in soup.select(".ss-product-property"):
            direct = prop.find_all("div", recursive=False)
            if len(direct) >= 2:
                label = direct[0].get_text(" ", strip=True)
                if label in ("Номенклатурный номер", "Артикул", "Арт."):
                    article = direct[1].get_text(" ", strip=True)
                    break
        if not article:
            vendor = soup.select_one(".ss-catalog-mini-card__vendor-code span")
            if vendor:
                article = vendor.get_text(" ", strip=True)
        if not article:
            match = re.search(r"Номенклатурный номер\s*</div>\s*<div>\s*<div>\s*([^<]+)", markup)
            if match:
                article = html.unescape(match.group(1)).strip()

        quantity: float | None = None
        unit: str | None = None
        available_title: str | None = None

        # Новый вариант разметки: остатки по складам.
        stock_rows = soup.select(".territory-choose__list[data-available]")
        if stock_rows:
            quantity = sum(self._to_float(row["data-available"]) or 0 for row in stock_rows)
            count_el = stock_rows[0].select_one(".ss-js-price__mixed")
            if count_el:
                unit = self._extract_unit(count_el.get_text(" ", strip=True))
        else:
            popup = soup.select_one("[data-territories]")
            if popup and popup.get("data-territories"):
                try:
                    data = json.loads(html.unescape(popup["data-territories"]))
                    quantity = sum(
                        self._to_float(v["territory_available"]["count"]) or 0
                        for v in data.values()
                        if isinstance(v, dict) and "territory_available" in v
                    )
                    first = next(iter(data.values()), {})
                    unit = self._extract_unit(str(popup.get("data-unit") or ""))
                    av = first.get("territory_available", {})
                    available_title = av.get("available_title")
                except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    log.warning("Не удалось разобрать data-territories: %s", exc)

        if available_title is None:
            avail_el = soup.select_one(
                ".ss-product-info .ss-js-price__available-title,"
                " .ss-catalog-mini-card__available .ss-js-price__available-title"
            )
            if avail_el:
                available_title = avail_el.get_text(" ", strip=True)

        if unit is None:
            unit_el = soup.select_one(".ss-product-info__buy-block .ss-quantity__unit")
            if unit_el:
                unit = unit_el.get_text(" ", strip=True)

        return ProductSnapshot(
            article=article,
            title=title,
            url=url,
            price=price,
            quantity=quantity,
            unit=unit,
            available_title=available_title,
        )

    @staticmethod
    def _to_float(value: Any) -> float | None:
        if value is None:
            return None
        text = str(value).replace("\u00a0", "").replace(" ", "").replace(",", ".")
        match = re.search(r"-?\d+(?:\.\d+)?", text)
        return float(match.group()) if match else None

    @staticmethod
    def _extract_unit(text: str) -> str | None:
        match = re.search(r"\d[\d\s,.]*\s*([^\d\s]+)", text)
        if match:
            return match.group(1).strip()
        return text.strip() or None
