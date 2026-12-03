import asyncio
import time
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from mcp.server.mcpserver.exceptions import ToolError

BASE_URL = "https://www.edinburgh.gov.uk/directory/10251/a-to-z/"

# For ethics and permission
USER_AGENT = "edikit-mcp/0.1 (+https://github.com/gaganbiswas/edikit-mcp)"

CACHE_TTL = 7 * 24 * 3600
_cache: dict[str, tuple[float, list[dict[str, str]]]] = {}


async def _fetch(client: httpx.AsyncClient, url: str) -> str:
    try:
        resp = await client.get(url)
        resp.raise_for_status()
    except httpx.HTTPError as e:
        raise ToolError(f"Couldn't reach the council website ({e}). Try again later.") from e
    return resp.text


async def _get_all_streets_from_first_letter(
    client: httpx.AsyncClient, first_letter: str
) -> list[dict[str, str]]:
    hit = _cache.get(first_letter)
    if hit and time.monotonic() - hit[0] < CACHE_TTL:
        return hit[1]

    streets: list[dict[str, str]] = []
    url: str | None = f"{BASE_URL}{first_letter}"

    while url:
        soup = BeautifulSoup(await _fetch(client, url), "html.parser")

        for a in soup.select("ul.list--record li.list__item a.list__link"):
            streets.append({
                "street_name": a.get_text(strip=True),
                "url": urljoin(url, a["href"]),
            })

        next_link = soup.select_one("li.pagination__item--next a.pagination__link")
        url = urljoin(url, next_link["href"]) if next_link else None

        if url:
            await asyncio.sleep(1)

    _cache[first_letter] = (time.monotonic(), streets)
    return streets


async def _get_streets(client: httpx.AsyncClient, street_name: str) -> list[dict[str, str]]:
    streets = await _get_all_streets_from_first_letter(client, street_name[0])
    matched = [s for s in streets if street_name in s["street_name"].lower()]
    exact = [s for s in matched if s["street_name"].lower() == street_name]
    return exact or matched


async def get_records(street_name: str) -> list[str] | dict[str, str | None] | None:
    async with httpx.AsyncClient(
        follow_redirects=True, timeout=30, headers={"User-Agent": USER_AGENT}
    ) as client:
        matched = await _get_streets(client, street_name)

        if not matched:
            return None
        if len(matched) > 1:
            return [m["street_name"] for m in matched]

        match = matched[0]
        soup = BeautifulSoup(await _fetch(client, match["url"]), "html.parser")
        link = soup.select_one("dd.definition__content--link a[href]")

        return {
            "street": match["street_name"],
            "calendar_url": link["href"] if link else None,
        }