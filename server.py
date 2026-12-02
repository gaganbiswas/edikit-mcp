
from typing import Any
import logging

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

import bins
from gp import (
    ATTRIBUTION,
    GPData,
    haversine_km,
)
from errors import InvalidInput

mcp = MCPServer(
    name="edikit-mcp",
    version="0.1.0",
    instructions=(
        "Edinburgh public services. GP tools cover practices in the City of "
        "Edinburgh only, from Public Health Scotland open data."
    ),
)

MAX_RESULTS = 20
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)

data = GPData()
bin_data = bins.BinData()
logging.getLogger("httpx").setLevel(logging.WARNING)

@mcp.tool(annotations=READ_ONLY)
async def get_gp_dataset_info() -> dict[str, Any]:
    """Show which Public Health Scotland GP data file is in use and how current it is.

    The file is found automatically: the newest quarterly snapshot in the
    dataset is selected, so this never needs a code change when a new one is published.
    """
    res = await data.latest_resource()
    practices = await data.practices()
    return {
        "dataset": "GP Practice Contact Details and List Sizes (Public Health Scotland)",
        "file_name": res["name"],
        "resource_id": res["resource_id"],
        "snapshot_month": res["snapshot"],
        "last_modified": res["last_modified"],
        "area": "City of Edinburgh (Edinburgh Health and Social Care Partnership)",
        "practice_count": len(practices),
        "attribution": ATTRIBUTION,
    }

@mcp.tool(annotations=READ_ONLY)
async def find_nearest_gp(postcode: str, limit: int = 5) -> dict[str, Any]:
    """Find the GP practices in Edinburgh closest to a postcode.
 
    Args:
        postcode: A UK postcode, e.g. "EH1 1YZ". Spaces and case don't matter.
        limit: How many practices to return (1-20). Default 5.
 
    Distances are straight-line ("as the crow flies"), not walking distance.
    """
    limit = max(1, min(limit, MAX_RESULTS))
    origin = await data.postcode_info(postcode)
    practices = await data.practices()
    coords = await data.coords_for([p["postcode"] for p in practices])
 
    ranked = []
    for p in practices:
        c = coords.get(p["postcode"])
        if c is None:
            continue
        km = haversine_km(origin["lat"], origin["lon"], c[0], c[1])
        ranked.append({**p, "distance_km": round(km, 2)})
    ranked.sort(key=lambda p: p["distance_km"])
 
    result: dict[str, Any] = {
        "from_postcode": origin["postcode"],
        "practices": ranked[:limit],
        "attribution": ATTRIBUTION,
    }
    if origin["district"] != "City of Edinburgh":
        result["warning"] = (
            f"{origin['postcode']} is in {origin['district'] or 'an unknown area'}, "
            "not the City of Edinburgh. Only Edinburgh practices are included."
        )
    return result
 
 
@mcp.tool(annotations=READ_ONLY)
async def search_gp_practices(name: str, limit: int = 10) -> dict[str, Any]:
    """Search Edinburgh GP practices by name or address text.
 
    Args:
        name: Words to look for, e.g. "Leith" or "Bruntsfield Medical".
        limit: Maximum results (1-20). Default 10.
    """
    limit = max(1, min(limit, MAX_RESULTS))
    words = [w for w in name.lower().split() if w]
    if not words:
        raise ValueError("Give at least one word to search for.")
    practices = await data.practices()
    matches = [
        p for p in practices
        if all(w in f"{p['name']} {p['address']} {p['postcode']}".lower() for w in words)
    ]
    return {
        "query": name,
        "total_matches": len(matches),
        "practices": matches[:limit],
        "attribution": ATTRIBUTION,
    }
 
 
@mcp.tool(annotations=READ_ONLY)
async def get_gp_practice(practice_code: str) -> dict[str, Any]:
    """Get full details for one Edinburgh GP practice by its 5-digit practice code.
 
    Args:
        practice_code: The practice code, e.g. "70014" (from another tool's results).
    """
    code = practice_code.strip()
    practices = await data.practices()
    for p in practices:
        if p["practice_code"] == code:
            return {"practice": p, "attribution": ATTRIBUTION}
    raise ValueError(
        f"No Edinburgh practice with code {code}. Use search_gp_practices to find the code."
    )

@mcp.tool(annotations=READ_ONLY)
async def get_bin_collection_days(street: str, house_number: int | None = None) -> dict[str, Any]:
    """Find which bin calendar and food waste day apply to an Edinburgh street.

    Args:
        street: Street name, e.g. "Sinclair Place" or "Lanark Road". "Rd"/"Road" both work.
        house_number: The house number. Needed for long streets that are split
            by number range; leave empty if unknown.

    Returns the kerbside calendar code and its PDF link, and the food waste day.
    If many streets match, returns a list of names to choose from instead.
    """
    links = await bin_data.record_links()
    matches = bins.match_streets(links, street)
    if not matches:
        raise InvalidInput(
            f"No Edinburgh street matching '{street}' was found. Check the spelling, "
            "or try just the main word (e.g. 'Sinclair')."
        )
    groups = bins.group_by_street(matches, street)
    if len(groups) > bins.MAX_STREET_CHOICES:
        names = sorted(bins.street_label(g[0]) for g in groups.values())
        return {
            "status": "choose_street",
            "message": f"{len(names)} streets match '{street}'. Ask which one, then search again with the full name.",
            "streets": names[:40],
        }
    matches = next(iter(groups.values()))

    # Use the house number on the URL slug first, to avoid fetching pages
    # for number ranges that clearly don't apply.
    if house_number is not None:
        matches = [m for m in matches if bins.house_number_matches(m.label, house_number) is not False]
    if len(matches) > bins.MAX_RECORD_FETCHES:
        # Too many pages to fetch politely in one go: return every record's link
        # and number range instead, so the user can open the right one.
        return {
            "status": "all_records",
            "message": (
                f"'{street}' has {len(matches)} records, split by house number. Each link "
                "shows the calendar for that part of the street. Give a house number to get "
                "the details directly."
            ),
            "records": [{"street": m.label, "url": m.url} for m in matches],
            "attribution": bins.ATTRIBUTION,
        }

    results, skipped, other_dirs = [], 0, set()
    for link in matches:
        record = await bin_data.record(link)
        info = bins.classify(record)
        if info is None:
            other_dirs.add(record["directory"] or "unknown")  # not a bin record
            continue
        if house_number is not None:
            covered = bins.house_number_matches(info["street"], house_number)
            if covered is False:
                skipped += 1
                continue
        results.append(info)

    if not results:
        msg = f"No bin collection records found for '{street}'"
        if skipped:
            msg += f" covering number {house_number}; check the house number"
        if other_dirs:
            msg += f". Matching pages were only in: {', '.join(sorted(other_dirs))}"
        raise InvalidInput(msg + ". The street may use communal bins; see edinburgh.gov.uk/bins-recycling.")

    kerbside = [r for r in results if r["type"] == "kerbside"]
    food = [r for r in results if r["type"] == "food_waste"]
    other = [r for r in results if r["type"] == "other_bin_service"]
    out: dict[str, Any] = {"kerbside": kerbside, "food_waste": food, "note": bins.COMMUNAL_NOTE,
                           "attribution": bins.ATTRIBUTION}
    if other:
        out["other_bin_services"] = other
    if house_number is None and len({r["street"] for r in kerbside}) > 1:
        out["split_by_house_number"] = "Different house numbers on this street use different calendars; all are listed. The street field shows which numbers each one covers."
    if kerbside:
        out["dates"] = "Exact collection dates are in the calendar PDF linked for each calendar code."
    return out

def main() -> None:
    mcp.run()
 
if __name__ == "__main__":
    main()