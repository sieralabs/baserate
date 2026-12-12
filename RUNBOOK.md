# Runbook

2026-12-12 11:43 WIB — [sdk-mcp] — verified live public API endpoints health, featured, score/pool, ask, actions.json, and blink — all documented endpoints responded live; authenticated billing/key/Solana relay endpoints excluded
2026-12-12 11:43 WIB — [sdk-mcp] — implemented TypeScript SDK and stdio MCP server — initial build and mock-HTTP SDK tests passed
2026-12-12 11:43 WIB — [sdk-mcp] — ran MCP stdio e2e against live API — baserate_health returned ok=true with registry_pools=731776 and cohort_pools=114981
2026-12-12 11:55 WIB — [sdk-mcp] — split SDK and MCP review scope into separate stacked PRs — SDK diff reduced to sdk/, workspace metadata, and README SDK section
2026-12-12 11:55 WIB — [sdk-mcp] — fixed four Devin Review SDK findings — fetch receiver, metered API-key scoping, required Blink mint, and custom baseUrl path handling; 13/13 SDK tests passed
2026-12-12 11:58 WIB — [sdk-mcp] — reran MCP stdio e2e after SDK review fixes — 8 tools listed and baserate_health returned ok=true with registry_pools=732231 and cohort_pools=114981
2026-12-12 12:04 WIB — [sdk-mcp] — fixed MCP bin linking on clean installs — committed executable shim, clean npm install linked baserate-mcp, build passed, and bin listed 8 tools
2026-12-12 12:28 WIB — [sdk-mcp] — fixed first CodeRabbit SDK review round — nullable response types and redirect credential handling fixed; 15/15 SDK tests passed
2026-12-12 12:40 WIB — [sdk-mcp] — fixed second CodeRabbit SDK security finding — metered API keys now require HTTPS base URLs; 16/16 SDK tests passed
2026-12-12 13:16 WIB — [sdk-mcp] — rebased the MCP PR onto the current SDK branch after CodeRabbit reviewed a stale stacked head — MCP head now includes the HTTPS and redirect protections; review thread resolved
2026-12-12 13:26 WIB — [sdk-mcp] — fixed the CodeRabbit deployment URL architecture finding and restacked MCP — query and fragment delimiters, including empty suffixes, are rejected; 17/17 SDK tests passed
2026-12-12 13:28 WIB — [sdk-mcp] — reran final MCP stdio e2e after review fixes — 8 tools listed and baserate_health returned ok=true with registry_pools=734655 and cohort_pools=114981

## CodeRabbit findings

- PR #11, `sdk/src/index.ts:54-55` — Pool `name` and `symbol` can be explicit null but were typed only as optional strings — real bug — typed both as `string | null` and added a compile-time nullable payload regression test.
- PR #11, `sdk/src/index.ts:157-160` — Health heldout metric fields can be explicit null but were typed only as optional numbers — real bug — typed all four as `number | null` and added a compile-time nullable payload regression test.
- PR #11, `sdk/src/index.ts` architecture review — Metered requests could forward `x-api-key` through a cross-origin redirect — real bug — metered requests now use `redirect: "error"`, the behavior is documented, and a regression test checks the redirect mode.
- PR #11, `sdk/src/index.ts:275` — A configured HTTP base URL could send a metered API key in cleartext on the initial request — real security bug — non-empty API keys now require an HTTPS base URL, with documentation and a regression test.
- PR #12, initial MCP review — no actionable comments were generated in the first completed review — no fix required.
- PR #12, `RUNBOOK.md:18` — the runbook claimed HTTPS protection while the pre-rebase MCP head did not include the lower SDK fix — real stale-stack bug — cascading rebase applied so the current MCP head includes commit `9beecac` HTTPS enforcement; thread resolved.
- PR #11, `sdk/src/index.ts` architecture review — a custom HTTPS deployment URL with a query or fragment could resolve metered requests outside the configured path prefix — real security bug — query and fragment delimiters, including empty suffixes, are rejected before URL normalization; regression tests cover the empty and non-empty forms.
