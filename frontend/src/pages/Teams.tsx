import { useState, type FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, type Meta, type NewKey, type Team } from "../api";
import { Badge, Card, Empty, ErrorBox, Modal, SecretOnce, inr, num, useAction, useApi } from "../components/ui";

export function BudgetBar({ used }: { used: number | null | undefined }) {
  if (used == null) return <span className="muted">no limit</span>;
  const tone = used >= 1 ? "bad" : used >= 0.8 ? "warn" : "good";
  return (
    <div className="budget">
      <div className={`bar ${tone}`}><span style={{ width: `${Math.min(100, Math.max(1, used * 100))}%` }} /></div>
      <small>{(used * 100).toFixed(used < 0.1 ? 2 : 0)}%</small>
    </div>
  );
}

export default function TeamsPage() {
  const { data, error, reload } = useApi<{ data: Team[] }>("/api/teams");
  const [creating, setCreating] = useState(false);
  const [created, setCreated] = useState<(Team & { key: NewKey }) | null>(null);
  const navigate = useNavigate();

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Teams & keys</h1>
          <p className="muted">Each team gets keys, a monthly budget, rate limits, blocked topics and a routing policy. Changes apply on the next request.</p>
        </div>
        <button className="primary" onClick={() => setCreating(true)}>+ New team</button>
      </header>
      <ErrorBox error={error} />
      <Card>
        {data?.data.length ? (
          <table className="clickable">
            <thead>
              <tr><th>Team</th><th>Policy</th><th className="num">Keys</th><th className="num">Spent this month</th><th className="num">Budget</th><th>Used</th><th>Blocked topics</th></tr>
            </thead>
            <tbody>
              {data.data.map((t) => (
                <tr key={t.id} onClick={() => navigate(`/teams/${t.id}`)}>
                  <td><Link to={`/teams/${t.id}`} onClick={(e) => e.stopPropagation()}>{t.name}</Link></td>
                  <td><Badge tone="info">{t.routing_policy}</Badge></td>
                  <td className="num">{num(t.active_keys)}</td>
                  <td className="num">{inr(t.usage?.spent_inr)}</td>
                  <td className="num">{t.budget_inr == null ? "–" : inr(t.budget_inr, 2)}</td>
                  <td><BudgetBar used={t.usage?.budget_used} /></td>
                  <td>{t.blocked_topics.length ? t.blocked_topics.join(", ") : <span className="muted">none</span>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : <Empty>No teams yet. Create the first one.</Empty>}
      </Card>

      {creating && (
        <CreateTeamModal
          onClose={() => setCreating(false)}
          onCreated={(t) => { setCreating(false); setCreated(t); reload(); }}
        />
      )}
      {created && (
        <Modal title={`Team "${created.name}" created`} onClose={() => setCreated(null)}>
          <p>Its first API key (<code>{created.key.name}</code>, {created.key.rpm_limit} requests/min):</p>
          <SecretOnce value={created.key.api_key} note={created.key.note} />
          <div className="row end"><button className="primary" onClick={() => navigate(`/teams/${created.id}`)}>Open team</button></div>
        </Modal>
      )}
    </>
  );
}

function CreateTeamModal({ onClose, onCreated }: { onClose: () => void; onCreated: (t: Team & { key: NewKey }) => void }) {
  const meta = useApi<Meta>("/api/meta");
  const { busy, error, run } = useAction();
  const [form, setForm] = useState({ name: "", budget_inr: "", rpm_limit: "60", routing_policy: "cheapest", blocked_topics: "" });
  const set = (k: keyof typeof form) => (e: { target: { value: string } }) => setForm({ ...form, [k]: e.target.value });

  async function submit(e: FormEvent) {
    e.preventDefault();
    const team = await run(() => api<Team & { key: NewKey }>("/api/teams", {
      body: {
        name: form.name.trim(),
        rpm_limit: Number(form.rpm_limit) || undefined,
        routing_policy: form.routing_policy,
        ...(form.budget_inr ? { budget_inr: Number(form.budget_inr) } : {}),
        blocked_topics: form.blocked_topics.split(",").map((s) => s.trim()).filter(Boolean),
      },
    }));
    if (team) onCreated(team);
  }

  return (
    <Modal title="New team" onClose={onClose}>
      <form className="form" onSubmit={submit}>
        <label>Name<input value={form.name} onChange={set("name")} placeholder="food-delivery" required autoFocus /></label>
        <div className="grid-2 tight">
          <label>Monthly budget (₹)<input type="number" min="0" step="0.01" value={form.budget_inr} onChange={set("budget_inr")} placeholder="no limit" /></label>
          <label>Rate limit (requests / min, first key)<input type="number" min="1" value={form.rpm_limit} onChange={set("rpm_limit")} /></label>
        </div>
        <label>Routing policy (for model "auto")
          <select value={form.routing_policy} onChange={set("routing_policy")}>
            {(meta.data?.routing_policies ?? ["cheapest"]).map((p) => <option key={p}>{p}</option>)}
          </select>
        </label>
        <label>Blocked topics (comma separated)<input value={form.blocked_topics} onChange={set("blocked_topics")} placeholder="cricket, politics" /></label>
        <ErrorBox error={error} />
        <div className="row end">
          <button type="button" className="ghost" onClick={onClose}>Cancel</button>
          <button className="primary" disabled={busy || !form.name.trim()}>{busy ? "Creating…" : "Create team + key"}</button>
        </div>
      </form>
    </Modal>
  );
}
