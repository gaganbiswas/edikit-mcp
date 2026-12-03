
from typing import Any
import logging

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from mcp.server.mcpserver.exceptions import ToolError

from bins import get_records
from gp import (
    ATTRIBUTION,
    GPData,
    haversine_km,
)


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

BINS_ATTR = "Source: The City of Edinburgh Council website (edinburgh.gov.uk)."

data = GPData()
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
async def get_kerbside_bin_collection_day(street_name: str) -> dict[str, Any]:
    """Find which bin calendar applies to an Edinburgh street.

    Args:
        street_name: Street name, e.g. "Sinclair Place" or "Lanark Road".

    Returns the kerbside calendar PDF link.
    If many streets match, returns a list of names to choose from instead.
    """
    q = street_name.strip().lower()
    if not q:
        raise ToolError("Give a street name.")

    if len(q) < 3:
        raise ToolError('Give at least the first three letters of the street')

    result = await get_records(q)

    if result is None:
        raise ToolError(
            f"No Edinburgh street matching '{street_name}' was found. "
            "Check the spelling, or try just the main word (e.g. 'Sinclair')."
        )
    if isinstance(result, list):
        return {
            "status": "choose_street",
            "message": f"{len(result)} streets match '{street_name}'. Ask which one, then search again with the full name.",
            "streets": result,
            "attribution": BINS_ATTR
        }
    return {"status": "found", "attribution": BINS_ATTR, **result}

def main() -> None:
    mcp.run()
 
if __name__ == "__main__":
    main()