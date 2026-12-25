import { useEffect, useState, type FormEvent } from "react";
import { api, type Meta, type Team } from "../api";
import { Badge, Card, Empty, ErrorBox, Modal, inr, ms, pct, useAction, useApi, when } from "../components/ui";

// What GET /api/ab-tests returns (see backend traces/ab_report.py)
type Arm = {
  model: string; requests: number; p50_ms: number | null; p95_ms: number | null; errors: number; error_rate: number | null;
  cost_per_request_inr: number | null; spend_inr: number; tokens_per_request: number | null; fallback_rate: number | null;
  feedback: number; thumbs_up: number; thumbs_up_rate: number | null;
};
type Verdict = {
  decision: "collecting_data" | "keep_control" | "switch_to_variant" | "no_clear_winner"; summary: string;
  error_rate_p_value?: number; thumbs_up_p_value?: number | null; cost_change_pct?: number | null; p50_latency_change_pct?: number | null;
};
type Experiment = {
  id: string; team_id: string; name: string; status: "running" | "stopped"; control_model: string; variant_model: string;
  variant_percent: number; created_at: string; stopped_at: string | null; arms: { control: Arm; variant: Arm }; verdict: Verdict;
};

const DECISION = {
  collecting_data: { tone: "neutral", label: "collecting data" },
  keep_control: { tone: "info", label: "keep control" },
  switch_to_variant: { tone: "good", label: "switch to variant" },
  no_clear_winner: { tone: "warn", label: "no clear winner" },
} as const;

export default function ExperimentsPage() {
  const tests = useApi<{ data: Experiment[] }>("/api/ab-tests", 5_000);
  const teams = useApi<{ data: Team[] }>("/api/teams");
  const [selected, setSelected] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const teamName = (id: string) => teams.data?.data.find((t) => t.id === id)?.name ?? id.slice(0, 8);

  useEffect(() => { if (!selected && tests.data?.data.length) setSelected(tests.data.data[0].id); }, [tests.data, selected]);
  const current = tests.data?.data.find((t) => t.id === selected);

  return (
    <>
      <header className="page-head">
        <div>
          <h1>A/B experiments</h1>
          <p className="muted">Split a team's <code>"model": "auto"</code> traffic between two models, on real users. Each conversation (or <code>user</code>) sticks to one arm. Apps send 👍/👎 to <code>POST /v1/feedback</code>.</p>
        </div>
        <button className="primary" onClick={() => setStarting(true)}>▶ New experiment</button>
      </header>
      <ErrorBox error={tests.error} />
      <div className="grid-2 narrow-left">
        <Card title="Experiments">
          {tests.data?.data.length ? (
            <ul className="pick-list">
              {tests.data.data.map((t) => (
                <li key={t.id}>
                  <button className={t.id === selected ? "on" : ""} onClick={() => setSelected(t.id)}>
                    <strong>{t.name}</strong>
                    <span className="muted small">{teamName(t.team_id)} · {when(t.created_at)}</span>
                    <Badge tone={t.status === "running" ? "info" : "neutral"}>{t.status}</Badge>
                  </button>
                </li>
              ))}
            </ul>
          ) : <Empty>No experiments yet.</Empty>}
        </Card>
        {current ? <Detail test={current} team={teamName(current.team_id)} onChanged={tests.reload} /> : <Card><Empty>Pick an experiment.</Empty></Card>}
      </div>
      {starting && <StartModal teams={teams.data?.data ?? []} onClose={() => setStarting(false)}
                               onStarted={(t) => { setStarting(false); tests.reload(); setSelected(t.id); }} />}
    </>
  );
}

function Detail({ test, team, onChanged }: { test: Experiment; team: string; onChanged: () => void }) {
  const stop = useAction();
  const { control, variant } = test.arms;
  const v = test.verdict;
  const rows: [string, (a: Arm) => React.ReactNode][] = [
    ["Model", (a) => <code>{a.model}</code>],
    ["Requests", (a) => a.requests],
    ["p50 latency", (a) => ms(a.p50_ms)],
    ["p95 latency", (a) => ms(a.p95_ms)],
    ["Error rate", (a) => (a.error_rate === null ? "–" : `${pct(a.error_rate)} (${a.errors})`)],
    ["Fell back", (a) => (a.fallback_rate === null ? "–" : pct(a.fallback_rate))],
    ["₹ / request", (a) => inr(a.cost_per_request_inr)],
    ["Total spend", (a) => inr(a.spend_inr)],
    ["Tokens / request", (a) => a.tokens_per_request ?? "–"],
    ["👍 rate", (a) => (a.thumbs_up_rate === null ? "–" : `${pct(a.thumbs_up_rate)} of ${a.feedback}`)],
  ];

  async function doStop() {
    if (await stop.run(() => api(`/api/ab-tests/${test.id}/stop`, { body: {} }))) onChanged();
  }

  return (
    <Card title={<>{test.name} <Badge tone={test.status === "running" ? "info" : "neutral"}>{test.status}</Badge></>}
          actions={test.status === "running" && <button disabled={stop.busy} onClick={doStop}>■ Stop</button>}>
      <p className="muted small">Team <strong>{team}</strong> · {100 - test.variant_percent}% control / {test.variant_percent}% variant ·
        started {when(test.created_at)}{test.stopped_at && <> · stopped {when(test.stopped_at)}</>}</p>
      <ErrorBox error={stop.error} />
      <table>
        <thead><tr><th></th><th className="num">Control</th><th className="num">Variant</th></tr></thead>
        <tbody>
          {rows.map(([label, f]) => <tr key={label}><td>{label}</td><td className="num">{f(control)}</td><td className="num">{f(variant)}</td></tr>)}
        </tbody>
      </table>
      <h3>Verdict <Badge tone={DECISION[v.decision].tone}>{DECISION[v.decision].label}</Badge></h3>
      <p>{v.summary}</p>
      {v.error_rate_p_value !== undefined && (
        <p className="muted small">p-value errors {v.error_rate_p_value}{v.thumbs_up_p_value != null && <> · p-value 👍 {v.thumbs_up_p_value}</>} ·
          a difference counts when p &lt; 0.05 (less than a 5% chance it is luck).</p>
      )}
      {test.status === "running" && <p className="muted small">The control plane only measures. To adopt the variant, stop the test and put that model first in the team's routing.</p>}
    </Card>
  );
}

function StartModal({ teams, onClose, onStarted }: { teams: Team[]; onClose: () => void; onStarted: (t: Experiment) => void }) {
  const meta = useApi<Meta>("/api/meta");
  const models = meta.data?.models.map((m) => m.name) ?? [];
  const [teamId, setTeamId] = useState(teams.find((t) => !t.name.startsWith("eval-"))?.id ?? teams[0]?.id ?? "");
  const [name, setName] = useState("cheaper-model");
  const [control, setControl] = useState("groq/gpt-oss-20b");
  const [variant, setVariant] = useState("gemini/flash-lite");
  const [percent, setPercent] = useState(50);
  const { busy, error, run } = useAction();

  async function submit(e: FormEvent) {
    e.preventDefault();
    const body = { team_id: teamId, name, control_model: control, variant_model: variant, variant_percent: percent };
    const t = await run(() => api<Experiment>("/api/ab-tests", { body }));
    if (t) onStarted(t);
  }

  return (
    <Modal title="New A/B experiment" onClose={onClose}>
      <form className="form" onSubmit={submit}>
        <label>Team<select value={teamId} onChange={(e) => setTeamId(e.target.value)}>{teams.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}</select></label>
        <label>Name<input value={name} onChange={(e) => setName(e.target.value)} pattern="[a-z0-9][a-z0-9_-]*" required /></label>
        <div className="grid-2 tight">
          <label>Control (today's model)<select value={control} onChange={(e) => setControl(e.target.value)}>{models.map((m) => <option key={m}>{m}</option>)}</select></label>
          <label>Variant (candidate)<select value={variant} onChange={(e) => setVariant(e.target.value)}>{models.map((m) => <option key={m}>{m}</option>)}</select></label>
        </div>
        <label>Variant share: {percent}%<input type="range" min={1} max={99} value={percent} onChange={(e) => setPercent(Number(e.target.value))} /></label>
        <p className="muted small">Only requests with <code>"model": "auto"</code> (or an unknown model) take part; a named model is always respected. If the arm's model fails, the normal fallback still answers.</p>
        <ErrorBox error={error} />
        <div className="row end"><button type="button" className="ghost" onClick={onClose}>Cancel</button><button className="primary" disabled={busy || !teamId || control === variant}>Start</button></div>
      </form>
    </Modal>
  );
}
