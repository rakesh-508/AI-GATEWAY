import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { sendChat, type ChatResult, type Meta } from "../api";
import { Badge, Card, Empty, StatusBadge, inr, ms, num, useApi } from "../components/ui";

// Kept only in this tab's memory, so it survives a visit to another page but not a refresh. Never stored.
let rememberedKey = "";

const BURST = 10;

/** What each refusal means, in plain words. The gateway's own message is shown below it. */
const REFUSALS: Record<string, string> = {
  invalid_api_key: "Key refused: it's missing, wrong or switched off.",
  rate_limit_exceeded: "Rate limit: this key sent too many requests in the last minute.",
  budget_exceeded: "Budget used up: this team can't spend more this month.",
  blocked_topic: "Blocked topic: this team doesn't allow this subject.",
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
  const [key, setKey] = useState(rememberedKey);
  const [showKey, setShowKey] = useState(false);
  const [model, setModel] = useState("groq/gpt-oss-20b");
  const [message, setMessage] = useState("Say hello in one line");
  const [skipCache, setSkipCache] = useState(false);
  const [down, setDown] = useState<string[]>([]);
  const [results, setResults] = useState<(ChatResult & { n: number })[]>([]);
  const [count, setCount] = useState(0);
  const [busy, setBusy] = useState(false);

  const ready = !busy && key.trim() !== "" && message.trim() !== "";

  async function send(times: number) {
    if (!ready) return;
    setBusy(true);
    const request = { key: key.trim(), model, message, skipCache, failProviders: down };
    const batch = await Promise.all(Array.from({ length: times }, () => sendChat(request)));
    setResults((old) => [...batch.map((r, i) => ({ ...r, n: count + i + 1 })).reverse(), ...old].slice(0, 50));
    setCount((c) => c + times);
    setBusy(false);
  }

  function toggleDown(provider: string) {
    setDown((d) => (d.includes(provider) ? d.filter((p) => p !== provider) : [...d, provider]));
  }

  const providers = [...new Set(meta.data?.models.map((m) => m.provider) ?? ["groq", "gemini"])];
  const accepted = results.filter((r) => r.status === 200).length;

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
                onChange={(e) => { setKey(e.target.value); rememberedKey = e.target.value; }} />
              <button type="button" onClick={() => setShowKey((s) => !s)}>{showKey ? "Hide" : "Show"}</button>
            </div>
            <label>Model
              <select value={model} onChange={(e) => setModel(e.target.value)}>
                <option value="auto">auto (the gateway chooses, by the team's policy)</option>
                {(meta.data?.models.map((m) => m.name) ?? ["groq/gpt-oss-20b"]).map((m) => <option key={m} value={m}>{m}</option>)}
              </select>
            </label>
            <label>Message
              <textarea rows={4} value={message} onChange={(e) => setMessage(e.target.value)} />
            </label>
            <fieldset>
              <legend>Test options</legend>
              <label className="check"><input type="checkbox" checked={skipCache} onChange={(e) => setSkipCache(e.target.checked)} /> Skip the cache</label>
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
            <button className="small ghost" onClick={() => setResults([])}>Clear</button>
          </>
        )}>
          {!results.length && <Empty>{busy ? "Waiting for the answer…" : "Send a request to see the answer here."}</Empty>}
          {results.map((r) => <Result key={r.n} r={r} />)}
        </Card>
      </div>
    </>
  );
}

function Result({ r }: { r: ChatResult & { n: number } }) {
  return (
    <div className="version">
      <div className="row between">
        <div className="row">
          <strong>#{r.n}</strong>
          {r.status > 0 ? <StatusBadge code={r.status} /> : <Badge tone="bad">no answer</Badge>}
          {r.model && <code>{r.model}</code>}
          {cacheBadge(r.cache)}
          {r.fallback && <Badge tone="warn">fallback</Badge>}
          {r.pii && <Badge tone="info">hidden: {r.pii}</Badge>}
        </div>
        {r.requestId && <Link className="small" to={`/traces?id=${r.requestId}`}>Open trace →</Link>}
      </div>
      {r.status === 200
        ? <div className="msg">{r.reply || <span className="muted">(the model returned no text)</span>}</div>
        : <div className="error-box">{r.errorCode && REFUSALS[r.errorCode] && <strong>{REFUSALS[r.errorCode]} </strong>}{r.error}</div>}
      <div className="muted small">
        {ms(r.ms)}
        {r.tokens != null && <> · {num(r.tokens)} tokens</>}
        {r.costInr != null && <> · {inr(r.costInr)}</>}
        {r.policy && <> · chosen by policy: {r.policy}</>}
        {r.retryAfter && <> · try again in {r.retryAfter} s</>}
      </div>
      {r.attempts && r.fallback && <div className="muted small">Tried: {r.attempts}</div>}
    </div>
  );
}
