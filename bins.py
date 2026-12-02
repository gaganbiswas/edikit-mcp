import asyncio
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from errors import UpstreamError

BASE = "https://www.edinburgh.gov.uk"
SITEMAP_URL = f"{BASE}/sitemap.xml"
USER_AGENT = "edikit-mcp/0.1 (+https://github.com/YOUR_USERNAME/edikit-mcp)"

SITEMAP_TTL = 7 * 24 * 3600      # street list rarely changes
RECORD_TTL = 30 * 24 * 3600      # calendar codes change about once a year
MIN_REQUEST_GAP = 1.5            # seconds between requests to the council site
MAX_RECORD_FETCHES = 20          # never fetch more pages than this per question
MAX_STREET_CHOICES = 1           # more distinct streets than this -> ask the user which
MAX_SITEMAP_FILES = 20           # safety limit when following a sitemap index

KERBSIDE_DIRECTORY = "recycling and waste bin collections"
FOOD_DIRECTORY = "food waste collections"

ATTRIBUTION = "Source: The City of Edinburgh Council website (edinburgh.gov.uk)."
COMMUNAL_NOTE = (
    "If you use communal (shared street) bins or a bin hub, these kerbside "
    "calendars may not apply. Check edinburgh.gov.uk/bins-recycling."
)

_RECORD_PATH = re.compile(r"^/directory-record/(\d+)/([^/?#]*)")
_SM_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"

# Street-type words are written both ways on the council site ("Road"/"Rd").
# Map everything to one form so either spelling matches.
_ABBREVIATIONS = {
    "road": "rd", "street": "st", "saint": "st", "avenue": "ave", "place": "pl",
    "crescent": "cres", "gardens": "gdns", "terrace": "ter", "drive": "dr",
    "court": "ct", "square": "sq",
}


class BinDataError(UpstreamError):
    """The council site couldn't be reached or understood."""


# --------------------------------------------------------------------------
# Pure helpers (easy to unit test)
# --------------------------------------------------------------------------

def tokens(text: str) -> list[str]:
    """'St Mary's Road' -> ['st', 'marys', 'rd']"""
    words = re.findall(r"[a-z0-9]+", (text or "").lower().replace("'", "").replace("’", ""))
    return [_ABBREVIATIONS.get(w, w) for w in words]


@dataclass(frozen=True)
class RecordLink:
    record_id: str
    slug: str
    url: str

    @property
    def slug_tokens(self) -> list[str]:
        return tokens(self.slug.replace("-", " "))

    @property
    def label(self) -> str:
        return re.sub(r"-+", " ", self.slug).strip().title()


def parse_sitemap(xml_text: str) -> tuple[list[RecordLink], list[str]]:
    """Return (directory-record links, child sitemap URLs) from a sitemap or sitemap index."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise BinDataError("The council sitemap couldn't be read.") from e
    records: dict[str, RecordLink] = {}
    children: list[str] = []
    is_index = root.tag.endswith("sitemapindex")
    for loc in root.iter(f"{_SM_NS}loc"):
        url = (loc.text or "").strip()
        if not url:
            continue
        if is_index:
            children.append(url)
            continue
        parsed = urlparse(url)
        m = _RECORD_PATH.match(parsed.path)
        if m and parsed.netloc.endswith("edinburgh.gov.uk"):
            rid, slug = m.group(1), m.group(2)
            records.setdefault(rid, RecordLink(rid, slug, url))  # dedupe by ID
    return list(records.values()), children


def match_streets(links: list[RecordLink], query: str) -> list[RecordLink]:
    """Records whose slug contains every word of the query (whole words only)."""
    q = tokens(query)
    if not q:
        return []
    return [l for l in links if all(t in l.slug_tokens for t in q)]


def street_key(link: RecordLink) -> tuple[str, ...]:
    """The street-name part of a slug, without house-number ranges.

    'lanark-road-293-601-odd-476-632-even' -> ('lanark', 'rd')
    'a70-glenbrook-rd-to-b7031'            -> ('a70', 'glenbrook', 'rd', 'to', 'b7031')
    """
    out = []
    for t in link.slug_tokens:
        if t.isdigit() or t in ("all", "except", "numbers", "odd", "even", "and"):
            break
        out.append(t)
    return tuple(out) or tuple(link.slug_tokens)


def group_by_street(links: list[RecordLink], query: str) -> dict[tuple[str, ...], list[RecordLink]]:
    """Group matching records by street. If one street's name exactly equals the
    query, keep only that street (so 'Sinclair Place' ignores 'Sinclair Place North')."""
    groups: dict[tuple[str, ...], list[RecordLink]] = {}
    for l in links:
        groups.setdefault(street_key(l), []).append(l)
    exact = tuple(tokens(query))
    if exact in groups:
        return {exact: groups[exact]}
    return groups


def street_label(link: RecordLink) -> str:
    """Display name in the council's own words: 'sinclair-place-12-20' -> 'Sinclair Place'."""
    raw = [w for w in re.split(r"-+", link.slug) if w]
    return " ".join(raw[: len(street_key(link))]).title()


def parse_record(html: str, url: str) -> dict[str, Any]:
    """Read a directory-record page: its directory and its labelled fields."""
    soup = BeautifulSoup(html, "html.parser")
    crumbs = [li.get_text(" ", strip=True) for li in soup.select("ol.list--breadcrumb li")]
    directory = crumbs[-2] if len(crumbs) >= 2 else ""
    fields: dict[str, str] = {}
    links: dict[str, str] = {}
    for dt in soup.select("dl.list--definition dt"):
        dd = dt.find_next_sibling("dd")
        if dd is None:
            continue
        label = dt.get_text(" ", strip=True)
        fields[label] = re.sub(r"\s+", " ", dd.get_text(" ", strip=True))
        a = dd.find("a", href=True)
        if a:
            links[label] = a["href"]
    if not fields:
        raise BinDataError(f"No details found on {url}; the page layout may have changed.")
    return {"url": url, "directory": directory, "breadcrumbs": crumbs, "fields": fields, "links": links}


def house_number_matches(street_text: str, number: int) -> bool | None:
    """Does a record like 'Lanark Road 293 - 601 Odd & 476 - 632 Even' cover this number?

    Returns True/False, or None when the record has no number ranges (whole street).
    """
    text = street_text.lower()

    exc = re.search(r"all except (?:numbers?\s*)?([\d,\s&and]+)", text)
    if exc:
        excluded = {int(n) for n in re.findall(r"\d+", exc.group(1))}
        return number not in excluded

    # "293 - 601 Odd", "1-15", "476 - 632 Even". \b stops 'A70' or 'B7031' matching.
    ranges = re.findall(r"\b(\d+)\s*-+\s*(\d+)\b\s*(odd|even)?", text)
    if not ranges:
        return None
    for lo, hi, parity in ranges:
        lo_i, hi_i = sorted((int(lo), int(hi)))
        if not lo_i <= number <= hi_i:
            continue
        if parity == "odd" and number % 2 == 0:
            continue
        if parity == "even" and number % 2 == 1:
            continue
        return True
    return False


def classify(record: dict[str, Any]) -> dict[str, Any] | None:
    """Turn a parsed record into a kerbside or food-waste result, or None if it isn't one."""
    directory = record["directory"].lower().strip()
    if re.search(r"\b20\d\d\b", directory):
        return None  # old archived directories, e.g. "... collections 2022"
    f, links = record["fields"], record["links"]
    street = f.get("Street", "")
    if directory == KERBSIDE_DIRECTORY or "Calendar code" in f:
        return {
            "type": "kerbside",
            "street": street,
            "calendar_code": f.get("Calendar code"),
            "calendar_url": links.get("Calendar URL") or f.get("Calendar URL"),
            "source": record["url"],
        }
    if directory == FOOD_DIRECTORY:
        return {
            "type": "food_waste",
            "street": street,
            "collection_day": f.get("Collection day"),
            "source": record["url"],
        }
    # Any other directory under "Bin collection days" (e.g. garden waste,
    # communal bins): return its fields as they are rather than dropping it.
    crumbs = [c.lower() for c in record.get("breadcrumbs", [])]
    if "bin collection days" in crumbs or "bins and recycling" in crumbs:
        return {
            "type": "other_bin_service",
            "service": record["directory"],
            "street": street,
            "details": {k: v for k, v in f.items() if k != "Street"},
            "links": {k: v for k, v in links.items()},
            "source": record["url"],
        }
    return None


# --------------------------------------------------------------------------
# Client: caching and polite fetching
# --------------------------------------------------------------------------

@dataclass
class _Entry:
    value: Any
    at: float = field(default_factory=time.monotonic)

    def fresh(self, ttl: float) -> bool:
        return time.monotonic() - self.at < ttl


class BinData:
    def __init__(self, client: httpx.AsyncClient | None = None, request_gap: float = MIN_REQUEST_GAP):
        self._client = client
        self._gap = request_gap
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._sitemap: _Entry | None = None
        self._records: dict[str, _Entry] = {}

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=20, follow_redirects=True, headers={"User-Agent": USER_AGENT}
            )
        return self._client

    async def _get(self, url: str) -> str:
        """One request at a time, with a pause between them."""
        async with self._lock:
            wait = self._gap - (time.monotonic() - self._last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                resp = await self.client.get(url)
            except httpx.HTTPError as e:
                raise BinDataError(f"The council website is unavailable: {e}") from e
            finally:
                self._last_request = time.monotonic()
        if resp.status_code == 429:
            raise BinDataError("The council website asked us to slow down. Try again later.")
        if resp.status_code != 200:
            raise BinDataError(f"The council website returned HTTP {resp.status_code} for {url}.")
        return resp.text

    async def record_links(self) -> list[RecordLink]:
        if self._sitemap and self._sitemap.fresh(SITEMAP_TTL):
            return self._sitemap.value
        found: dict[str, RecordLink] = {}
        queue, seen = [SITEMAP_URL], set()
        while queue and len(seen) < MAX_SITEMAP_FILES:
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            links, children = parse_sitemap(await self._get(url))
            for l in links:
                found.setdefault(l.record_id, l)
            queue.extend(c for c in children if urlparse(c).netloc.endswith("edinburgh.gov.uk"))
        if not found:
            raise BinDataError("No directory records were found in the council sitemap.")
        links = list(found.values())
        self._sitemap = _Entry(links)
        return links

    async def record(self, link: RecordLink) -> dict[str, Any]:
        hit = self._records.get(link.record_id)
        if hit and hit.fresh(RECORD_TTL):
            return hit.value
        parsed = parse_record(await self._get(link.url), link.url)
        self._records[link.record_id] = _Entry(parsed)
        return parsed

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()