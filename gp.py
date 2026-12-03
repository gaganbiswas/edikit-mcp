import json
import re
import time
from datetime import date, datetime
from typing import Any

import httpx
from geographiclib.geodesic import Geodesic
from mcp.server.mcpserver.exceptions import ToolError

OPENDATA_API = "https://www.opendata.nhs.scot/api/3/action"
POSTCODES_API = "https://api.postcodes.io"
USER_AGENT = "edikit-mcp/0.1 (+https://github.com/gaganbiswas/edikit-mcp)"

DATASET_ID = "f23655c3-6e23-4103-a511-a80d998adb90"
EDINBURGH_HSCP = "S37000012"
CACHE_TTL = 24 * 60 * 60

ATTRIBUTION = (
    "Contains public sector information from Public Health Scotland, licensed under the Open Government Licence v3.0. Postcode data from postcodes.io."
)

MONTH_YEAR_RE = re.compile(r"[A-Za-z]+ \d{4}")

client = httpx.AsyncClient(timeout=20, headers={"User-Agent": USER_AGENT})
cache: tuple[float, dict[str, Any], list[dict[str, Any]]] | None = None
coords: dict[str, tuple[float, float] | None] = {}


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return Geodesic.WGS84.Inverse(lat1, lon1, lat2, lon2)["s12"] / 1000


def snapshot_date(resource: dict[str, Any]) -> date | None:
    """Which quarter a resource covers: the month/year in its name, else its 'created' date."""
    for m in MONTH_YEAR_RE.finditer(resource.get("name") or ""):
        try:
            return datetime.strptime(m.group(0), "%B %Y").date()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(resource["created"].replace("Z", "")).date()
    except (KeyError, AttributeError, ValueError):
        return None


def pick_latest_resource(resources: list[dict[str, Any]]) -> dict[str, Any]:
    """Choose the newest practice-level file that is queryable via the datastore."""
    candidates = []
    for r in resources:
        name = (r.get("name") or "").lower()
        d = snapshot_date(r)
        if r.get("datastore_active") and "practice" in name and "list size" in name and d:
            candidates.append((d, r))
    if not candidates:
        raise ToolError("No queryable GP practice file found in the dataset.")
    return max(candidates, key=lambda c: c[0])[1]


def format_practice(rec: dict[str, Any]) -> dict[str, Any]:
    s = lambda k: str(rec.get(k) or "").strip()
    size = s("PracticeListSize")
    return {
        "practice_code": s("PracticeCode"),
        "name": s("GPPracticeName"),
        "address": ", ".join(filter(None, (s(f"AddressLine{i}") for i in range(1, 5)))),
        "postcode": s("Postcode").upper(),
        "phone": s("TelephoneNumber"),
        "registered_patients": int(size) if size.isdigit() else None,
        "gp_cluster": s("GPCluster") or None,
    }


async def _ckan(action: str, params: dict[str, Any]) -> dict[str, Any]:
    try:
        resp = await client.get(f"{OPENDATA_API}/{action}", params=params)
        resp.raise_for_status()
        body = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        raise ToolError(f"Public Health Scotland open data is unavailable: {e}") from e
    if not body.get("success"):
        raise ToolError(f"Open data API error: {body.get('error')}")
    return body["result"]


async def _load() -> tuple[float, dict[str, Any], list[dict[str, Any]]]:
    """Fetch the newest file and its Edinburgh practices, cached for a day."""
    global cache
    if cache and time.monotonic() - cache[0] < CACHE_TTL:
        return cache
    pkg = await _ckan("package_show", {"id": DATASET_ID})
    chosen = pick_latest_resource(pkg.get("resources", []))
    info = {
        "resource_id": chosen["id"],
        "name": chosen.get("name"),
        "snapshot": snapshot_date(chosen).isoformat(),
        "last_modified": chosen.get("last_modified") or chosen.get("created"),
    }

    result = await _ckan("datastore_search", {
        "resource_id": info["resource_id"],
        "filters": json.dumps({"HSCP": EDINBURGH_HSCP}),
        "limit": 1000,
        "sort": "GPPracticeName asc",
    })
    records = result.get("records", [])
    if not records:
        raise ToolError(
            f"No practices found for HSCP {EDINBURGH_HSCP} in {info['name']}. "
            "The geography code may have changed."
        )
    cache = (time.monotonic(), info, [format_practice(r) for r in records])
    return cache


async def latest_resource() -> dict[str, Any]:
    return (await _load())[1]


async def practices() -> list[dict[str, Any]]:
    return (await _load())[2]


async def postcode_info(postcode: str) -> dict[str, Any]:
    pc = re.sub(r"\s+", "", postcode or "").upper()
    if not pc.isalnum():
        raise ValueError(f"'{postcode}' doesn't look like a UK postcode (e.g. EH1 1YZ).")
    try:
        resp = await client.get(f"{POSTCODES_API}/postcodes/{pc}")
    except httpx.HTTPError as e:
        raise ToolError(f"Postcode lookup is unavailable: {e}") from e
    if resp.status_code == 404:
        raise ValueError(f"Postcode {postcode} was not found. It may be mistyped or retired.")
    if resp.status_code != 200:
        raise ToolError(f"Postcode lookup failed (HTTP {resp.status_code}).")
    r = resp.json()["result"]
    if r.get("latitude") is None:
        raise ValueError(f"Postcode {r['postcode']} has no location data.")
    return {
        "postcode": r["postcode"],
        "lat": r["latitude"],
        "lon": r["longitude"],
        "district": r.get("admin_district"),
    }


async def coords_for(postcodes: list[str]) -> dict[str, tuple[float, float] | None]:
    """Bulk-geocode postcodes, caching results (including misses)."""
    missing = sorted({p for p in postcodes if p and p not in coords})
    for i in range(0, len(missing), 100):
        try:
            resp = await client.post(f"{POSTCODES_API}/postcodes", json={"postcodes": missing[i : i + 100]})
            resp.raise_for_status()
            results = resp.json()["result"]
        except (httpx.HTTPError, ValueError, KeyError) as e:
            raise ToolError(f"Postcode lookup is unavailable: {e}") from e
        for item in results:
            r = item.get("result")
            coords[item["query"]] = (r["latitude"], r["longitude"]) if r and r.get("latitude") is not None else None
    return {p: coords.get(p) for p in postcodes}
