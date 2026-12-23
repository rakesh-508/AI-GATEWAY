import { useEffect, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { api, type Dataset, type Meta, type Prompt, type Run } from "../api";
import { Badge, Card, Empty, ErrorBox, Modal, inr, ms, pct, useAction, useApi, when } from "../components/ui";

const STATUS_TONE = { queued: "neutral", running: "info", done: "good", failed: "bad" } as const;

const EXAMPLE_CASES = JSON.stringify([
  { variables: { order_id: "1042", complaint: "Food arrived cold" }, expected: "APPROVE" },
  { variables: { order_id: "1044", complaint: "Delivered 3 days ago, bad taste" }, expected: "REJECT" },
], null, 2);

export default function EvalsPage() {
  const runs = useApi<{ data: Run[] }>("/api/evals/runs", 5_000);
  const prompts = useApi<{ data: Prompt[] }>("/api/prompts");
  const [selected, setSelected] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [newDataset, setNewDataset] = useState(false);
  const promptName = (id: string) => prompts.data?.data.find((p) => p.id === id)?.name ?? id.slice(0, 8);

  useEffect(() => { if (!selected && runs.data?.data.length) setSelected(runs.data.data[0].id); }, [runs.data, selected]);

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Evals</h1>
          <p className="muted">Run a dataset against prompt versions × models through the real gateway (cache off), then promote the winner. Needs the eval worker running.</p>
        </div>
        <div className="row">
          <button onClick={() => setNewDataset(true)}>+ New dataset</button>
          <button className="primary" onClick={() => setStarting(true)}>▶ New run</button>
        </div>
      </header>
      <ErrorBox error={runs.error} />
      <div className="grid-2 narrow-left">
        <Card title="Runs">
          {runs.data?.data.length ? (
            <ul className="pick-list">
              {runs.data.data.map((r) => (
                <li key={r.id}>
                  <button className={r.id === selected ? "on" : ""} onClick={() => setSelected(r.id)}>
                    <strong>{promptName(r.prompt_id)}</strong>
                    <span className="muted small">v{r.versions.join(", v")} · {r.models.length} models · {when(r.created_at)}</span>
                    <Badge tone={STATUS_TONE[r.status]}>{r.status}</Badge>
                  </button>
                </li>
              ))}
            </ul>
          ) : <Empty>No runs yet.</Empty>}
        </Card>
        {selected ? <RunDetail key={selected} id={selected} promptName={promptName} /> : <Card><Empty>Pick a run.</Empty></Card>}
      </div>
      {starting && <StartRunModal prompts={prompts.data?.data ?? []} onClose={() => setStarting(false)} onStarted={(r) => { setStarting(false); runs.reload(); setSelected(r.id); }} />}
      {newDataset && <NewDatasetModal prompts={prompts.data?.data ?? []} onClose={() => setNewDataset(false)} />}
    </>
  );
}

function RunDetail({ id, promptName }: { id: string; promptName: (id: string) => string }) {
  const [poll, setPoll] = useState(true);
  const { data: run, error, reload } = useApi<Run>(`/api/evals/runs/${id}`, poll ? 3_000 : undefined);
  const [showResults, setShowResults] = useState(false);
  const promote = useAction();
  const [promoted, setPromoted] = useState<string | null>(null);

  useEffect(() => { if (run && (run.status === "done" || run.status === "failed")) setPoll(false); }, [run]);

  if (error) return <ErrorBox error={error} />;
  if (!run) return <Card><p className="muted">Loading…</p></Card>;
  const winner = run.summary?.winner;

  async function doPromote() {
    const r = await promote.run(() => api<{ live_version: number; reason: string }>(`/api/evals/runs/${id}/promote`, { body: {} }));
    if (r) { setPromoted(`v${r.live_version} is now live (${r.reason}).`); reload(); }
  }

  return (
    <div className="stack">
      <Card title={<>Run: {promptName(run.prompt_id)} <Badge tone={STATUS_TONE[run.status]}>{run.status}</Badge></>}
            actions={run.status === "done" && winner && <button className="primary" disabled={promote.busy} onClick={doPromote}>Promote winner (v{winner.version})</button>}>
        <p className="muted small">Started {when(run.started_at)} · finished {when(run.finished_at)} · id <code>{run.id}</code></p>
        {run.error && <ErrorBox error={run.error} />}
        <ErrorBox error={promote.error} />
        {promoted && <p className="good-text">{promoted} Apps asking for this prompt get it on their next request.</p>}
        {run.status === "queued" && <p className="muted">Waiting for the eval worker (<code>python -m tomato.evals.worker</code>)…</p>}
        {run.status === "running" && <p className="muted">Running… calls go through the gateway two at a time.</p>}
        {run.summary?.rows.length ? (
          <table>
            <thead><tr><th>Version</th><th>Model</th><th className="num">Accuracy</th><th className="num">Errors</th><th className="num">p50</th><th className="num">p95</th><th className="num">₹ / case</th><th className="num">Total ₹</th></tr></thead>
            <tbody>
              {run.summary.rows.map((r) => {
                const isWinner = winner?.version === r.version && winner?.model === r.model;
                return (
                  <tr key={`${r.version}-${r.model}`} className={isWinner ? "winner" : ""}>
                    <td><strong>v{r.version}</strong> {isWinner && <Badge tone="good">winner</Badge>}</td>
                    <td><code>{r.model}</code></td>
                    <td className="num"><strong>{pct(r.accuracy)}</strong> <span className="muted small">{r.passed}/{r.cases}</span></td>
                    <td className="num">{r.errors ? <Badge tone="bad">{r.errors}</Badge> : 0}</td>
                    <td className="num">{ms(r.p50_ms)}</td>
                    <td className="num">{ms(r.p95_ms)}</td>
                    <td className="num">{inr(r.cost_per_case_inr)}</td>
                    <td className="num">{inr(r.total_cost_inr)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        ) : null}
        {winner && <p className="muted small">Winner = highest accuracy, then lowest cost, then lowest p95.</p>}
        {run.status === "done" && <button className="ghost" onClick={() => setShowResults(!showResults)}>{showResults ? "Hide" : "Show"} every answer</button>}
      </Card>
      {showResults && <Results id={id} />}
    </div>
  );
}

type Result = { case: number; variables: Record<string, unknown>; expected: string; version: number; model: string; output: string | null; passed: boolean; latency_ms: number | null; cost_inr: number; error: string | null; request_id: string | null };

function Results({ id }: { id: string }) {
  const { data } = useApi<{ data: Result[] }>(`/api/evals/runs/${id}/results`);
  return (
    <Card title="Every answer">
      <table>
        <thead><tr><th>#</th><th>Version</th><th>Model</th><th>Expected</th><th>Output</th><th>Pass</th><th className="num">Latency</th><th>Trace</th></tr></thead>
        <tbody>
          {data?.data.map((r, i) => (
            <tr key={i}>
              <td>{r.case + 1}</td><td>v{r.version}</td><td><code>{r.model}</code></td><td>{r.expected}</td>
              <td className="clip" title={r.output ?? r.error ?? ""}>{r.error ? <span className="bad-text">{r.error}</span> : r.output}</td>
              <td>{r.passed ? <Badge tone="good">✓</Badge> : <Badge tone="bad">✗</Badge>}</td>
              <td className="num">{ms(r.latency_ms)}</td>
              <td>{r.request_id && <Link to={`/traces?id=${r.request_id}`}>open</Link>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Card>
  );
}

function StartRunModal({ prompts, onClose, onStarted }: { prompts: Prompt[]; onClose: () => void; onStarted: (r: Run) => void }) {
  const meta = useApi<Meta>("/api/meta");
  const [promptId, setPromptId] = useState(prompts[0]?.id ?? "");
  const prompt = prompts.find((p) => p.id === promptId);
  const datasets = useApi<{ data: Dataset[] }>(prompt ? `/api/evals/datasets?team_id=${prompt.team_id}` : null);
  const [datasetId, setDatasetId] = useState("");
  const [versions, setVersions] = useState<number[]>([]);
  const [models, setModels] = useState<string[]>(["groq/gpt-oss-20b", "gemini/flash-lite"]);
  const { busy, error, run } = useAction();

  useEffect(() => { setVersions(prompt?.versions.map((v) => v.version) ?? []); }, [prompt]);
  useEffect(() => { if (datasets.data?.data.length) setDatasetId(datasets.data.data[0].id); }, [datasets.data]);

  const toggle = <T,>(list: T[], x: T) => (list.includes(x) ? list.filter((y) => y !== x) : [...list, x]);
  const dataset = datasets.data?.data.find((d) => d.id === datasetId);
  const calls = (dataset?.cases.length ?? 0) * versions.length * models.length;

  async function submit(e: FormEvent) {
    e.preventDefault();
    const r = await run(() => api<Run>("/api/evals/runs", { body: { prompt_id: promptId, dataset_id: datasetId, versions, models } }));
    if (r) onStarted(r);
  }

  return (
    <Modal title="New eval run" onClose={onClose}>
      <form className="form" onSubmit={submit}>
        <label>Prompt<select value={promptId} onChange={(e) => setPromptId(e.target.value)}>{prompts.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select></label>
        <label>Dataset (same team)
          <select value={datasetId} onChange={(e) => setDatasetId(e.target.value)}>
            {datasets.data?.data.map((d) => <option key={d.id} value={d.id}>{d.name} ({d.cases.length} cases, {d.scorer.type})</option>)}
          </select>
        </label>
        {datasets.data && !datasets.data.data.length && <p className="warn-text">This team has no datasets yet. Create one first.</p>}
        <fieldset><legend>Versions</legend>
          {prompt?.versions.map((v) => <label key={v.version} className="check"><input type="checkbox" checked={versions.includes(v.version)} onChange={() => setVersions(toggle(versions, v.version))} /> v{v.version} {v.notes && <span className="muted small">{v.notes}</span>}</label>)}
        </fieldset>
        <fieldset><legend>Models</legend>
          {meta.data?.models.map((m) => <label key={m.name} className="check"><input type="checkbox" checked={models.includes(m.name)} onChange={() => setModels(toggle(models, m.name))} /> <code>{m.name}</code></label>)}
        </fieldset>
        <p className="muted small">{calls} gateway calls ({dataset?.cases.length ?? 0} cases × {versions.length} versions × {models.length} models).</p>
        <ErrorBox error={error} />
        <div className="row end"><button type="button" className="ghost" onClick={onClose}>Cancel</button><button className="primary" disabled={busy || !datasetId || !versions.length || !models.length}>Start run</button></div>
      </form>
    </Modal>
  );
}

function NewDatasetModal({ prompts, onClose }: { prompts: Prompt[]; onClose: () => void }) {
  const teams = [...new Set(prompts.map((p) => p.team_id))];
  const [teamId, setTeamId] = useState(teams[0] ?? "");
  const [name, setName] = useState("");
  const [scorer, setScorer] = useState("starts_with");
  const [field, setField] = useState("");
  const [cases, setCases] = useState(EXAMPLE_CASES);
  const [done, setDone] = useState(false);
  const { busy, error, run, setError } = useAction();
  async function submit(e: FormEvent) {
    e.preventDefault();
    let parsed;
    try { parsed = JSON.parse(cases); } catch { setError("Cases must be valid JSON."); return; }
    const body = { team_id: teamId, name, scorer: scorer === "json_field" ? { type: scorer, field } : { type: scorer }, cases: parsed };
    if (await run(() => api("/api/evals/datasets", { body }))) setDone(true);
  }
  if (done) return <Modal title="Dataset created" onClose={onClose}><p className="good-text">Saved. Pick it in "New run".</p></Modal>;
  return (
    <Modal title="New dataset" onClose={onClose}>
      <form className="form" onSubmit={submit}>
        <label>Team (of a prompt)
          <select value={teamId} onChange={(e) => setTeamId(e.target.value)}>
            {teams.map((t) => <option key={t} value={t}>{prompts.filter((p) => p.team_id === t).map((p) => p.name).join(", ")} ({t.slice(0, 8)})</option>)}
          </select>
        </label>
        <label>Name<input value={name} onChange={(e) => setName(e.target.value)} placeholder="refund-cases" required /></label>
        <div className="grid-2 tight">
          <label>Scorer<select value={scorer} onChange={(e) => setScorer(e.target.value)}>{["exact", "contains", "starts_with", "json_field"].map((s) => <option key={s}>{s}</option>)}</select></label>
          {scorer === "json_field" && <label>JSON field<input value={field} onChange={(e) => setField(e.target.value)} placeholder="decision" required /></label>}
        </div>
        <label>Cases (JSON: variables for the prompt + the expected answer)<textarea rows={9} value={cases} onChange={(e) => setCases(e.target.value)} spellCheck={false} /></label>
        <ErrorBox error={error} />
        <div className="row end"><button type="button" className="ghost" onClick={onClose}>Cancel</button><button className="primary" disabled={busy || !teamId}>Create</button></div>
      </form>
    </Modal>
  );
}
