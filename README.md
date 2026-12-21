# Jane's Home Assistant apps

Home Assistant app repository for services running on HA Green. Add `https://github.com/JaneJeon/homeassistant-apps` in **Settings → Apps → Install app → ⋮ → Repositories**.

| App                       | Purpose                                        | Endpoint                         |
| ------------------------- | ---------------------------------------------- | -------------------------------- |
| Grafana (Fixed)           | Grafana service                                | —                                |
| Grafana Image Renderer    | Rendering service for Grafana                  | —                                |
| VictoriaMetrics           | Metrics with native snapshot backups           | `http://homeassistant:8428`      |
| VictoriaLogs              | Logs with native snapshot backups              | `http://homeassistant:9428`      |
| WittCam                   | Daylight camera archive and time-lapse exports | Internal only                    |
| VictoriaMetrics Agent     | Scrapes and forwards metrics to another server | Internal only, on app port 8429  |
| App Disk I/O              | Per-container storage I/O history              | Sends to VictoriaMetrics         |
| Xfinity Gateway Telemetry | Probes, speed tests, gateway metrics           | `/metrics` on app port 19090     |
| MikroTik Telemetry        | Router, WAN and Wi-Fi metrics                  | `/metrics` on app port 19100     |
| Grafana MCP               | Grafana tools                                  | `http://homeassistant:18080/mcp` |
| VictoriaMetrics MCP       | Metrics queries                                | `http://homeassistant:18081/mcp` |
| VictoriaLogs MCP          | Log queries                                    | `http://homeassistant:18082/mcp` |
| Paperless-ngx MCP         | Document retrieval                             | `http://homeassistant:18083/mcp` |

The Home Assistant MCP server is no longer packaged here. The Green runs upstream's own app, Home Assistant MCP Server from `https://github.com/homeassistant-ai/ha-mcp`. Its URL ends in a generated secret path that the app prints in its log, so it is not written in this repository.

Each MCP is a separate app and container. The four endpoints use Streamable HTTP. Their Home Assistant app Options hold backend addresses and credentials; desktop client configurations contain only the MCP URL. See each app's `DOCS.md` for its options and pinned upstream version. The Paperless-ngx MCP app exposes only retrieval tools.

## Desktop clients

Use the **same URL** for a given MCP in both clients. Codex supports Streamable HTTP directly:

```toml
[mcp_servers.grafana]
url = "http://homeassistant:18080/mcp"
```

Claude Desktop reaches that URL from this computer through a local transport bridge:

```json
{
  "mcpServers": {
    "grafana": {
      "command": "uvx",
      "args": [
        "fastmcp-remote@4.0.7",
        "http://homeassistant:18080/mcp",
        "--auth",
        "none",
        "--silent"
      ]
    }
  }
}
```

Repeat with the other URLs in the table. The bridge forwards MCP traffic; Grafana and its credentials stay on HA Green. Claude's account-level remote connector connects from Anthropic's cloud and cannot reach these private addresses.

## Access boundary

The MCP listeners have no separate caller token. Any device that can reach their ports on the home LAN or tailnet can use the exposed tools with the app's backend permissions. Keep these ports off the public internet. Store the Grafana service account token and Paperless API token only in their respective MCP apps' password options.

## Releasing changes

The existing GitHub Actions workflows lint each app and build changed app directories for `aarch64` and `amd64`. Pull requests build without publishing; a push to `main` publishes versioned images to GHCR. Keep each app's `config.yaml` version aligned with its published image tag.
