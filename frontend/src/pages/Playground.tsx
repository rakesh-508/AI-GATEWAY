import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { sendChat, type ChatResult, type Meta, type Prompt, type Team } from "../api";
import { Badge, Card, Empty, StatusBadge, inr, ms, num, useApi } from "../components/ui";

type Row = ChatResult & { n: number };
type Form = {
  key: string; model: string; message: string; skipCache: boolean; stream: boolean; down: string[];
  promptId: string; version: string; values: Record<string, string>; // promptId "" = write a message; version "" = live
};

// Kept only in this tab's memory: it survives a visit to another page (promote a prompt, then come back
// and compare), but not a refresh. The key is never stored.
let remembered: { form: Form; results: Row[]; count: number } = {
  form: { key: "", model: "groq/gpt-oss-20b", message: "Say hello in one line", skipCache: false, stream: false, down: [], promptId: "", version: "", values: {} },
  results: [], count: 0,
};

const BURST = 10;

/** What each refusal means, in plain words. The gateway's own message is shown below it. */
const REFUSALS: Record<string, string> = {
  invalid_api_key: "Key refused: it's missing, wrong or switched off.",
  rate_limit_exceeded: "Rate limit: this key sent too many requests in the last minute.",
  budget_exceeded: "Budget used up: this team can't spend more this month.",
  blocked_topic: "Blocked topic: this team doesn't allow this subject.",
  prompt_not_found: "Prompt not found: use a key of the team that owns this prompt.",
  stream_interrupted: "The answer stopped in the middle.",
  network_error: "The gateway could not be reached.",
};

function cacheBadge(status: string | null) {
  if (!status) return null;
  if (status === "hit") return <Badge tone="good">cache hit</Badge>;
  if (status === "miss") return <Badge>cache miss</Badge>;
  const reason = status.replace(/^skip:?/, ""); // "skip:off" = we asked to skip it
  return <Badge>cache skipped{reason && reason !== "off" ? ` (${reason})` : ""}</Badge>;
}

export default function PlaygroundPage() {
  const meta = useApi<Meta>("/api/meta");
  const prompts = useApi<{ data: Prompt[] }>("/api/prompts");
  const teams = useApi<{ data: Team[] }>("/api/teams");
  const [form, setForm] = useState(remembered.form);
  const [showKey, setShowKey] = useState(false);
  const [results, setResults] = useState(remembered.results);
  const [busy, setBusy] = useState(false);
  const { key, model, message, skipCache, stream, down, version, values } = form;

  function set(change: Partial<Form>) {
    remembered.form = { ...remembered.form, ...change };
    setForm(remembered.form);
  }
  function show(rows: Row[]) {
    remembered.results = rows;
    setResults(rows);
  }
  /** Add this result, or replace it if it's already on screen (a streamed answer that grew). */
  function put(row: Row) {
    show([row, ...remembered.results.filter((r) => r.n !== row.n)].sort((a, b) => b.n - a.n).slice(0, 50));
  }

  const teamName = (id: string) => teams.data?.data.find((t) => t.id === id)?.name ?? id.slice(0, 8);
  const usable = prompts.data?.data.filter((p) => p.versions.length) ?? [];
  const prompt = usable.find((p) => p.id === form.promptId);
  const chosen = prompt?.versions.find((v) => v.version === (version ? Number(version) : prompt.live_version));
  const variables = chosen?.variables ?? [];
  const filled = prompt ? !!chosen && variables.every((v) => values[v]?.trim()) : message.trim() !== "";
  const ready = !busy && key.trim() !== "" && filled;

  async function send(times: number) {
    if (!ready) return;
    setBusy(true);
    const request = {
      key: key.trim(), model, message, skipCache, stream, failProviders: down,
      prompt: prompt && {
        id: prompt.name, ...(version ? { version } : {}), variables: Object.fromEntries(variables.map((v) => [v, values[v]])),
      },
    };
    const first = remembered.count + 1;
    remembered.count += times;
    await Promise.all(Array.from({ length: times }, async (_, i) => {
      const n = first + i;
      put({ ...await sendChat(request, (soFar) => put({ ...soFar, n })), n });
    }));
    setBusy(false);
  }

  function toggleDown(provider: string) {
    set({ down: down.includes(provider) ? down.filter((p) => p !== provider) : [...down, provider] });
  }

  const providers = [...new Set(meta.data?.models.map((m) => m.provider) ?? ["groq", "gemini"])];
  const accepted = results.filter((r) => r.status === 200 && !r.error).length;

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Playground</h1>
          <p className="muted">Send a real request to the gateway with a team's key, exactly as an app would, and see what the gateway did with it.</p>
        </div>
      </header>
      <div className="grid-2">
        <Card title="Request">
          <form className="form" onSubmit={(e: FormEvent) => { e.preventDefault(); send(1); }}>
            <label htmlFor="pg-key">Team key (from Teams & keys; not saved)</label>
            <div className="row chat-input">
              <input id="pg-key" type={showKey ? "text" : "password"} value={key} placeholder="tmt_…" autoComplete="off" spellCheck={false}
                onChange={(e) => set({ key: e.target.value })} />
              <button type="button" onClick={() => setShowKey((s) => !s)}>{showKey ? "Hide" : "Show"}</button>
            </div>
            <label>Model
              <select value={model} onChange={(e) => set({ model: e.target.value })}>
                <option value="auto">auto (the gateway chooses, by the team's policy)</option>
                {(meta.data?.models.map((m) => m.name) ?? ["groq/gpt-oss-20b"]).map((m) => <option key={m} value={m}>{m}</option>)}
              </select>
            </label>
            <label>What to send
              <select value={prompt?.id ?? ""} onChange={(e) => set({ promptId: e.target.value, version: "" })}>
                <option value="">My own message</option>
                {usable.map((p) => <option key={p.id} value={p.id}>Saved prompt: {p.name} (team {teamName(p.team_id)})</option>)}
              </select>
            </label>
            {prompt ? (
              <fieldset>
                <legend>Saved prompt "{prompt.name}": needs a key of team {teamName(prompt.team_id)}</legend>
                <label>Version
                  <select value={version} onChange={(e) => set({ version: e.target.value })}>
                    <option value="">live version {prompt.live_version ? `(now v${prompt.live_version})` : "(none yet: promote one first)"}</option>
                    {prompt.versions.map((v) => <option key={v.version} value={v.version}>v{v.version}{v.notes ? ` (${v.notes})` : ""}</option>)}
                  </select>
                </label>
                {variables.map((v) => (
                  <label key={v}>{v}<input value={values[v] ?? ""} onChange={(e) => set({ values: { ...values, [v]: e.target.value } })} /></label>
                ))}
              </fieldset>
            ) : (
              <label>Message
                <textarea rows={4} value={message} onChange={(e) => set({ message: e.target.value })} />
              </label>
            )}
            <fieldset>
              <legend>Test options</legend>
              <label className="check"><input type="checkbox" checked={stream} onChange={(e) => set({ stream: e.target.checked })} /> Stream the answer (show it while the AI writes; the cache is not used)</label>
              <label className="check"><input type="checkbox" checked={skipCache} onChange={(e) => set({ skipCache: e.target.checked })} /> Skip the cache</label>
              {providers.map((p) => (
                <label key={p} className="check"><input type="checkbox" checked={down.includes(p)} onChange={() => toggleDown(p)} /> Pretend {p} is down (this request only)</label>
              ))}
            </fieldset>
            <div className="row">
              <button className="primary" disabled={!ready}>{busy ? "Sending…" : "Send"}</button>
              <button type="button" disabled={!ready} onClick={() => send(BURST)}>Send {BURST} at once</button>
            </div>
          </form>
        </Card>
        <Card title="Results" actions={results.length > 0 && (
          <>
            <span className="muted small">{accepted} ok · {results.length - accepted} refused or failed</span>
            <button className="small ghost" onClick={() => show([])}>Clear</button>
          </>
        )}>
          {!results.length && <Empty>{busy ? "Waiting for the answer…" : "Send a request to see the answer here."}</Empty>}
          {results.map((r) => <Result key={r.n} r={r} />)}
        </Card>
      </div>
    </>
  );
}

function Result({ r }: { r: Row }) {
  return (
    <div className="version">
      <div className="row between">
        <div className="row">
          <strong>#{r.n}</strong>
          {r.status > 0 ? <StatusBadge code={r.status} /> : <Badge tone="bad">no answer</Badge>}
          {r.model && <code>{r.model}</code>}
          {r.prompt && <Badge tone="info">{r.prompt}</Badge>}
          {cacheBadge(r.cache)}
          {r.stream && <Badge tone={r.stream.writing ? "info" : undefined}>{r.stream.writing ? "writing…" : "streamed"}</Badge>}
          {r.fallback && <Badge tone="warn">fallback</Badge>}
          {r.pii && <Badge tone="info">hidden: {r.pii}</Badge>}
        </div>
        {r.requestId && <Link className="small" to={`/traces?id=${r.requestId}`}>Open trace →</Link>}
      </div>
      {r.status === 200
        ? <div className="msg">{r.reply || <span className="muted">{r.stream?.writing ? "(thinking…)" : "(the model returned no text)"}</span>}</div>
        : null}
      {(r.status !== 200 || r.error) && <div className="error-box">{r.errorCode && REFUSALS[r.errorCode] && <strong>{REFUSALS[r.errorCode]} </strong>}{r.error}</div>}
      <div className="muted small">
        {r.stream
          ? <>{r.stream.firstMs != null && <>first words after <strong>{ms(r.stream.firstMs)}</strong> · </>}{r.stream.writing ? "so far" : "full answer after"} <strong>{ms(r.ms)}</strong> · {num(r.stream.pieces)} pieces</>
          : ms(r.ms)}
        {r.tokens != null && <> · {num(r.tokens)} tokens</>}
        {r.costInr != null && <> · {inr(r.costInr)}</>}
        {r.policy && <> · chosen by policy: {r.policy}</>}
        {r.retryAfter && <> · try again in {r.retryAfter} s</>}
      </div>
      {r.attempts && r.fallback && <div className="muted small">Tried: {r.attempts}</div>}
    </div>
  );
}
