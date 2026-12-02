
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from .gp import (
    ATTRIBUTION,
    NEW_PATIENTS_NOTE,
    GPData,
    haversine_km,
)

mcp = MCPServer(
    name="edi-info-mcp",
    version="0.1.0",
    instructions=(
        "Edinburgh public services. GP tools cover practices in the City of "
        "Edinburgh only, from Public Health Scotland open data. Never claim a "
        "practice is accepting new patients: the data doesn't say."
    ),
)
data = GPData()