import { useMemo, useState } from "react";
import { Bar, BarChart, CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import type { Bucket, Dashboard, Team } from "../api";
import { Card, Empty, ErrorBox, Stat, inr, ms, num, pct, shortTime, useApi } from "../components/ui";

const WINDOWS = [
  { minutes: 15, label: "15 min" },
  { minutes: 60, label: "1 hour" },
  { minutes: 360, label: "6 hours" },
  { minutes: 1440, label: "24 hours" },
  { minutes: 10080, label: "7 days" },
];

const C = { p50: "#2563eb", p95: "#e23b2e", requests: "#64748b", errors: "#e23b2e", spend: "#0f766e" };

/** The API only returns buckets that had traffic; charts need the empty ones too (as zeros). */
function fillBuckets(rows: Bucket[], minutes: number, bucketS: number) {
  const byTime = new Map(rows.map((r) => [new Date(r.bucket).getTime(), r]));
  const step = bucketS * 1000;
  const end = Math.floor(Date.now() / step) * step;
  const points = [];
  for (let t = end - Math.ceil((minutes * 60_000) / step) * step + step; t <= end; t += step) {
    const r = byTime.get(t);
    points.push({
      t, label: minutes > 1440 ? new Date(t).toLocaleDateString("en-IN", { day: "2-digit", month: "short" }) + " " + shortTime(new Date(t).toISOString()) : shortTime(new Date(t).toISOString()),
      requests: r?.requests ?? 0, p50: r ? Math.round(r.p50_ms) : null, p95: r ? Math.round(r.p95_ms) : null,
      errors: r ? Math.round(r.error_rate * r.requests) : 0, spend: r?.spend_inr ?? 0,
    });
  }
  return points;
}

export default function DashboardPage() {
  const [minutes, setMinutes] = useState(60);
  const [teamId, setTeamId] = useState("");
  const teams = useApi<{ data: Team[] }>("/api/teams");
  const path = `/api/dashboard?minutes=${minutes}${teamId ? `&team_id=${teamId}` : ""}`;
  const { data, error, loading } = useApi<Dashboard>(path, 10_000);

  const points = useMemo(() => (data ? fillBuckets(data.timeseries, data.window_minutes, data.bucket_seconds) : []), [data]);
  const s = data?.summary;
  const overheadOk = s?.p95_overhead_ms == null || s.p95_overhead_ms < 50;

  return (
    <>
      <header className="page-head">
        <div>
          <h1>Dashboard</h1>
          <p className="muted">Every gateway request, from the traces table. Refreshes every 10 s{loading ? " · updating…" : ""}.</p>
        </div>
        <div className="row">
          <select value={teamId} onChange={(e) => setTeamId(e.target.value)} aria-label="Team">
            <option value="">All teams</option>
            {teams.data?.data.map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
          </select>
          <div className="segmented" role="group" aria-label="Time window">
            {WINDOWS.map((w) => (
              <button key={w.minutes} className={w.minutes === minutes ? "on" : ""} onClick={() => setMinutes(w.minutes)}>{w.label}</button>
            ))}
          </div>
        </div>
      </header>
      <ErrorBox error={error} />

      <div className="stats">
        <Stat label="Requests" value={num(s?.requests)} />
        <Stat label="Latency p50" value={ms(s?.p50_ms)} />
        <Stat label="Latency p95" value={ms(s?.p95_ms)} hint="95% of requests were faster" />
        <Stat label="Gateway overhead p95" value={ms(s?.p95_overhead_ms)} hint="target < 50 ms" tone={overheadOk ? "good" : "bad"} />
        <Stat label="Error rate" value={pct(s?.error_rate)} hint="5xx + 429" tone={(s?.error_rate ?? 0) > 0.05 ? "bad" : undefined} />
        <Stat label="Cache hit rate" value={pct(s?.cache_hit_rate)} />
        <Stat label="Fallback rate" value={pct(s?.fallback_rate)} hint="answered by a backup model" />
        <Stat label="Spend" value={inr(s?.spend_inr)} />
      </div>

      <div className="grid-2">
        <Card title="Latency (p50 / p95)">
          {s?.requests ? (
            <ResponsiveContainer width="100%" height={240}>
              <LineChart data={points} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
                <CartesianGrid stroke="var(--grid)" vertical={false} />
                <XAxis dataKey="label" tick={{ fontSize: 11 }} minTickGap={24} />
                <YAxis tick={{ fontSize: 11 }} tickFormatter={(v) => ms(v)} width={56} />
                <Tooltip formatter={(v) => ms(Number(v))} />
                <Legend />
                <Line type="monotone" dataKey="p50" name="p50" stroke={C.p50} dot={false} strokeWidth={2} connectNulls />
                <Line type="monotone" dataKey="p95" name="p95" stroke={C.p95} dot={false} strokeWidth={2} connectNulls />
              </LineChart>
            </ResponsiveContainer>
          ) : <Empty>No requests in this window yet.</Empty>}
        </Card>
        <Card title="Traffic and errors">
          {s?.requests ? (
            <ResponsiveContainer width="100%" height={240}>
              <BarChart data={points} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
                <CartesianGrid stroke="var(--grid)" vertical={false} />
                <XAxis dataKey="label" tick={{ fontSize: 11 }} minTickGap={24} />
                <YAxis tick={{ fontSize: 11 }} allowDecimals={false} width={40} />
                <Tooltip />
                <Legend />
                <Bar dataKey="requests" name="requests" stackId="a" fill={C.requests} />
                <Bar dataKey="errors" name="errors" stackId="b" fill={C.errors} />
              </BarChart>
            </ResponsiveContainer>
          ) : <Empty>No requests in this window yet.</Empty>}
        </Card>
      </div>

      <div className="grid-2">
        <Card title="Spend by team">
          {data?.spend_by_team.length ? (
            <table>
              <thead><tr><th>Team</th><th className="num">Requests</th><th className="num">Tokens</th><th className="num">Spend</th><th>Share</th></tr></thead>
              <tbody>
                {data.spend_by_team.map((t) => {
                  const share = data.summary.spend_inr && !teamId ? t.spend_inr / data.spend_by_team.reduce((a, b) => a + b.spend_inr, 0) : null;
                  return (
                    <tr key={t.team_id ?? "none"}>
                      <td>{t.team_name ?? <span className="muted">unauthenticated</span>}</td>
                      <td className="num">{num(t.requests)}</td>
                      <td className="num">{num(t.tokens)}</td>
                      <td className="num">{inr(t.spend_inr)}</td>
                      <td>{share != null && <div className="bar"><span style={{ width: `${Math.max(2, share * 100)}%` }} /></div>}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          ) : <Empty>No spend yet.</Empty>}
        </Card>
        <Card title="By model">
          {data?.by_model.length ? (
            <table>
              <thead><tr><th>Model</th><th className="num">Requests</th><th className="num">p95</th><th className="num">Errors</th><th className="num">Spend</th></tr></thead>
              <tbody>
                {data.by_model.map((m) => (
                  <tr key={m.model}>
                    <td><code>{m.model}</code></td>
                    <td className="num">{num(m.requests)}</td>
                    <td className="num">{ms(m.p95_ms)}</td>
                    <td className="num">{pct(m.error_rate)}</td>
                    <td className="num">{inr(m.spend_inr)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : <Empty>No requests yet.</Empty>}
        </Card>
      </div>
    </>
  );
}
