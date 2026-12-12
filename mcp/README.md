# @sieralabsbaserate/mcp

Stdio MCP server exposing the verified public Base Rate API endpoints as tools. It uses the `@sieralabsbaserate/sdk` client and runs from the compiled repository workspace.

## Build

From the repository root:

```bash
npm install
npm run build
```

## Run

```bash
node mcp/dist/index.js
```

Optional environment variables:

- `BASERATE_BASE_URL` — defaults to `https://baserate.sieralabs.com`
- `BASERATE_API_KEY` — optional metered Base Rate API key

## MCP client configuration

Use an absolute path for this repository checkout:

```json
{
  "mcpServers": {
    "baserate": {
      "command": "node",
      "args": ["/absolute/path/to/baserate/mcp/dist/index.js"],
      "env": {
        "BASERATE_BASE_URL": "https://baserate.sieralabs.com"
      }
    }
  }
}
```

If you have a metered key, add `"BASERATE_API_KEY": "br_live_YOUR_KEY"` to `env`. Do not commit real keys.

## Tools

| Tool | Wrapped endpoint |
| --- | --- |
| `baserate_health` | `GET /api/health` |
| `baserate_featured` | `GET /api/featured` |
| `baserate_score` | `GET /api/score` |
| `baserate_pool` | `GET /api/pool` |
| `baserate_ask` | `GET /api/ask` |
| `baserate_actions_json` | `GET /actions.json` |
| `baserate_blink_metadata` | `GET /api/blink` |
| `baserate_post_blink` | `POST /api/blink` |

`baserate_post_blink` is read-only: the Base Rate Blink response is a no-signature Actions response and does not ask the wallet to send a transaction.
