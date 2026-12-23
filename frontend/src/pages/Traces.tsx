import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, type Team, type Trace } from "../api";
import { Badge, Card, Empty, ErrorBox, StatusBadge, inr, ms, num, useApi, when } from "../components/ui";

export default function TracesPage() {
  const [params, setParams] = useSearchParams();
  const teamId = params.get("team_id") ?? "";
  const sessionId = params.get("session_id") ?? "";
  const openId = params.get("id");
  const [sessionInput, setSessionInput] = useState(sessionId);
  const [live, setLive] = useState(true);
  const teams = useApi<{ data: Team[] }>("/api/teams");
  const query = new URLSearchParams({ limit: "100", ...(teamId && { team_id: teamId }), ...(sessionId && { session_id: sessionId }) });
  const { data, error } = useApi<{ data: Trace[] }>(`/api/traces?${query}`, live ? 5_000 : undefined);

  const update = (changes: Record<string, string | null>) => {
    const next = new URLSearchParams(params);
    for (const [k, v] of Object.entries(changes)) (v ? next.set(k, v) : next.delete(k));
    setParams(next);
  };

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Traces</h1>
          <p className="muted">One row per gateway request. Text is PII-redacted before it's stored. The id is the <code>X-Request-Id</code> response header.</p>
        </div>
        <div className="row">
          <select value={teamId} onChange={(e) => update({ team_id: e.target.value })} aria-label="Team">
            <option value="">All teams</option>
            {teams.data?.data.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
          </select>
          <form className="row" onSubmit={(e) => { e.preventDefault(); update({ session_id: sessionInput.trim() }); }}>
            <input value={sessionInput} onChange={(e) => setSessionInput(e.target.value)} placeholder="session id (agent chat)" aria-label="Session id" />
            <button>Filter</button>
            {sessionId && <button type="button" className="ghost" onClick={() => { setSessionInput(""); update({ session_id: null }); }}>Clear</button>}
          </form>
          <label className="check"><input type="checkbox" checked={live} onChange={(e) => setLive(e.target.checked)} /> live</label>
        </div>
      </header>
      <ErrorBox error={error} />
      <div className={openId ? "grid-2 detail-open" : ""}>
        <Card>
          {data?.data.length ? (
            <table className="clickable">
              <thead><tr><th>Time</th><th>Team</th><th>Model</th><th>Status</th><th className="num">Latency</th><th className="num">Tokens</th><th className="num">₹</th><th>Flags</th><th>Input</th></tr></thead>
              <tbody>
                {data.data.map((t) => (
                  <tr key={t.id} className={t.id === openId ? "selected" : ""} onClick={() => update({ id: t.id })}>
                    <td className="nowrap">{new Date(t.created_at).toLocaleTimeString("en-IN")}</td>
                    <td>{t.team_name ?? "–"}</td>
                    <td><code>{t.model ?? "–"}</code></td>
                    <td><StatusBadge code={t.status_code} /></td>
                    <td className="num">{ms(t.latency_ms)}</td>
                    <td className="num">{num(t.total_tokens)}</td>
                    <td className="num">{inr(t.cost_inr)}</td>
                    <td className="flags">
                      {t.cache_hit && <Badge tone="good">cache</Badge>}
                      {t.fallback && <Badge tone="warn">fallback</Badge>}
                      {Object.keys(t.pii_redacted ?? {}).length > 0 && <Badge tone="info">PII</Badge>}
                      {t.prompt_name && <Badge>{t.prompt_name} v{t.prompt_version}</Badge>}
                      {t.session_id && <Badge>session</Badge>}
                    </td>
                    <td className="clip">{t.input_preview}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : <Empty>No traces match. (The trace worker writes them a second or two after each request.)</Empty>}
        </Card>
        {openId && <TraceDetail id={openId} onClose={() => update({ id: null })} onSession={(s) => { setSessionInput(s); update({ session_id: s, id: null }); }} />}
      </div>
    </>
  );
}

function TraceDetail({ id, onClose, onSession }: { id: string; onClose: () => void; onSession: (s: string) => void }) {
  const [trace, setTrace] = useState<Trace | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    setTrace(null);
    setError(null);
    api<Trace>(`/api/traces/${id}`).then(setTrace, (e) => setError(e.message));
  }, [id]);

  return (
    <Card title="Trace" actions={<button className="ghost" onClick={onClose} aria-label="Close">✕</button>} className="sticky">
      <ErrorBox error={error} />
      {trace && (
        <div className="detail">
          <dl>
            <dt>Request id</dt><dd><code>{trace.id}</code></dd>
            <dt>Time</dt><dd>{when(trace.created_at)}</dd>
            <dt>Team</dt><dd>{trace.team_name ?? "–"}</dd>
            <dt>Status</dt><dd><StatusBadge code={trace.status_code} /> {trace.error_code && <code>{trace.error_code}</code>}</dd>
            {trace.error_message && <><dt>Error</dt><dd className="bad-text">{trace.error_message}</dd></>}
            <dt>Model asked</dt><dd><code>{trace.requested_model ?? "–"}</code> {trace.routed && <Badge tone="info">routed by "{trace.policy}"</Badge>}</dd>
            <dt>Answered by</dt><dd><code>{trace.model ?? "–"}</code> on {trace.provider ?? "–"} {trace.fallback && <Badge tone="warn">fallback</Badge>} {trace.cache_hit && <Badge tone="good">cache hit</Badge>}</dd>
            <dt>Tokens</dt><dd>{num(trace.prompt_tokens)} in + {num(trace.completion_tokens)} out = {num(trace.total_tokens)}</dd>
            <dt>Cost</dt><dd>{inr(trace.cost_inr, 6)}</dd>
            {trace.prompt_name && <><dt>Prompt</dt><dd>{trace.prompt_name} v{trace.prompt_version}</dd></>}
            {trace.session_id && <><dt>Session</dt><dd><button className="link" onClick={() => onSession(trace.session_id!)}>{trace.session_id}</button> <span className="muted small">(all calls of this chat)</span></dd></>}
            {trace.schema_status && <><dt>JSON schema</dt><dd>{trace.schema_status}</dd></>}
          </dl>

          <h3>Timing</h3>
          <Timing total={trace.latency_ms} provider={trace.provider_ms ?? null} overhead={trace.overhead_ms} />

          {trace.attempts?.length > 0 && (
            <>
              <h3>Attempts</h3>
              <ol className="attempts">
                {trace.attempts.map((a, i) => {
                  const [model, outcome] = a.split("=");
                  return (
                    <li key={i} className={outcome === "ok" ? "ok" : "fail"}>
                      <code>{model}</code> {outcome === "ok" ? <span className="good-text">ok</span> : <span className="bad-text">{outcome.replace("_", " ")}</span>}
                    </li>
                  );
                })}
              </ol>
            </>
          )}

          {Object.keys(trace.pii_redacted ?? {}).length > 0 && (
            <>
              <h3>PII hidden before the LLM</h3>
              <div className="row">{Object.entries(trace.pii_redacted).map(([k, v]) => <Badge key={k} tone="info">{k} × {v}</Badge>)}</div>
            </>
          )}

          <h3>Input (redacted preview)</h3>
          <pre className="msg">{trace.input_preview ?? "–"}</pre>
          <h3>Output (redacted preview)</h3>
          <pre className="msg">{trace.output_preview ?? "–"}</pre>
        </div>
      )}
    </Card>
  );
}

function Timing({ total, provider, overhead }: { total: number; provider: number | null; overhead: number | null }) {
  const p = provider ?? 0;
  const other = Math.max(0, total - p - (overhead ?? 0)); // embedding time for the cache lookup
  const share = (v: number) => `${total ? Math.max(0.5, (v / total) * 100) : 0}%`;
  return (
    <div>
      <div className="timing">
        {overhead != null && <span className="t-gw" style={{ width: share(overhead) }} title={`gateway ${ms(overhead)}`} />}
        {other > 0.5 && <span className="t-embed" style={{ width: share(other) }} title={`embedding ${ms(other)}`} />}
        {p > 0 && <span className="t-provider" style={{ width: share(p) }} title={`provider ${ms(p)}`} />}
      </div>
      <div className="row small legend">
        <span><i className="t-gw" /> gateway {ms(overhead)}</span>
        {other > 0.5 && <span><i className="t-embed" /> cache embedding {ms(other)}</span>}
        <span><i className="t-provider" /> provider {ms(provider)}</span>
        <span className="muted">total {ms(total)}</span>
      </div>
    </div>
  );
}
