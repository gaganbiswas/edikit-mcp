from mcp.server.mcpserver.exceptions import ToolError


class InvalidInput(ToolError, ValueError):
    """The user's input was wrong (bad postcode, unknown street...)."""


class UpstreamError(ToolError, RuntimeError):
    """A data source (NHS, council site, postcodes.io...) failed or changed."""