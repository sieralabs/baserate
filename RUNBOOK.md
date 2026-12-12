# Runbook

2026-12-12 11:43 WIB — [sdk-mcp] — verified live public API endpoints health, featured, score/pool, ask, actions.json, and blink — all documented endpoints responded live; authenticated billing/key/Solana relay endpoints excluded
2026-12-12 11:43 WIB — [sdk-mcp] — implemented TypeScript SDK and stdio MCP server — initial build and mock-HTTP SDK tests passed
2026-12-12 11:43 WIB — [sdk-mcp] — ran MCP stdio e2e against live API — baserate_health returned ok=true with registry_pools=731776 and cohort_pools=114981
2026-12-12 11:55 WIB — [sdk-mcp] — split SDK and MCP review scope into separate stacked PRs — SDK diff reduced to sdk/, workspace metadata, and README SDK section
2026-12-12 11:55 WIB — [sdk-mcp] — fixed four Devin Review SDK findings — fetch receiver, metered API-key scoping, required Blink mint, and custom baseUrl path handling; 13/13 SDK tests passed
2026-12-12 11:58 WIB — [sdk-mcp] — reran MCP stdio e2e after SDK review fixes — 8 tools listed and baserate_health returned ok=true with registry_pools=732231 and cohort_pools=114981
2026-12-12 12:04 WIB — [sdk-mcp] — fixed MCP bin linking on clean installs — committed executable shim, clean npm install linked baserate-mcp, build passed, and bin listed 8 tools

## CodeRabbit findings

No CodeRabbit findings completed yet.
