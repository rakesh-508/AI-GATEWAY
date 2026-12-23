import { useEffect, useState, type FormEvent } from "react";
import { Link, useParams } from "react-router-dom";
import { api, type Key, type Meta, type NewKey, type Team } from "../api";
import { Badge, Card, ErrorBox, Modal, SecretOnce, Stat, inr, num, useAction, useApi, when } from "../components/ui";
import { BudgetBar } from "./Teams";

type Form = { budget_inr: string; token_budget: string; routing_policy: string; blocked_topics: string; cache_enabled: boolean; cache_threshold: string; cache_ttl_s: string };

const toForm = (t: Team): Form => ({
  budget_inr: t.budget_inr?.toString() ?? "", token_budget: t.token_budget?.toString() ?? "",
  routing_policy: t.routing_policy, blocked_topics: t.blocked_topics.join(", "), cache_enabled: t.cache_enabled,
  cache_threshold: t.cache_threshold.toString(), cache_ttl_s: t.cache_ttl_s.toString(),
});

export default function TeamDetailPage() {
  const { id } = useParams();
  const { data: team, error, reload } = useApi<Team>(`/api/teams/${id}`);
  const meta = useApi<Meta>("/api/meta");
  const [form, setForm] = useState<Form | null>(null);
  const [saved, setSaved] = useState(false);
  const [newKey, setNewKey] = useState<NewKey | null>(null);
  const [addingKey, setAddingKey] = useState(false);
  const save = useAction();

  useEffect(() => { if (team) setForm(toForm(team)); }, [team]);

  if (error) return <ErrorBox error={error} />;
  if (!team || !form) return <p className="muted">Loading…</p>;

  const set = (k: keyof Form) => (e: { target: { value: string } }) => { setForm({ ...form, [k]: e.target.value }); setSaved(false); };

  async function submit(e: FormEvent) {
    e.preventDefault();
    const body = {
      budget_inr: form!.budget_inr === "" ? null : Number(form!.budget_inr),
      token_budget: form!.token_budget === "" ? null : Number(form!.token_budget),
      routing_policy: form!.routing_policy,
      blocked_topics: form!.blocked_topics.split(",").map((s) => s.trim()).filter(Boolean),
      cache_enabled: form!.cache_enabled,
      cache_threshold: Number(form!.cache_threshold),
      cache_ttl_s: Number(form!.cache_ttl_s),
    };
    if (await save.run(() => api(`/api/teams/${id}`, { method: "PATCH", body }))) { setSaved(true); reload(); }
  }

  const u = team.usage!;
  return (
    <>
      <header className="page-head">
        <div>
          <p className="crumbs"><Link to="/teams">Teams</Link> /</p>
          <h1>{team.name}</h1>
          <p className="muted">Created {when(team.created_at)} · id <code>{team.id}</code></p>
        </div>
        <Link className="button" to={`/traces?team_id=${team.id}`}>View traces →</Link>
      </header>

      <div className="stats">
        <Stat label={`Spent in ${u.period}`} value={inr(u.spent_inr)} hint={u.budget_inr != null ? `of ${inr(u.budget_inr, 2)}` : "no ₹ limit"} />
        <Stat label="Budget used" value={<BudgetBar used={u.budget_used} />} />
        <Stat label="Tokens this month" value={num(u.tokens)} hint={u.token_budget != null ? `of ${num(u.token_budget)}` : "no token limit"} />
        <Stat label="Active keys" value={num(team.keys?.filter((k) => k.is_active).length)} />
      </div>

      <div className="grid-2 wide-left">
        <Card title="Settings">
          <form className="form" onSubmit={submit}>
            <div className="grid-2 tight">
              <label>Monthly budget (₹)<input type="number" min="0" step="0.0001" value={form.budget_inr} onChange={set("budget_inr")} placeholder="no limit" /></label>
              <label>Monthly token budget<input type="number" min="0" value={form.token_budget} onChange={set("token_budget")} placeholder="no limit" /></label>
            </div>
            <label>Routing policy for model "auto"
              <select value={form.routing_policy} onChange={set("routing_policy")}>
                {(meta.data?.routing_policies ?? [form.routing_policy]).map((p) => <option key={p}>{p}</option>)}
              </select>
            </label>
            <label>Blocked topics (comma separated)<input value={form.blocked_topics} onChange={set("blocked_topics")} placeholder="cricket, politics" /></label>
            <fieldset>
              <legend>Semantic cache</legend>
              <label className="check"><input type="checkbox" checked={form.cache_enabled} onChange={(e) => { setForm({ ...form, cache_enabled: e.target.checked }); setSaved(false); }} /> Enabled</label>
              <div className="grid-2 tight">
                <label>Similarity threshold<input type="number" min="0.5" max="1" step="0.005" value={form.cache_threshold} onChange={set("cache_threshold")} /></label>
                <label>Answer lifetime (seconds)<input type="number" min="0" value={form.cache_ttl_s} onChange={set("cache_ttl_s")} /></label>
              </div>
            </fieldset>
            <ErrorBox error={save.error} />
            <div className="row end">
              {saved && <span className="good-text">Saved. Applies on the next request.</span>}
              <button className="primary" disabled={save.busy}>{save.busy ? "Saving…" : "Save settings"}</button>
            </div>
          </form>
        </Card>

        <Card title="API keys" actions={<button onClick={() => setAddingKey(true)}>+ New key</button>}>
          <table>
            <thead><tr><th>Name</th><th>Prefix</th><th className="num">RPM</th><th>Status</th><th /></tr></thead>
            <tbody>{team.keys?.map((k) => <KeyRow key={k.id} k={k} onChange={reload} />)}</tbody>
          </table>
          <p className="muted small">Only the hash of a key is stored. Lost a key? Create a new one and revoke the old one.</p>
        </Card>
      </div>

      {addingKey && <NewKeyModal teamId={team.id} onClose={() => setAddingKey(false)} onCreated={(k) => { setAddingKey(false); setNewKey(k); reload(); }} />}
      {newKey && (
        <Modal title={`Key "${newKey.name}" created`} onClose={() => setNewKey(null)}>
          <SecretOnce value={newKey.api_key} note={newKey.note} />
        </Modal>
      )}
    </>
  );
}

function KeyRow({ k, onChange }: { k: Key; onChange: () => void }) {
  const [rpm, setRpm] = useState(String(k.rpm_limit));
  const { busy, error, run } = useAction();
  const patch = async (body: object) => { if (await run(() => api(`/api/keys/${k.id}`, { method: "PATCH", body }))) onChange(); };
  return (
    <>
      <tr className={k.is_active ? "" : "dim"}>
        <td>{k.name}</td>
        <td><code>{k.prefix}…</code></td>
        <td className="num">
          <input className="inline-num" type="number" min="1" value={rpm} onChange={(e) => setRpm(e.target.value)}
                 onBlur={() => Number(rpm) !== k.rpm_limit && Number(rpm) > 0 && patch({ rpm_limit: Number(rpm) })} aria-label="Requests per minute" />
        </td>
        <td>{k.is_active ? <Badge tone="good">active</Badge> : <Badge tone="bad">revoked</Badge>}</td>
        <td className="num">
          {k.is_active
            ? <button className="danger small" disabled={busy} onClick={() => confirm(`Revoke key "${k.name}"? Apps using it will get 401 on their next request.`) && patch({ is_active: false })}>Revoke</button>
            : <button className="small" disabled={busy} onClick={() => patch({ is_active: true })}>Re-enable</button>}
        </td>
      </tr>
      {error && <tr><td colSpan={5}><ErrorBox error={error} /></td></tr>}
    </>
  );
}

function NewKeyModal({ teamId, onClose, onCreated }: { teamId: string; onClose: () => void; onCreated: (k: NewKey) => void }) {
  const [name, setName] = useState("");
  const [rpm, setRpm] = useState("60");
  const { busy, error, run } = useAction();
  async function submit(e: FormEvent) {
    e.preventDefault();
    const k = await run(() => api<NewKey>(`/api/teams/${teamId}/keys`, { body: { name: name.trim() || "default", rpm_limit: Number(rpm) } }));
    if (k) onCreated(k);
  }
  return (
    <Modal title="New API key" onClose={onClose}>
      <form className="form" onSubmit={submit}>
        <label>Name (which app uses it)<input value={name} onChange={(e) => setName(e.target.value)} placeholder="refund-bot" autoFocus /></label>
        <label>Rate limit (requests / min)<input type="number" min="1" value={rpm} onChange={(e) => setRpm(e.target.value)} /></label>
        <ErrorBox error={error} />
        <div className="row end"><button type="button" className="ghost" onClick={onClose}>Cancel</button><button className="primary" disabled={busy}>Create key</button></div>
      </form>
    </Modal>
  );
}
