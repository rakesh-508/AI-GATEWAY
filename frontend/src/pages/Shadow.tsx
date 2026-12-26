import { useEffect, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { api, type Meta, type Team } from "../api";
import { Badge, Card, Empty, ErrorBox, Modal, Stat, inr, ms, pct, useAction, useApi, when } from "../components/ui";

// What GET /api/shadow-tests returns (see backend traces/shadow_report.py)
type Summary = {
  copies: number; answered: number; errors: number; error_rate: number | null; agreement_rate: number | null;
  exact_match_rate: number | null; avg_similarity: number | null; avg_text_similarity: number | null;
  latency_ms: { primary_p50: number | null; primary_p95: number | null; candidate_p50: number | null; candidate_p95: number | null };
  cost_inr: { primary: number | null; candidate: number | null };
  tokens_per_request: { primary: number | null; candidate: number | null };
  cost_change_pct: number | null; p50_change_pct: number | null; shadow_spend_inr: number | null;
};
type Disagreement = { request_id: string; created_at: string; primary_model: string; similarity: number | null; text_similarity: number | null; primary_preview: string | null; candidate_preview: string | null };
type ShadowTest = {
  id: string; team_id: string; name: string; status: "running" | "stopped"; candidate_model: string; sample_percent: number;
  created_at: string; stopped_at: string | null; summary: Summary;
  by_primary_model: { model: string; copies: number; agreement_rate: number | null }[];
  errors: Record<string, number>; disagreements: Disagreement[];
  verdict: { decision: "collecting_data" | "not_ready" | "needs_review" | "looks_good"; summary: string };
};

const DECISION = {
  collecting_data: { tone: "neutral", label: "collecting data" },
  not_ready: { tone: "bad", label: "not ready" },
  needs_review: { tone: "warn", label: "needs review" },
  looks_good: { tone: "good", label: "looks good" },
} as const;

const change = (p: number | null) => (p === null ? "–" : `${p > 0 ? "+" : ""}${p}%`);

export default function ShadowPage() {
  const tests = useApi<{ data: ShadowTest[] }>("/api/shadow-tests", 5_000);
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
          <h1>Shadow tests</h1>
          <p className="muted">Copy a share of a team's real requests to a candidate model, in the background. Users only ever get production's answer; the copies are never billed to the team. Then compare: does the candidate say the same thing, faster, cheaper?</p>
        </div>
        <button className="primary" onClick={() => setStarting(true)}>▶ New shadow test</button>
      </header>
      <ErrorBox error={tests.error} />
      <div className="grid-2 narrow-left">
        <Card title="Shadow tests">
          {tests.data?.data.length ? (
            <ul className="pick-list">
              {tests.data.data.map((t) => (
                <li key={t.id}>
                  <button className={t.id === selected ? "on" : ""} onClick={() => setSelected(t.id)}>
                    <strong>{t.name}</strong>
                    <span className="muted small">{teamName(t.team_id)} · {t.candidate_model} · {when(t.created_at)}</span>
                    <Badge tone={t.status === "running" ? "info" : "neutral"}>{t.status}</Badge>
                  </button>
                </li>
              ))}
            </ul>
          ) : <Empty>No shadow tests yet.</Empty>}
        </Card>
        {current ? <Detail test={current} team={teamName(current.team_id)} onChanged={tests.reload} /> : <Card><Empty>Pick a shadow test.</Empty></Card>}
      </div>
      {starting && <StartModal teams={teams.data?.data ?? []} onClose={() => setStarting(false)}
                               onStarted={(t) => { setStarting(false); tests.reload(); setSelected(t.id); }} />}
    </>
  );
}

function Detail({ test, team, onChanged }: { test: ShadowTest; team: string; onChanged: () => void }) {
  const stop = useAction();
  const s = test.summary;
  const v = test.verdict;

  async function doStop() {
    if (await stop.run(() => api(`/api/shadow-tests/${test.id}/stop`, { body: {} }))) onChanged();
  }

  return (
    <div className="stack">
      <Card title={<>{test.name} <Badge tone={test.status === "running" ? "info" : "neutral"}>{test.status}</Badge></>}
            actions={test.status === "running" && <button disabled={stop.busy} onClick={doStop}>■ Stop</button>}>
        <p className="muted small">Team <strong>{team}</strong> · candidate <code>{test.candidate_model}</code> · copies {test.sample_percent}% of requests ·
          started {when(test.created_at)}{test.stopped_at && <> · stopped {when(test.stopped_at)}</>}</p>
        <ErrorBox error={stop.error} />
        <div className="stats">
          <Stat label="Copies answered" value={`${s.answered} / ${s.copies}`} hint={s.errors ? `${s.errors} failed` : "no failures"} tone={s.errors ? "warn" : undefined} />
          <Stat label="Agrees with production" value={pct(s.agreement_rate)} hint={`exact ${pct(s.exact_match_rate)}`} />
          <Stat label="Cost vs production" value={change(s.cost_change_pct)} tone={s.cost_change_pct !== null && s.cost_change_pct < 0 ? "good" : undefined} />
          <Stat label="p50 vs production" value={change(s.p50_change_pct)} tone={s.p50_change_pct !== null && s.p50_change_pct < 0 ? "good" : undefined} />
        </div>
        <table>
          <thead><tr><th></th><th className="num">Production</th><th className="num">Candidate</th></tr></thead>
          <tbody>
            <tr><td>p50 latency</td><td className="num">{ms(s.latency_ms.primary_p50)}</td><td className="num">{ms(s.latency_ms.candidate_p50)}</td></tr>
            <tr><td>p95 latency</td><td className="num">{ms(s.latency_ms.primary_p95)}</td><td className="num">{ms(s.latency_ms.candidate_p95)}</td></tr>
            <tr><td>₹ on these requests</td><td className="num">{inr(s.cost_inr.primary)}</td><td className="num">{inr(s.cost_inr.candidate)}</td></tr>
            <tr><td>Tokens / request</td><td className="num">{s.tokens_per_request.primary ?? "–"}</td><td className="num">{s.tokens_per_request.candidate ?? "–"}</td></tr>
          </tbody>
        </table>
        <p className="muted small">Similarity: meaning {s.avg_similarity ?? "– (no embedder)"} · wording {s.avg_text_similarity ?? "–"} ·
          "agrees" = same text, or meaning ≥ 0.90 (wording ≥ 0.70 without embeddings) · the copies cost the platform {inr(s.shadow_spend_inr)}, not the team.
          {Object.keys(test.errors).length > 0 && <> · failures: {Object.entries(test.errors).map(([k, n]) => `${k} ${n}`).join(", ")}</>}</p>
        <h3>Verdict <Badge tone={DECISION[v.decision].tone}>{DECISION[v.decision].label}</Badge></h3>
        <p>{v.summary}</p>
      </Card>
      {test.by_primary_model.length > 1 && (
        <Card title="By production model">
          <table>
            <thead><tr><th>Production model</th><th className="num">Copies</th><th className="num">Agreement</th></tr></thead>
            <tbody>{test.by_primary_model.map((m) => <tr key={m.model}><td><code>{m.model}</code></td><td className="num">{m.copies}</td><td className="num">{pct(m.agreement_rate)}</td></tr>)}</tbody>
          </table>
        </Card>
      )}
      <Card title="Biggest disagreements (read these before switching)">
        {test.disagreements.length ? (
          <table>
            <thead><tr><th>Production said</th><th>Candidate said</th><th className="num">Meaning</th><th className="num">Wording</th><th>Trace</th></tr></thead>
            <tbody>
              {test.disagreements.map((d) => (
                <tr key={d.request_id}>
                  <td className="clip" title={d.primary_preview ?? ""}>{d.primary_preview}</td>
                  <td className="clip" title={d.candidate_preview ?? ""}>{d.candidate_preview}</td>
                  <td className="num">{d.similarity ?? "–"}</td><td className="num">{d.text_similarity ?? "–"}</td>
                  <td><Link to={`/traces?id=${d.request_id}`}>open</Link></td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : <Empty>No disagreements so far.</Empty>}
      </Card>
    </div>
  );
}

function StartModal({ teams, onClose, onStarted }: { teams: Team[]; onClose: () => void; onStarted: (t: ShadowTest) => void }) {
  const meta = useApi<Meta>("/api/meta");
  const models = meta.data?.models.map((m) => m.name) ?? [];
  const [teamId, setTeamId] = useState(teams.find((t) => !t.name.startsWith("eval-"))?.id ?? teams[0]?.id ?? "");
  const [name, setName] = useState("try-candidate");
  const [candidate, setCandidate] = useState("gemini/flash-lite");
  const [percent, setPercent] = useState(10);
  const { busy, error, run } = useAction();

  async function submit(e: FormEvent) {
    e.preventDefault();
    const body = { team_id: teamId, name, candidate_model: candidate, sample_percent: percent };
    const t = await run(() => api<ShadowTest>("/api/shadow-tests", { body }));
    if (t) onStarted(t);
  }

  return (
    <Modal title="New shadow test" onClose={onClose}>
      <form className="form" onSubmit={submit}>
        <label>Team<select value={teamId} onChange={(e) => setTeamId(e.target.value)}>{teams.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}</select></label>
        <label>Name<input value={name} onChange={(e) => setName(e.target.value)} pattern="[a-z0-9][a-z0-9_-]*" required /></label>
        <label>Candidate model<select value={candidate} onChange={(e) => setCandidate(e.target.value)}>{models.map((m) => <option key={m}>{m}</option>)}</select></label>
        <label>Copy {percent}% of requests<input type="range" min={1} max={100} value={percent} onChange={(e) => setPercent(Number(e.target.value))} /></label>
        <p className="muted small">Copied: non-stream requests without tools, after the real answer. Not copied: streams, tool calls, cache hits, eval runs, and requests the candidate already answered. Copies use the provider's quota, so keep the share small on free tiers.</p>
        <ErrorBox error={error} />
        <div className="row end"><button type="button" className="ghost" onClick={onClose}>Cancel</button><button className="primary" disabled={busy || !teamId}>Start</button></div>
      </form>
    </Modal>
  );
}
