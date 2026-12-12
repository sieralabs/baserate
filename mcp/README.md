# @sieralabsbaserate/mcp

Stdio MCP server exposing the verified public Base Rate API endpoints as tools. Published on npm and powered by `@sieralabsbaserate/sdk`.

## Run published package

```bash
npx -y @sieralabsbaserate/mcp
```

## Build from source

From the repository root:

```bash
npm install
npm run build
node mcp/dist/index.js
```

## MCP client configuration

```json
{
  "mcpServers": {
    "baserate": {
      "command": "npx",
      "args": ["-y", "@sieralabsbaserate/mcp"],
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
