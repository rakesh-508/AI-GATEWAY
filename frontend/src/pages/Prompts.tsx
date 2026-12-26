import { useState, type FormEvent } from "react";
import { api, type Prompt, type PromptVersion, type Team } from "../api";
import { Badge, Card, Empty, ErrorBox, Modal, useAction, useApi, when } from "../components/ui";

const EXAMPLE_MESSAGES = JSON.stringify([
  { role: "system", content: "You are Tomato support. Refund limit: ₹{{limit}}." },
  { role: "user", content: "Order {{order_id}}: {{complaint}}" },
], null, 2);

export default function PromptsPage() {
  const teams = useApi<{ data: Team[] }>("/api/teams");
  const [teamId, setTeamId] = useState("");
  const list = useApi<{ data: Prompt[] }>(`/api/prompts${teamId ? `?team_id=${teamId}` : ""}`);
  const [selected, setSelected] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const teamName = (id: string) => teams.data?.data.find((t) => t.id === id)?.name ?? id.slice(0, 8);

  // Right after switching teams, list.data is still the OLD team's list: show only prompts of the chosen team.
  const visible = (list.data?.data ?? []).filter((p) => !teamId || p.team_id === teamId);
  const current = visible.find((p) => p.id === selected)?.id ?? visible[0]?.id ?? null;

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Prompt registry</h1>
          <p className="muted">Versions never change once saved. "Live" is a pointer: promote or roll back with no deploy. Apps send <code>"prompt": {"{"}"id": "name"{"}"}</code>.</p>
        </div>
        <div className="row">
          <select value={teamId} onChange={(e) => { setTeamId(e.target.value); setSelected(null); }} aria-label="Team">
            <option value="">All teams</option>
            {teams.data?.data.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
          </select>
          <button className="primary" onClick={() => setCreating(true)}>+ New prompt</button>
        </div>
      </header>
      <ErrorBox error={list.error} />
      <div className="grid-2 narrow-left">
        <Card title="Prompts">
          {visible.length ? (
            <ul className="pick-list">
              {visible.map((p) => (
                <li key={p.id}>
                  <button className={p.id === current ? "on" : ""} onClick={() => setSelected(p.id)}>
                    <strong>{p.name}</strong>
                    <span className="muted small">{teamName(p.team_id)} · {p.versions.length} versions</span>
                    {p.live_version ? <Badge tone="good">v{p.live_version} live</Badge> : <Badge>not live</Badge>}
                  </button>
                </li>
              ))}
            </ul>
          ) : <Empty>No prompts yet.</Empty>}
        </Card>
        {current ? <PromptDetail key={current} id={current} onChanged={list.reload} /> : <Card><Empty>Pick a prompt.</Empty></Card>}
      </div>
      {creating && (
        <CreatePromptModal teams={teams.data?.data ?? []} defaultTeam={teamId} onClose={() => setCreating(false)}
          onCreated={(p) => { setCreating(false); if (teamId && p.team_id !== teamId) setTeamId(p.team_id); list.reload(); setSelected(p.id); }} />
      )}
    </>
  );
}

function PromptDetail({ id, onChanged }: { id: string; onChanged: () => void }) {
  const { data: prompt, error, reload } = useApi<Prompt>(`/api/prompts/${id}`);
  const history = useApi<{ data: { from_version: number | null; to_version: number; reason: string | null; at: string }[] }>(`/api/prompts/${id}/history`);
  const [adding, setAdding] = useState(false);
  const [preview, setPreview] = useState<PromptVersion | null>(null);
  const promote = useAction();

  if (error) return <ErrorBox error={error} />;
  if (!prompt) return <Card><p className="muted">Loading…</p></Card>;

  async function doPromote(version: number) {
    const reason = window.prompt(`Make v${version} live for "${prompt!.name}"? Reason (shown in history):`, "");
    if (reason === null) return;
    if (await promote.run(() => api(`/api/prompts/${id}/promote`, { body: { version, reason: reason || null } }))) {
      reload(); history.reload(); onChanged();
    }
  }

  return (
    <div className="stack">
      <Card title={<>{prompt.name} {prompt.live_version && <Badge tone="good">v{prompt.live_version} live</Badge>}</>}
            actions={<button onClick={() => setAdding(true)}>+ New version</button>}>
        {prompt.description && <p className="muted">{prompt.description}</p>}
        <ErrorBox error={promote.error} />
        {prompt.versions.length ? [...prompt.versions].reverse().map((v) => (
          <div key={v.version} className={`version ${v.version === prompt.live_version ? "live" : ""}`}>
            <div className="row between">
              <div className="row">
                <strong>v{v.version}</strong>
                {v.version === prompt.live_version && <Badge tone="good">live</Badge>}
                <span className="muted small">{v.notes ?? ""} · {when(v.created_at)}</span>
              </div>
              <div className="row">
                <button className="small ghost" onClick={() => setPreview(v)}>Preview</button>
                {v.version !== prompt.live_version && (
                  <button className="small" disabled={promote.busy} onClick={() => doPromote(v.version)}>
                    {prompt.live_version && v.version < prompt.live_version ? "Roll back to this" : "Promote to live"}
                  </button>
                )}
              </div>
            </div>
            {v.messages.map((m, i) => <pre key={i} className="msg"><span className="role">{m.role}</span>{m.content}</pre>)}
            <div className="muted small">
              variables: {v.variables.length ? v.variables.map((x) => <code key={x}>{`{{${x}}}`}</code>) : "none"}
              {Object.keys(v.params).length > 0 && <> · params: <code>{JSON.stringify(v.params)}</code></>}
            </div>
          </div>
        )) : <Empty>No versions yet. Add v1.</Empty>}
      </Card>
      <Card title="Promotion history">
        {history.data?.data.length ? (
          <table>
            <thead><tr><th>When</th><th>Change</th><th>Reason</th></tr></thead>
            <tbody>
              {history.data.data.map((h, i) => (
                <tr key={i}><td>{when(h.at)}</td><td>{h.from_version ? `v${h.from_version}` : "none"} → <strong>v{h.to_version}</strong></td><td>{h.reason ?? <span className="muted">–</span>}</td></tr>
              ))}
            </tbody>
          </table>
        ) : <Empty>Never promoted.</Empty>}
      </Card>
      {adding && <NewVersionModal promptId={id} onClose={() => setAdding(false)} onSaved={() => { setAdding(false); reload(); onChanged(); }} />}
      {preview && <PreviewModal promptId={id} version={preview} onClose={() => setPreview(null)} />}
    </div>
  );
}

function CreatePromptModal({ teams, defaultTeam, onClose, onCreated }: { teams: Team[]; defaultTeam: string; onClose: () => void; onCreated: (p: Prompt) => void }) {
  const [form, setForm] = useState({ team_id: defaultTeam || teams[0]?.id || "", name: "", description: "" });
  const { busy, error, run } = useAction();
  async function submit(e: FormEvent) {
    e.preventDefault();
    const p = await run(() => api<Prompt>("/api/prompts", { body: { ...form, description: form.description || null } }));
    if (p) onCreated(p);
  }
  return (
    <Modal title="New prompt" onClose={onClose}>
      <form className="form" onSubmit={submit}>
        <label>Team<select value={form.team_id} onChange={(e) => setForm({ ...form, team_id: e.target.value })}>{teams.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}</select></label>
        <label>Name (lowercase, a-z 0-9 - _)<input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} placeholder="refund-decision" required /></label>
        <label>Description<input value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} /></label>
        <ErrorBox error={error} />
        <div className="row end"><button type="button" className="ghost" onClick={onClose}>Cancel</button><button className="primary" disabled={busy || !form.team_id}>Create</button></div>
      </form>
    </Modal>
  );
}

function NewVersionModal({ promptId, onClose, onSaved }: { promptId: string; onClose: () => void; onSaved: () => void }) {
  const [messages, setMessages] = useState(EXAMPLE_MESSAGES);
  const [params, setParams] = useState('{"temperature": 0}');
  const [notes, setNotes] = useState("");
  const { busy, error, run, setError } = useAction();
  async function submit(e: FormEvent) {
    e.preventDefault();
    let body;
    try { body = { messages: JSON.parse(messages), params: params.trim() ? JSON.parse(params) : {}, notes: notes || null }; }
    catch { setError("Messages and params must be valid JSON."); return; }
    if (await run(() => api(`/api/prompts/${promptId}/versions`, { body }))) onSaved();
  }
  return (
    <Modal title="New version" onClose={onClose}>
      <form className="form" onSubmit={submit}>
        <label>Messages (JSON; use {"{{variable}}"} for values the app sends)<textarea rows={10} value={messages} onChange={(e) => setMessages(e.target.value)} spellCheck={false} /></label>
        <label>Params (JSON: temperature, max_tokens, response_format…)<textarea rows={2} value={params} onChange={(e) => setParams(e.target.value)} spellCheck={false} /></label>
        <label>Notes<input value={notes} onChange={(e) => setNotes(e.target.value)} placeholder="v2: stricter answer format" /></label>
        <p className="muted small">Saving creates a new version. It does not go live until you promote it.</p>
        <ErrorBox error={error} />
        <div className="row end"><button type="button" className="ghost" onClick={onClose}>Cancel</button><button className="primary" disabled={busy}>Save version</button></div>
      </form>
    </Modal>
  );
}

function PreviewModal({ promptId, version, onClose }: { promptId: string; version: PromptVersion; onClose: () => void }) {
  const [vars, setVars] = useState(JSON.stringify(Object.fromEntries(version.variables.map((v) => [v, ""])), null, 2));
  const [out, setOut] = useState<{ role: string; content: string }[] | null>(null);
  const { busy, error, run, setError } = useAction();
  async function render() {
    let variables;
    try { variables = JSON.parse(vars || "{}"); } catch { setError("Variables must be valid JSON."); return; }
    const r = await run(() => api<{ messages: { role: string; content: string }[] }>(`/api/prompts/${promptId}/render`, { body: { version: version.version, variables } }));
    if (r) setOut(r.messages);
  }
  return (
    <Modal title={`Preview v${version.version}`} onClose={onClose}>
      <label>Variables (JSON)<textarea rows={5} value={vars} onChange={(e) => setVars(e.target.value)} spellCheck={false} /></label>
      <div className="row end"><button className="primary" onClick={render} disabled={busy}>Render</button></div>
      <ErrorBox error={error} />
      {out?.map((m, i) => <pre key={i} className="msg"><span className="role">{m.role}</span>{m.content}</pre>)}
    </Modal>
  );
}
