// The only file that talks to the backend. api() calls the control plane with the admin token;
// sendChat() calls the gateway with a TEAM key (the playground).
// In dev, Vite proxies /api to localhost:8001; in production the control plane serves this app itself,
// so it's always same-origin (no CORS, token never sent to another site).

const TOKEN_KEY = "tomato-admin-token";

export const auth = {
  get: () => sessionStorage.getItem(TOKEN_KEY), // sessionStorage: gone when the tab closes
  set: (t: string) => sessionStorage.setItem(TOKEN_KEY, t),
  clear: () => sessionStorage.removeItem(TOKEN_KEY),
};

export class ApiError extends Error {
  status: number;
  code?: string;
  constructor(status: number, message: string, code?: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

export async function api<T = any>(path: string, options: { method?: string; body?: unknown; token?: string } = {}): Promise<T> {
  const token = options.token ?? auth.get();
  const response = await fetch(path, {
    method: options.method ?? (options.body !== undefined ? "POST" : "GET"),
    headers: { "Content-Type": "application/json", ...(token ? { Authorization: `Bearer ${token}` } : {}) },
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
  });
  const text = await response.text();
  const data = text ? safeJson(text) : null;
  if (!response.ok) {
    if (response.status === 401 && !options.token) {
      auth.clear();
      window.dispatchEvent(new Event("tomato-logout"));
    }
    throw new ApiError(response.status, errorMessage(data, response.status), data?.error?.code);
  }
  return data as T;
}

function safeJson(text: string): any {
  try { return JSON.parse(text); } catch { return { error: { message: text } }; }
}

function errorMessage(data: any, status: number): string {
  if (data?.error?.message) return data.error.message;                // our OpenAI-shaped errors
  if (Array.isArray(data?.detail)) {                                    // FastAPI validation (422)
    return data.detail.map((d: any) => `${(d.loc ?? []).slice(1).join(".")}: ${d.msg}`).join("; ");
  }
  if (typeof data?.detail === "string") return data.detail;
  return `Request failed (${status})`;
}

// ---------------------------------------------------------------- the gateway (playground)
export type PromptRef = { id: string; version?: string; variables: Record<string, string> }; // no version = the live one
export type ChatRequest = { key: string; model: string; message: string; prompt?: PromptRef; skipCache: boolean; failProviders: string[]; stream?: boolean };
export type ChatResult = {
  status: number; // 0 = no answer at all (network problem)
  ms: number; reply: string | null; error: string | null; errorCode: string | null; requestId: string | null;
  model: string | null; prompt: string | null; policy: string | null; cache: string | null; fallback: boolean; attempts: string | null;
  pii: string | null; tokens: number | null; costInr: number | null; retryAfter: string | null;
  stream?: { writing: boolean; firstMs: number | null; pieces: number }; // only for a streamed answer
};

/** One chat request, as an app would send it. A refusal (401, 429…) is a RESULT here, not an exception,
 *  and a wrong team key must not log the admin out, so this doesn't go through api().
 *  With r.stream, onUpdate gets the answer so far, each time a piece arrives. */
export async function sendChat(r: ChatRequest, onUpdate?: (soFar: ChatResult) => void): Promise<ChatResult> {
  const started = performance.now();
  const headers: Record<string, string> = { "Content-Type": "application/json", Authorization: `Bearer ${r.key}` };
  if (r.skipCache) headers["X-Tomato-Cache"] = "off";
  if (r.failProviders.length) headers["X-Tomato-Chaos"] = `fail-provider=${r.failProviders.join(",")}`;
  const nothing: ChatResult = {
    status: 0, ms: 0, reply: null, error: null, errorCode: null, requestId: null, model: null, prompt: null, policy: null, cache: null,
    fallback: false, attempts: null, pii: null, tokens: null, costInr: null, retryAfter: null,
  };
  const content = r.prompt ? { prompt: r.prompt } : { messages: [{ role: "user", content: r.message }] };
  const stream = r.stream ? { stream: true, stream_options: { include_usage: true } } : {};
  try {
    const response = await fetch("/v1/chat/completions", {
      method: "POST", headers, body: JSON.stringify({ model: r.model, ...content, ...stream }),
    });
    // A refusal (401, 429…) comes before the first piece, as normal JSON, also when we asked for a stream.
    const streamed = response.ok && !!response.body && (response.headers.get("Content-Type") ?? "").includes("text/event-stream");
    const text = streamed ? "" : await response.text();
    const data = text ? safeJson(text) : null;
    const h = (name: string) => response.headers.get(name);
    const cost = h("X-Tomato-Cost-Inr");
    const result: ChatResult = {
      status: response.status, ms: performance.now() - started,
      reply: data?.choices?.[0]?.message?.content ?? null,
      error: response.ok ? null : errorMessage(data, response.status), errorCode: data?.error?.code ?? null,
      requestId: h("X-Request-Id"), model: h("X-Tomato-Model"), prompt: h("X-Tomato-Prompt"),
      policy: h("X-Tomato-Routed") === "true" ? h("X-Tomato-Policy") : null,
      cache: h("X-Tomato-Cache"), fallback: h("X-Tomato-Fallback") === "true", attempts: h("X-Tomato-Attempts"),
      pii: h("X-Tomato-Pii-Redacted"), tokens: data?.usage?.total_tokens ?? null,
      costInr: cost == null ? null : Number(cost), retryAfter: h("Retry-After"),
    };
    return streamed ? await readStream(response.body!, result, started, onUpdate) : result;
  } catch (e) {
    return { ...nothing, ms: performance.now() - started, error: (e as Error).message, errorCode: "network_error" };
  }
}

/** Read a streamed answer: lines like `data: {json}`, one per piece, then `data: [DONE]`. */
async function readStream(body: ReadableStream<Uint8Array>, start: ChatResult, started: number, onUpdate?: (soFar: ChatResult) => void): Promise<ChatResult> {
  let now: ChatResult = { ...start, reply: "", stream: { writing: true, firstMs: null, pieces: 0 } };
  let buffer = "";
  let done = false;
  const elapsed = () => performance.now() - started;
  const reader = body.getReader();
  const decoder = new TextDecoder(); // { stream: true } below: a Hindi letter may be cut in half between two reads
  try {
    while (!done) {
      const read = await reader.read();
      if (read.done) break;
      buffer += decoder.decode(read.value, { stream: true });
      const lines = buffer.split("\n");
      buffer = lines.pop()!; // the last line may be incomplete: keep it for the next read
      for (const line of lines) {
        if (!line.startsWith("data:")) continue;
        const data = line.slice(5).trim();
        if (data === "[DONE]") { done = true; break; }
        const chunk = safeJson(data);
        const text: string = chunk.choices?.[0]?.delta?.content ?? "";
        const s = now.stream!;
        now = {
          ...now, ms: elapsed(), reply: now.reply + text, tokens: chunk.usage?.total_tokens ?? now.tokens,
          stream: { writing: true, pieces: s.pieces + (text ? 1 : 0), firstMs: s.firstMs ?? (text ? elapsed() : null) },
          ...(chunk.error ? { error: errorMessage(chunk, 0), errorCode: "stream_interrupted" } : {}),
        };
      }
      onUpdate?.(now);
    }
    if (!done && !now.error) now = { ...now, error: "The connection closed before the end of the answer.", errorCode: "stream_interrupted" };
  } catch (e) {
    now = { ...now, error: (e as Error).message, errorCode: "stream_interrupted" };
  }
  return { ...now, ms: elapsed(), stream: { ...now.stream!, writing: false } };
}

// ---------------------------------------------------------------- types (what the API returns)
export type Usage = { period: string; spent_inr: number; tokens: number; budget_inr: number | null; token_budget: number | null; budget_used: number | null };
export type Key = { id: string; team_id: string; name: string; prefix: string; rpm_limit: number; is_active: boolean; created_at: string };
export type NewKey = Key & { api_key: string; note: string };
export type Team = {
  id: string; name: string; budget_inr: number | null; token_budget: number | null; blocked_topics: string[];
  routing_policy: string; cache_enabled: boolean; cache_threshold: number; cache_ttl_s: number; created_at: string;
  active_keys?: number; usage?: Usage; keys?: Key[];
};
export type Meta = { role: "admin" | "reviewer"; routing_policies: string[]; default_policy: string; models: { name: string; provider: string; quality: number; input_usd_per_1m: number; output_usd_per_1m: number }[] };
export type Summary = { requests: number; p50_ms: number | null; p95_ms: number | null; p95_overhead_ms: number | null; error_rate: number | null; cache_hit_rate: number | null; fallback_rate: number | null; spend_inr: number };
export type Bucket = { bucket: string; requests: number; p50_ms: number; p95_ms: number; error_rate: number; spend_inr: number };
export type Dashboard = {
  window_minutes: number; bucket_seconds: number; summary: Summary; timeseries: Bucket[];
  spend_by_team: { team_id: string | null; team_name: string | null; requests: number; tokens: number; spend_inr: number }[];
  by_model: { model: string; provider: string | null; requests: number; p95_ms: number; error_rate: number; spend_inr: number }[];
};
export type Trace = {
  id: string; created_at: string; team_id: string | null; team_name: string | null; endpoint?: string;
  requested_model?: string | null; policy?: string | null; routed?: boolean; model: string | null; provider: string | null;
  status_code: number; error_code: string | null; error_message?: string | null;
  prompt_tokens?: number; completion_tokens?: number; total_tokens: number; cost_inr: number;
  latency_ms: number; provider_ms?: number | null; overhead_ms: number | null; first_chunk_ms?: number | null;
  cache_hit: boolean; fallback: boolean;
  attempts: string[]; // e.g. "groq/gpt-oss-20b=rate_limited", then "groq/gpt-oss-120b=ok"
  pii_redacted: Record<string, number>; schema_status?: string | null;
  prompt_name: string | null; prompt_version: number | null; session_id: string | null;
  input_preview: string | null; output_preview: string | null;
};
export type PromptVersion = { version: number; messages: { role: string; content: string }[]; variables: string[]; params: Record<string, unknown>; notes: string | null; created_at: string };
export type Prompt = { id: string; team_id: string; name: string; description: string | null; live_version: number | null; created_at: string; versions: PromptVersion[] };
export type Dataset = { id: string; team_id: string; name: string; description: string | null; scorer: { type: string; [k: string]: unknown }; cases: { id: string; variables: Record<string, unknown>; expected: string }[] };
export type RunRow = { version: number; model: string; cases: number; passed: number; errors: number; accuracy: number; p50_ms: number | null; p95_ms: number | null; total_cost_inr: number; cost_per_case_inr: number; total_tokens: number };
export type Run = {
  id: string; team_id: string; prompt_id: string; dataset_id: string; versions: number[]; models: string[];
  status: "queued" | "running" | "done" | "failed"; summary: { rows: RunRow[]; winner: { version: number; model: string } | null; promoted?: unknown } | null;
  error: string | null; created_at: string; started_at: string | null; finished_at: string | null;
};
export type AgentStep = { tool: string; arguments: Record<string, unknown>; result: Record<string, unknown> };
export type AgentReply = { reply: string; session_id: string; steps: AgentStep[]; request_ids: string[]; models: string[]; history: { role: string; content: string }[] };
