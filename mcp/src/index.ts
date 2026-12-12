#!/usr/bin/env node

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

import { BaseRateClient } from "@sieralabsbaserate/sdk";

const client = new BaseRateClient({
  baseUrl: process.env.BASERATE_BASE_URL,
  apiKey: process.env.BASERATE_API_KEY,
});

const server = new McpServer({
  name: "baserate",
  version: "0.1.0",
});

function jsonResult(value: unknown) {
  return {
    content: [
      {
        type: "text" as const,
        text: JSON.stringify(value, null, 2),
      },
    ],
  };
}

const scoreInput = {
  address: z.string().describe("Solana DEX pool address to score"),
  ageHours: z.number().nonnegative().optional().describe("Optional historical age in hours at which to score the pool"),
  fresh: z.boolean().optional().describe("Request a fresh card build; the service may still serve its two-minute cache"),
};

server.registerTool(
  "baserate_health",
  {
    title: "Base Rate health",
    description: "Get live Base Rate service health, registry row counts, cohort counts, and held-out benchmark telemetry.",
    inputSchema: {},
  },
  async () => jsonResult(await client.health()),
);

server.registerTool(
  "baserate_featured",
  {
    title: "Base Rate featured pools",
    description: "Get the current featured Base Rate pool cards, including survival odds, paths, provenance, and cache status.",
    inputSchema: {},
  },
  async () => jsonResult(await client.featured()),
);

server.registerTool(
  "baserate_score",
  {
    title: "Score Solana pool",
    description: "Score a Solana DEX pool with Base Rate lookalike survival odds at its current age or a requested historical age.",
    inputSchema: scoreInput,
  },
  async ({ address, ageHours, fresh }) => jsonResult(await client.score(address, { ageHours, fresh })),
);

server.registerTool(
  "baserate_pool",
  {
    title: "Score pool alias",
    description: "Call the documented /api/pool alias for the same pool score response returned by /api/score.",
    inputSchema: scoreInput,
  },
  async ({ address, ageHours, fresh }) => jsonResult(await client.pool(address, { ageHours, fresh })),
);

server.registerTool(
  "baserate_ask",
  {
    title: "Ask cohort question",
    description: "Ask a supported plain-English cohort question and return the deterministic answer, grounded result, and read-only SQL.",
    inputSchema: {
      question: z.string().min(1).describe("Supported Base Rate cohort question, such as 'compare launchpads by worst dead@7d'"),
    },
  },
  async ({ question }) => jsonResult(await client.ask(question)),
);

server.registerTool(
  "baserate_actions_json",
  {
    title: "Solana Actions mapping",
    description: "Get the actions.json mapping rules for Base Rate Solana Actions and Blinks.",
    inputSchema: {},
  },
  async () => jsonResult(await client.actionsJson()),
);

server.registerTool(
  "baserate_blink_metadata",
  {
    title: "Blink metadata",
    description: "Get Base Rate Solana Blink metadata, optionally for a specific token mint.",
    inputSchema: {
      mint: z.string().optional().describe("Optional Solana token mint address"),
    },
  },
  async ({ mint }) => jsonResult(await client.blinkMetadata(mint)),
);

server.registerTool(
  "baserate_post_blink",
  {
    title: "Run read-only Blink",
    description: "Post to the read-only Base Rate Blink action for a wallet account and token mint; this action does not request a transaction signature.",
    inputSchema: {
      account: z.string().min(1).describe("Solana wallet account address required by the Actions specification"),
      mint: z.string().min(1).describe("Solana token mint address"),
    },
  },
  async ({ account, mint }) => jsonResult(await client.postBlink({ account, mint })),
);

await server.connect(new StdioServerTransport());
