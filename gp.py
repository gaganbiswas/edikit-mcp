import json
import re
import math
from datetime import datetime, date
from typing import Any
import httpx
import time
from dataclasses import dataclass

OPENDATA_API = "https://www.opendata.nhs.scot/api/3/action"
POSTCODES_API = "https://api.postcodes.io"
USER_AGENT = "edikit-mcp/0.1 (+https://github.com/gaganbiswas/edikit-mcp)"

DATASET_ID = "f23655c3-6e23-4103-a511-a80d998adb90"
EDINBURGH_HSCP = "S37000012"

CACHE_TTL_SECONDS = 24 * 60 * 60
PAGE_SIZE = 500

ATTRIBUTION = (
    "Contains public sector information from Public Health Scotland, "
    "licensed under the Open Government Licence v3.0. "
    "Postcode data from postcodes.io."
)

_MONTHS = {
    m.lower(): i
    for i, m in enumerate(
        ["January", "February", "March", "April", "May", "June", "July",
         "August", "September", "October", "November", "December"],
        start=1,
    )
}

_NAME_DATE = re.compile(r"(" + "|".join(_MONTHS) + r")\s+(\d{4})", re.IGNORECASE)
_POSTCODE = re.compile(r"^[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}$")

class GPDataError(Exception):
    """Raised when the GP data is missing or malformed."""

def normalise_postcode(pc: str) -> str:
    """'eh11ab' -> 'EH1 1AB'. Raises ValueError if it isn't a UK postcode."""
    compact = re.sub(r"\s+", "", pc or "").upper()
    if not _POSTCODE.match(compact) or len(compact) < 5:
        raise ValueError(f"'{pc}' doesn't look like a UK postcode (e.g. EH1 1YZ).")
    return f"{compact[:-3]} {compact[-3:]}"

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))

def snapshot_date(resource: dict[str, Any]) -> date | None:
    """Work out which quarter a resource covers.

    Prefer the month/year in its name ("GP Practices and List sizes April 2026"),
    because a re-uploaded old file would have a misleadingly new 'created' date.
    Fall back to 'created' if the name has no date.
    """
    m = _NAME_DATE.search(resource.get("name") or "")
    if m:
        return date(int(m.group(2)), _MONTHS[m.group(1).lower()], 1)
    created = resource.get("created")
    if created:
        try:
            return datetime.fromisoformat(created.replace("Z", "")).date()
        except ValueError:
            return None
    return None

def pick_latest_resource(resources: list[dict[str, Any]]) -> dict[str, Any]:
    """Choose the newest practice-level file that is queryable via the datastore."""
    candidates = []
    for r in resources:
        name = (r.get("name") or "").lower()
        if not r.get("datastore_active"):
            continue  # can't query it with datastore_search
        if "practice" not in name or "list size" not in name:
            continue  # skip other files that may live in the same dataset
        d = snapshot_date(r)
        if d is not None:
            candidates.append((d, r))
    if not candidates:
        raise GPDataError("No queryable GP practice file found in the dataset.")
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]

def format_practice(rec: dict[str, Any]) -> dict[str, Any]:
    address = ", ".join(
        str(rec[k]).strip()
        for k in ("AddressLine1", "AddressLine2", "AddressLine3", "AddressLine4")
        if rec.get(k) and str(rec[k]).strip()
    )
    list_size = rec.get("PracticeListSize")
    try:
        list_size = int(list_size) if list_size not in (None, "") else None
    except (TypeError, ValueError):
        list_size = None
    return {
        "practice_code": str(rec.get("PracticeCode", "")).strip(),
        "name": (rec.get("GPPracticeName") or "").strip(),
        "address": address,
        "postcode": (rec.get("Postcode") or "").strip().upper(),
        "phone": (rec.get("TelephoneNumber") or "").strip(),
        "registered_patients": list_size,
        "gp_cluster": (rec.get("GPCluster") or "").strip() or None,
    }


@dataclass
class _Cached:
    value: Any
    fetched_at: float

    def fresh(self, ttl: float) -> bool:
        return time.monotonic() - self.fetched_at < ttl


class GPData:
    def __init__(self, client: httpx.AsyncClient | None = None, ttl: float = CACHE_TTL_SECONDS):
        self._client = client
        self._ttl = ttl
        self._resource: _Cached | None = None
        self._practices: _Cached | None = None
        self._coords: dict[str, tuple[float, float] | None] = {}

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=20, headers={'User-Agent': USER_AGENT}
            )
        return self._client

    async def _ckan(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = await self.client.get(f"{OPENDATA_API}/{action}", params=params)
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as e:
            raise GPDataError(f"Public Health Scotland open data is unavailable: {e}") from e
        if not body.get("success"):
            raise GPDataError(f"Open data API error: {body.get('error')}")
        return body["result"]

    async def latest_resource(self) -> dict[str, Any]:
        if self._resource and self._resource.fresh(self._ttl):
            return self._resource.value
        pkg = await self._ckan("package_show", {"id": DATASET_ID})
        chosen = pick_latest_resource(pkg.get("resources", []))
        info = {
            "resource_id": chosen["id"],
            "name": chosen.get("name"),
            "snapshot": snapshot_date(chosen).isoformat(),
            "last_modified": chosen.get("last_modified") or chosen.get("created"),
        }
        # New file published -> old practice cache is stale.
        if self._resource and self._resource.value["resource_id"] != info["resource_id"]:
            self._practices = None
        self._resource = _Cached(info, time.monotonic())
        return info

    async def practices(self) -> list[dict[str, Any]]:
        if self._practices and self._practices.fresh(self._ttl):
            return self._practices.value
        res = await self.latest_resource()
        records: list[dict[str, Any]] = []
        offset = 0
        while True:
            result = await self._ckan(
                "datastore_search",
                {
                    "resource_id": res["resource_id"],
                    "filters": json.dumps({"HSCP": EDINBURGH_HSCP}),
                    "limit": PAGE_SIZE,
                    "offset": offset,
                    "sort": "GPPracticeName asc",
                },
            )
            batch = result.get("records", [])
            records.extend(batch)
            total = result.get("total", len(records))
            offset += len(batch)
            if not batch or offset >= total:
                break
        if not records:
            raise GPDataError(
                f"No practices found for HSCP {EDINBURGH_HSCP} in {res['name']}. "
                "The geography code may have changed."
            )
        formatted = [format_practice(r) for r in records]
        self._practices = _Cached(formatted, time.monotonic())
        return formatted

    async def postcode_info(self, postcode: str) -> dict[str, Any]:
        pc = normalise_postcode(postcode)
        try:
            resp = await self.client.get(f"{POSTCODES_API}/postcodes/{pc}")
        except httpx.HTTPError as e:
            raise GPDataError(f"Postcode lookup is unavailable: {e}") from e
        if resp.status_code == 404:
            raise ValueError(f"Postcode {pc} was not found. It may be mistyped or retired.")
        if resp.status_code != 200:
            raise GPDataError(f"Postcode lookup failed (HTTP {resp.status_code}).")
        r = resp.json()["result"]
        if r.get("latitude") is None:
            raise ValueError(f"Postcode {pc} has no location data.")
        return {
            "postcode": r["postcode"],
            "lat": r["latitude"],
            "lon": r["longitude"],
            "district": r.get("admin_district"),
        }

    async def coords_for(self, postcodes: list[str]) -> dict[str, tuple[float, float] | None]:
        """Bulk-geocode postcodes, caching results (including misses)."""
        missing = sorted({p for p in postcodes if p and p not in self._coords})
        for i in range(0, len(missing), 100):
            chunk = missing[i : i + 100]
            try:
                resp = await self.client.post(
                    f"{POSTCODES_API}/postcodes", json={"postcodes": chunk}
                )
                resp.raise_for_status()
                results = resp.json()["result"]
            except (httpx.HTTPError, ValueError, KeyError) as e:
                raise GPDataError(f"Postcode lookup is unavailable: {e}") from e
            for item in results:
                r = item.get("result")
                self._coords[item["query"]] = (
                    (r["latitude"], r["longitude"])
                    if r and r.get("latitude") is not None
                    else None
                )
        return {p: self._coords.get(p) for p in postcodes}

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()