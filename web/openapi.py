"""OpenAPI 3.0.3 JSON spec and Swagger UI HTML for the Base Rate web API."""

OPENAPI_SPEC = {
    "openapi": "3.0.3",
    "info": {
        "title": "Base Rate API",
        "version": "0.1.0",
        "description": (
            "Empirical survival oracle for Solana tokens. Matches any pool at its current or "
            "requested age against the 500 closest historical same-launchpad births (without "
            "survivorship bias), returning dead@24h, dead@7d, and 2x odds with Wilson 95% "
            "intervals, CoinGecko live enrichment, Solana Actions/Blinks, deterministic cohort "
            "SQL answers, Ed25519 SIWS API keys, and Mainnet SPL USDC billing."
        ),
        "contact": {
            "name": "SIERA Labs",
            "email": "hello@sieralabs.com",
            "url": "https://github.com/sieralabs/baserate",
        },
        "license": {
            "name": "MIT",
            "url": "https://github.com/sieralabs/baserate/blob/main/LICENSE",
        },
    },
    "servers": [
        {"url": "https://baserate.sieralabs.com", "description": "Production host"},
        {"url": "/", "description": "Current origin"},
    ],
    "tags": [
        {"name": "Health & Docs", "description": "Service liveness, dataset stats, and OpenAPI docs"},
        {"name": "Survival Scoring & Cohort SQL", "description": "Lookalike v1 scoring, featured cards, and cohort Q&A"},
        {"name": "Solana Actions & Blinks", "description": "Read-only Solana Blink card endpoints and actions.json"},
        {"name": "Auth, Keys & USDC Billing", "description": "Solflare Ed25519 SIWS auth, API keys, and Mainnet USDC upgrades"},
    ],
    "components": {
        "securitySchemes": {
            "ApiKeyHeader": {
                "type": "apiKey",
                "in": "header",
                "name": "X-API-Key",
                "description": "Metered Base Rate API key (`br_live_...`). Optional for public rate-limited reads.",
            },
            "BearerApiKey": {
                "type": "http",
                "scheme": "bearer",
                "description": "Bearer `br_live_...` API key or `br_sess_...` dashboard session token.",
            },
            "SessionTokenHeader": {
                "type": "apiKey",
                "in": "header",
                "name": "X-Session-Token",
                "description": "SIWS session token (`br_sess_...`) returned by POST /api/auth/verify.",
            },
        },
    },
    "paths": {
        "/api/health": {
            "get": {
                "tags": ["Health & Docs"],
                "summary": "Liveness, dataset scale, and held-out benchmark telemetry",
                "responses": {
                    "200": {"description": "Registry counts, cohort counts, and held-out Brier score"},
                },
            },
        },
        "/health": {
            "get": {
                "tags": ["Health & Docs"],
                "summary": "Liveness alias for /api/health",
                "responses": {
                    "200": {"description": "Registry counts, cohort counts, and held-out Brier score"},
                },
            },
        },
        "/api/featured": {
            "get": {
                "tags": ["Survival Scoring & Cohort SQL"],
                "summary": "Get live featured Solana pools scored at current age",
                "security": [{}, {"ApiKeyHeader": []}, {"BearerApiKey": []}],
                "responses": {
                    "200": {"description": "Featured pool cards with `stale` flag"},
                    "401": {"description": "Invalid or revoked API key"},
                    "429": {"description": "Rate limit or daily quota reached"},
                },
            },
        },
        "/api/score": {
            "get": {
                "tags": ["Survival Scoring & Cohort SQL"],
                "summary": "Score a Solana DEX pool at current age or optional historical age",
                "security": [{}, {"ApiKeyHeader": []}, {"BearerApiKey": []}],
                "parameters": [
                    {
                        "name": "address",
                        "in": "query",
                        "required": True,
                        "schema": {"type": "string"},
                        "description": "Solana DEX pool Base58 address",
                    },
                    {
                        "name": "age",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "number", "minimum": 0},
                        "description": "Optional pool age in hours (>= 0)",
                    },
                    {
                        "name": "fresh",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string", "enum": ["0", "1", "true", "false"]},
                        "description": "Request fresh card build (respecting cache and upstream limits)",
                    },
                ],
                "responses": {
                    "200": {"description": "Full lookalike survival card, Wilson 95% intervals, and neighbor cohort paths"},
                    "400": {"description": "Invalid address or bad `age` parameter"},
                    "429": {"description": "Rate limit or daily quota reached"},
                },
            },
        },
        "/api/pool": {
            "get": {
                "tags": ["Survival Scoring & Cohort SQL"],
                "summary": "Alias of /api/score with identical parameters and payload",
                "security": [{}, {"ApiKeyHeader": []}, {"BearerApiKey": []}],
                "parameters": [
                    {
                        "name": "address",
                        "in": "query",
                        "required": True,
                        "schema": {"type": "string"},
                    },
                    {
                        "name": "age",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "number", "minimum": 0},
                    },
                    {
                        "name": "fresh",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string"},
                    },
                ],
                "responses": {
                    "200": {"description": "Pool score card payload"},
                    "400": {"description": "Invalid address or age"},
                },
            },
        },
        "/api/ask": {
            "get": {
                "tags": ["Survival Scoring & Cohort SQL"],
                "summary": "Ask a supported plain-English cohort question and inspect the deterministic SQL",
                "security": [{}, {"ApiKeyHeader": []}, {"BearerApiKey": []}],
                "parameters": [
                    {
                        "name": "q",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string"},
                        "example": "compare launchpads by worst dead@7d",
                        "description": "Plain-English cohort question (alias: `question`)",
                    },
                    {
                        "name": "question",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string"},
                    },
                ],
                "responses": {
                    "200": {"description": "Grounded cohort answer, rows, and exact read-only SQL"},
                    "400": {"description": "Unsupported question pattern (returns `docs/ask.md` reference)"},
                },
            },
        },
        "/actions.json": {
            "get": {
                "tags": ["Solana Actions & Blinks"],
                "summary": "Solana Actions routing rules for /blink and /api/blink",
                "responses": {
                    "200": {"description": "Actions mapping rules JSON"},
                },
            },
        },
        "/api/blink": {
            "get": {
                "tags": ["Solana Actions & Blinks"],
                "summary": "Solana Action metadata (generic or pre-scored for ?mint=)",
                "parameters": [
                    {
                        "name": "mint",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string"},
                        "description": "Optional Solana token mint address",
                    },
                ],
                "responses": {
                    "200": {"description": "Solana Actions v2.4 metadata"},
                    "400": {"description": "Malformed mint"},
                    "404": {"description": "Mint not found in registry"},
                },
            },
            "post": {
                "tags": ["Solana Actions & Blinks"],
                "summary": "Execute read-only Blink action returning cohort odds for a mint",
                "parameters": [
                    {
                        "name": "mint",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string"},
                    },
                ],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["account"],
                                "properties": {
                                    "account": {"type": "string", "description": "Solana account Base58 address"},
                                    "data": {
                                        "type": "object",
                                        "properties": {
                                            "mint": {"type": "string"},
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
                "responses": {
                    "200": {"description": "Read-only Action completed/message response"},
                    "400": {"description": "Invalid account or mint"},
                    "404": {"description": "Mint not in registry"},
                    "409": {"description": "Cohort cannot score pool yet"},
                },
            },
        },
        "/api/auth/challenge": {
            "post": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "Issue an Ed25519 Sign-In With Solana (Solflare) challenge",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["wallet"],
                                "properties": {
                                    "wallet": {"type": "string"},
                                },
                            },
                        },
                    },
                },
                "responses": {
                    "200": {"description": "SIWS challenge nonce, message, and expiry"},
                    "400": {"description": "Invalid wallet address"},
                },
            },
        },
        "/api/auth/verify": {
            "post": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "Verify wallet signature and issue br_sess_ session token",
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["wallet", "nonce", "signature"],
                                "properties": {
                                    "wallet": {"type": "string"},
                                    "nonce": {"type": "string"},
                                    "signature": {"type": "string"},
                                },
                            },
                        },
                    },
                },
                "responses": {
                    "200": {"description": "Verified session token and wallet"},
                    "401": {"description": "Invalid signature or expired nonce"},
                },
            },
        },
        "/api/auth/session": {
            "get": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "Check active SIWS dashboard session",
                "security": [{"SessionTokenHeader": []}, {"BearerApiKey": []}],
                "responses": {
                    "200": {"description": "Authenticated wallet"},
                    "401": {"description": "Session missing or expired"},
                },
            },
            "delete": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "Revoke active dashboard session token",
                "security": [{"SessionTokenHeader": []}, {"BearerApiKey": []}],
                "responses": {
                    "200": {"description": "Session revoked"},
                },
            },
        },
        "/api/keys": {
            "get": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "List wallet API keys or inspect one X-API-Key",
                "security": [{"SessionTokenHeader": []}, {"ApiKeyHeader": []}, {"BearerApiKey": []}],
                "responses": {
                    "200": {"description": "API keys & pending billing intents for wallet, or single key record"},
                    "401": {"description": "Unauthorized"},
                },
            },
            "post": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "Issue a Free Sandbox (`free`) or 14-day Pro Trial (`pro_trial`) key",
                "security": [{"SessionTokenHeader": []}, {"BearerApiKey": []}],
                "requestBody": {
                    "required": False,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "label": {"type": "string"},
                                    "tier": {"type": "string", "enum": ["free", "pro_trial"]},
                                    "recover": {"type": "boolean"},
                                },
                            },
                        },
                    },
                },
                "responses": {
                    "201": {"description": "Created `br_live_...` API key"},
                    "200": {"description": "Recovered trial key when `recover: true`"},
                    "409": {"description": "14-day Pro trial already claimed for wallet"},
                },
            },
            "delete": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "Revoke an API key by `?id=` (with session) or by `X-API-Key`",
                "security": [{"SessionTokenHeader": []}, {"ApiKeyHeader": []}, {"BearerApiKey": []}],
                "parameters": [
                    {
                        "name": "id",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string"},
                    },
                ],
                "responses": {
                    "200": {"description": "Revoked key record"},
                },
            },
        },
        "/api/keys/rotate": {
            "post": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "Rotate an active API key secret while preserving tier & quota",
                "security": [{"SessionTokenHeader": []}, {"BearerApiKey": []}],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "anyOf": [
                                    {"required": ["key_id"]},
                                    {"required": ["id"]},
                                ],
                                "properties": {
                                    "key_id": {"type": "string"},
                                    "id": {"type": "string", "description": "Alias for key_id"},
                                },
                            },
                        },
                    },
                },
                "responses": {
                    "200": {"description": "Rotated `br_live_...` secret"},
                    "404": {"description": "Key not found"},
                },
            },
        },
        "/api/solana/context": {
            "get": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "Get Mainnet USDC mint, treasury, tiers, and (when authenticated) balances & recent blockhash",
                "security": [{}, {"SessionTokenHeader": []}, {"BearerApiKey": []}],
                "parameters": [
                    {"name": "wallet", "in": "query", "required": False, "schema": {"type": "string"}},
                    {"name": "ata", "in": "query", "required": False, "schema": {"type": "string"}},
                    {"name": "fresh", "in": "query", "required": False, "schema": {"type": "string", "enum": ["0", "1"]}},
                ],
                "responses": {
                    "200": {"description": "Solana Mainnet USDC billing context"},
                },
            },
        },
        "/api/solana/send": {
            "post": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "Validate and relay a signed Mainnet USDC checkout transaction",
                "security": [{"SessionTokenHeader": []}, {"BearerApiKey": []}],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["intent_id", "tx_base64"],
                                "properties": {
                                    "intent_id": {"type": "string"},
                                    "tx_base64": {"type": "string"},
                                },
                            },
                        },
                    },
                },
                "responses": {
                    "200": {"description": "Relayed transaction signature"},
                    "400": {"description": "Invalid transaction or intent"},
                },
            },
        },
        "/api/billing/intent": {
            "post": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "Reserve a Mainnet SPL USDC checkout order intent (`pro` or `enterprise`)",
                "security": [{"SessionTokenHeader": []}, {"BearerApiKey": []}],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["tier"],
                                "properties": {
                                    "tier": {"type": "string", "enum": ["pro", "enterprise"]},
                                    "label": {"type": "string"},
                                    "client_op_id": {"type": "string"},
                                },
                            },
                        },
                    },
                },
                "responses": {
                    "201": {"description": "Created checkout intent"},
                    "200": {"description": "Recovered reservation for matching `client_op_id`"},
                    "409": {"description": "Pending payment or checkout in progress"},
                },
            },
        },
        "/api/billing/cancel": {
            "post": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "Cancel a pending billing intent or abandon a pruned transaction",
                "security": [{"SessionTokenHeader": []}, {"BearerApiKey": []}],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["intent_id"],
                                "properties": {
                                    "intent_id": {"type": "string"},
                                    "abandon_pruned": {"type": "boolean"},
                                    "tx_signature": {"type": "string"},
                                },
                            },
                        },
                    },
                },
                "responses": {
                    "200": {"description": "Cancellation / release status"},
                },
            },
        },
        "/api/billing/confirm": {
            "post": {
                "tags": ["Auth, Keys & USDC Billing"],
                "summary": "Confirm an on-chain Mainnet SPL USDC transfer and issue/upgrade API key",
                "security": [{"SessionTokenHeader": []}, {"BearerApiKey": []}],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "required": ["intent_id", "tx_signature"],
                                "properties": {
                                    "intent_id": {"type": "string"},
                                    "tx_signature": {"type": "string"},
                                    "rotate": {"type": "boolean"},
                                },
                            },
                        },
                    },
                },
                "responses": {
                    "200": {"description": "Payment verified and API key activated"},
                    "202": {"description": "Confirmation still pending on Solana RPC; retry shortly"},
                    "400": {"description": "Payment verification failed"},
                },
            },
        },
        "/api/docs": {
            "get": {
                "tags": ["Health & Docs"],
                "summary": "Interactive Swagger UI",
                "responses": {
                    "200": {"description": "HTML Swagger UI documentation explorer"},
                },
            },
        },
        "/api/docs/json": {
            "get": {
                "tags": ["Health & Docs"],
                "summary": "OpenAPI 3.0.3 JSON specification",
                "responses": {
                    "200": {"description": "Machine-readable OpenAPI JSON specification"},
                },
            },
        },
    },
}


def render_swagger_html():
    return """<!doctype html>
<html lang="en" style="background:#141416;color:#f3f5f8;color-scheme:dark">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <meta name="color-scheme" content="dark" />
    <title>Base Rate — OpenAPI / Swagger UI</title>
    <style>
      :root { color-scheme: dark; }
      html, body {
        margin: 0;
        padding: 0;
        background: #141416;
        color: #f3f5f8;
        font-family: Inter, system-ui, -apple-system, sans-serif;
      }
    </style>
    <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5.18.2/swagger-ui.css" crossorigin="anonymous" />
    <style>
      .br-sw-bar {
        position: sticky;
        top: 0;
        z-index: 20;
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 12px;
        padding: 12px 24px;
        background: rgba(20, 20, 22, 0.94);
        backdrop-filter: blur(12px);
        border-bottom: 1px solid rgba(243, 245, 248, 0.12);
      }
      .br-sw-brand {
        display: inline-flex;
        align-items: center;
        gap: 8px;
        font-weight: 700;
        font-size: 15px;
        color: #f3f5f8;
        text-decoration: none;
      }
      .br-sw-mark {
        color: #5eead4;
      }
      .br-sw-badge {
        font-size: 11px;
        font-weight: 600;
        letter-spacing: 0.06em;
        text-transform: uppercase;
        padding: 3px 9px;
        border-radius: 999px;
        color: #5eead4;
        border: 1px solid rgba(94, 234, 212, 0.35);
        background: rgba(94, 234, 212, 0.1);
      }
      .br-sw-links {
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
      }
      .br-sw-links a {
        color: #d6dae3;
        text-decoration: none;
        font-size: 13px;
        padding: 6px 12px;
        border-radius: 999px;
        border: 1px solid rgba(243, 245, 248, 0.14);
        background: rgba(255, 255, 255, 0.03);
      }
      .br-sw-links a:hover {
        color: #fff;
        border-color: rgba(94, 234, 212, 0.55);
      }
      .br-sw-links a.primary {
        color: #0c1216;
        background: #5eead4;
        border-color: #5eead4;
        font-weight: 600;
      }
      #swagger-ui {
        max-width: 1240px;
        margin: 0 auto;
        padding: 20px 24px 64px;
      }
      .swagger-ui, .swagger-ui .info .title, .swagger-ui .opblock-tag,
      .swagger-ui .opblock .opblock-summary-path,
      .swagger-ui .opblock .opblock-summary-description,
      .swagger-ui .tab li, .swagger-ui label, .swagger-ui table thead tr td,
      .swagger-ui table thead tr th, .swagger-ui .parameter__name,
      .swagger-ui .response-col_status, .swagger-ui .response-col_description,
      .swagger-ui .markdown p, .swagger-ui .markdown code {
        color: #e9edf3 !important;
      }
      .swagger-ui .info .title small {
        background: #1f2228 !important;
        color: #5eead4 !important;
      }
      .swagger-ui .scheme-container {
        background: #191a1d !important;
        border: 1px solid rgba(243, 245, 248, 0.1);
        border-radius: 14px;
        box-shadow: none !important;
      }
      .swagger-ui .opblock {
        background: #191a1d !important;
        border-color: rgba(243, 245, 248, 0.12) !important;
        border-radius: 12px !important;
      }
      .swagger-ui .opblock .opblock-section-header {
        background: #212328 !important;
      }
      .swagger-ui input, .swagger-ui select, .swagger-ui textarea {
        background: #141416 !important;
        color: #f3f5f8 !important;
        border-color: rgba(243, 245, 248, 0.2) !important;
      }
      .swagger-ui .btn {
        color: #f3f5f8 !important;
        border-color: rgba(243, 245, 248, 0.24) !important;
      }
      .swagger-ui .btn.execute {
        background: #5eead4 !important;
        color: #0c1216 !important;
        border-color: #5eead4 !important;
        font-weight: 600 !important;
      }
      .swagger-ui svg { fill: currentColor; }
    </style>
  </head>
  <body>
    <div class="br-sw-bar">
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
        <a class="br-sw-brand" href="/">Base Rate<span class="br-sw-mark">β</span></a>
        <span class="br-sw-badge">OpenAPI / Swagger UI</span>
      </div>
      <div class="br-sw-links">
        <a href="/">← Scorer</a>
        <a href="/docs">Docs</a>
        <a href="/sdk-mcp">SDK + MCP</a>
        <a href="/dashboard">Dashboard</a>
        <a href="/pitch">Pitch Deck</a>
        <a class="primary" href="/api/docs/json">OpenAPI JSON</a>
      </div>
    </div>
    <div id="swagger-ui"></div>
    <script src="https://unpkg.com/swagger-ui-dist@5.18.2/swagger-ui-bundle.js" crossorigin="anonymous"></script>
    <script>
      window.addEventListener("load", function () {
        if (window.SwaggerUIBundle) {
          window.SwaggerUIBundle({
            url: "/api/docs/json",
            dom_id: "#swagger-ui",
            deepLinking: true,
            defaultModelsExpandDepth: 1,
            docExpansion: "list",
            tryItOutEnabled: true
          });
        }
      });
    </script>
  </body>
</html>"""
