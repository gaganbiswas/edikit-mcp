# edikit-mcp

An MCP server for Edinburgh public services. It lets an AI assistant look up GP practices and bin collection calendars for the City of Edinburgh.

## Tools

| Tool                              | What it does                                                                                             |
| --------------------------------- | -------------------------------------------------------------------------------------------------------- |
| `find_nearest_gp`                 | Closest Edinburgh GP practices to a postcode (straight-line distance)                                    |
| `search_gp_practices`             | Search practices by name, address or postcode                                                            |
| `get_gp_practice`                 | Full details for one practice                                                                            |
| `get_gp_dataset_info`             | Which Public Health Scotland data file is in use and how current it is                                   |
| `get_kerbside_bin_collection_day` | The kerbside bin calendar PDF for a street. If several streets match, returns their names to choose from |

All tools are read-only.

## Data sources

- **GP practices:** [Public Health Scotland open data](https://www.opendata.nhs.scot/dataset/gp-practice-contact-details-and-list-sizes), filtered to the Edinburgh Health and Social Care Partnership. The newest quarterly file is picked automatically and cached for 24 hours.
- **Postcodes:** [postcodes.io](https://postcodes.io).
- **Bin collections:** the [City of Edinburgh Council bin collection A–Z](https://www.edinburgh.gov.uk/directory/10251/a-to-z/). Street lists are cached for 7 days, and requests are spaced 1 second apart.

Contains public sector information licensed under the [Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/).

## Setup

Requires Python 3.13+ and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/gaganbiswas/edikit-mcp.git
cd edikit-mcp
uv sync
```

### Claude Code

```sh
claude mcp add edikit -- uv --directory /path/to/edikit-mcp run server.py
```

### Claude Desktop

Add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "edikit": {
      "command": "uv",
      "args": ["--directory", "/path/to/edikit-mcp", "run", "server.py"]
    }
  }
}
```

### Testing with MCP Inspector

```sh
uv run mcp dev server.py
```

## Limitations

- Only covers the City of Edinburgh council area.
- GP distances are straight-line, not walking or travel distance.
- Bin results give the calendar PDF, not specific dates. Streets with communal bins or bin hubs may not be listed.
- Bin data is scraped from the council website, so it can break if the page layout changes.
