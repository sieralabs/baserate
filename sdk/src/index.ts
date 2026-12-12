const DEFAULT_BASE_URL = "https://baserate.sieralabs.com";

export interface BaseRateClientOptions {
  baseUrl?: string;
  apiKey?: string;
  fetch?: typeof fetch;
}

export class BaseRateApiError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly detail?: string;
  readonly body: unknown;

  constructor(status: number, message: string, body: unknown, code?: string, detail?: string) {
    super(message);
    this.name = "BaseRateApiError";
    this.status = status;
    this.code = code;
    this.detail = detail;
    this.body = body;
  }
}

export interface ApiErrorBody {
  ok?: false;
  error?: string;
  detail?: string;
  message?: string;
}

export interface OddsEstimate {
  status: string;
  n: number;
  successes?: number;
  p?: number;
  ci95?: [number, number];
  odds_display_hidden?: boolean;
  n_excluded_already_reached?: number;
}

export interface ScoreFeatures {
  age_hours?: number;
  cum_volume_usd?: number;
  vol_last_1h?: number;
  vol_last_6h?: number;
  price_multiple?: number;
  drawdown?: number;
  traded_hours?: number;
}

export interface PoolInfo {
  address: string;
  name?: string | null;
  symbol?: string | null;
  launchpad?: string;
  created_at?: string;
  age_hours?: number;
  price_usd?: number | null;
  mcap_usd?: number | null;
  fdv_usd?: number | null;
  vol_h24_usd?: number | null;
  market_source?: string;
  market_as_of?: string;
  in_cohort?: boolean;
  data?: string;
  as_of?: string;
  scored_at?: string;
}

export interface ScoreResult {
  age_hours?: number;
  age_band?: string;
  launchpad?: string;
  n_candidates?: number;
  n_neighbors_per_outcome?: Record<string, number>;
  k_requested?: number;
  features?: ScoreFeatures;
  odds?: Record<string, OddsEstimate>;
  estimate_source?: string;
  reason?: string;
}

export interface LifePoint {
  h: number;
  alive: number;
  n_alive: number;
}

export interface PricePoint {
  h: number;
  p50: number;
  p25: number;
  p75: number;
  n: number;
}

export interface PathStats {
  life?: {
    n_pools: number;
    points: LifePoint[];
  };
  price?: {
    n_pools: number;
    points: PricePoint[];
  };
  exit?: {
    age_hours?: number;
    entry_hour?: number;
    n_entry?: number;
    query_traded?: boolean;
    exit: unknown;
  };
}

export interface ScoreResponse {
  ok: true;
  generated_at: string;
  pool: PoolInfo;
  score: ScoreResult;
  path: PathStats | null;
  provenance?: Record<string, unknown>;
}

export interface FeaturedResponse {
  ok: true;
  items: ScoreResponse[];
  stale?: boolean;
}

export interface AskQuery {
  sql: string;
  params: unknown[];
  source_tables?: string[];
  read_only?: boolean;
}

export interface AskResponse {
  ok: true;
  question: string;
  answer: string;
  generated_at?: string;
  parsed?: Record<string, unknown>;
  result?: Record<string, unknown>;
  query?: AskQuery;
  provenance?: Record<string, unknown>;
}

export interface HealthResponse {
  ok: true;
  model: string;
  registry_pools: number;
  cohort_pools: number;
  cohort_unbiased: number;
  stats_stale?: boolean;
  stats_collected_at?: string;
  heldout_brier?: number | null;
  heldout_baseline_brier?: number | null;
  heldout_skill_pct?: number | null;
  heldout_n?: number | null;
}

export interface ActionsJsonRule {
  pathPattern: string;
  apiPath: string;
}

export interface ActionsJsonResponse {
  rules: ActionsJsonRule[];
}

export interface BlinkActionMetadata {
  type: string;
  icon?: string;
  title?: string;
  description?: string;
  label?: string;
  links?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface BlinkPostRequest {
  account: string;
  mint: string;
}

export interface BlinkPostResponse {
  type: string;
  message?: string;
  links?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface ScoreOptions {
  ageHours?: number;
  fresh?: boolean;
}

export class BaseRateClient {
  private readonly baseUrl: string;
  private readonly apiKey?: string;
  private readonly fetchImpl: typeof fetch;

  constructor(options: BaseRateClientOptions = {}) {
    const rawBaseUrl = options.baseUrl ?? DEFAULT_BASE_URL;
    if (rawBaseUrl.includes("?") || rawBaseUrl.includes("#")) {
      throw new TypeError("baseUrl must not include a query or fragment");
    }
    const parsedBaseUrl = new URL(rawBaseUrl);
    this.baseUrl = parsedBaseUrl.toString().replace(/\/+$/, "");
    this.apiKey = options.apiKey;
    if (this.apiKey && parsedBaseUrl.protocol !== "https:") {
      throw new TypeError("apiKey requires an https baseUrl");
    }
    const customFetch = options.fetch;
    this.fetchImpl = customFetch
      ? (input, init) => customFetch(input, init)
      : (input, init) => fetch(input, init);
  }

  async health(): Promise<HealthResponse> {
    return this.request<HealthResponse>("/api/health");
  }

  async featured(): Promise<FeaturedResponse> {
    return this.request<FeaturedResponse>("/api/featured");
  }

  async score(address: string, options: ScoreOptions = {}): Promise<ScoreResponse> {
    return this.scoreAtPath("/api/score", address, options);
  }

  async pool(address: string, options: ScoreOptions = {}): Promise<ScoreResponse> {
    return this.scoreAtPath("/api/pool", address, options);
  }

  async ask(question: string): Promise<AskResponse> {
    const query = new URLSearchParams({ q: question });
    return this.request<AskResponse>(`/api/ask?${query.toString()}`);
  }

  async actionsJson(): Promise<ActionsJsonResponse> {
    return this.request<ActionsJsonResponse>("/actions.json");
  }

  async blinkMetadata(mint?: string): Promise<BlinkActionMetadata> {
    const suffix = mint ? `?${new URLSearchParams({ mint }).toString()}` : "";
    return this.request<BlinkActionMetadata>(`/api/blink${suffix}`);
  }

  async postBlink(request: BlinkPostRequest): Promise<BlinkPostResponse> {
    if (!request.mint) {
      throw new TypeError("postBlink requires a token mint");
    }
    const suffix = `?${new URLSearchParams({ mint: request.mint }).toString()}`;
    const body = { account: request.account, data: { mint: request.mint } };
    return this.request<BlinkPostResponse>(`/api/blink${suffix}`, {
      method: "POST",
      body: JSON.stringify(body),
    });
  }

  private async scoreAtPath(path: "/api/score" | "/api/pool", address: string, options: ScoreOptions): Promise<ScoreResponse> {
    const query = new URLSearchParams({ address });
    if (options.ageHours !== undefined) {
      query.set("age", String(options.ageHours));
    }
    if (options.fresh) {
      query.set("fresh", "1");
    }
    return this.request<ScoreResponse>(`${path}?${query.toString()}`);
  }

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const headers = new Headers(init.headers);
    headers.set("accept", "application/json");
    if (init.body && !headers.has("content-type")) {
      headers.set("content-type", "application/json");
    }
    const apiKey = this.apiKey;
    const sendApiKey = apiKey !== undefined && apiKey.length > 0 && acceptsMeteredApiKey(path);
    if (sendApiKey) {
      headers.set("x-api-key", apiKey);
    }

    const response = await this.fetchImpl(new URL(path.replace(/^\/+/, ""), `${this.baseUrl}/`), {
      ...init,
      ...(sendApiKey ? { redirect: "error" as const } : {}),
      headers,
    });
    const text = await response.text();
    const body = parseJson(text);

    if (!response.ok) {
      throw apiError(response.status, body, text);
    }
    if (isApiErrorBody(body)) {
      throw apiError(response.status, body, text);
    }
    return body as T;
  }
}

function acceptsMeteredApiKey(path: string): boolean {
  const endpoint = path.split("?", 1)[0];
  return endpoint === "/api/score" || endpoint === "/api/pool" || endpoint === "/api/ask" || endpoint === "/api/featured";
}

function parseJson(text: string): unknown {
  if (!text) {
    return undefined;
  }
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return text;
  }
}

function isApiErrorBody(body: unknown): body is ApiErrorBody {
  return typeof body === "object" && body !== null && (body as { ok?: unknown }).ok === false;
}

function apiError(status: number, body: unknown, text: string): BaseRateApiError {
  if (typeof body === "object" && body !== null) {
    const errorBody = body as ApiErrorBody;
    const code = errorBody.error;
    const detail = errorBody.detail ?? errorBody.message;
    const message = detail ? `Base Rate API error ${status}: ${detail}` : `Base Rate API error ${status}`;
    return new BaseRateApiError(status, message, body, code, detail);
  }
  const detail = text || undefined;
  return new BaseRateApiError(status, `Base Rate API error ${status}${detail ? `: ${detail}` : ""}`, body, undefined, detail);
}
