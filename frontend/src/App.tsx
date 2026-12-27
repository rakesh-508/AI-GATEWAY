import { useEffect, useState } from "react";
import { NavLink, Navigate, Route, Routes } from "react-router-dom";
import { api, auth, type Meta } from "./api";
import Login from "./pages/Login";
import DashboardPage from "./pages/Dashboard";
import TeamsPage from "./pages/Teams";
import TeamDetailPage from "./pages/TeamDetail";
import PlaygroundPage from "./pages/Playground";
import PromptsPage from "./pages/Prompts";
import EvalsPage from "./pages/Evals";
import TracesPage from "./pages/Traces";
import AgentPage from "./pages/Agent";
import ExperimentsPage from "./pages/Experiments";
import ShadowPage from "./pages/Shadow";

const NAV = [
  { to: "/", label: "Dashboard", icon: "◔" },
  { to: "/teams", label: "Teams & keys", icon: "◎" },
  { to: "/playground", label: "Playground", icon: "▷" },
  { to: "/prompts", label: "Prompts", icon: "✎" },
  { to: "/evals", label: "Evals", icon: "✓" },
  { to: "/experiments", label: "A/B tests", icon: "⚖" },
  { to: "/shadow", label: "Shadow tests", icon: "◑" },
  { to: "/traces", label: "Traces", icon: "≡" },
  { to: "/agent", label: "Refund agent", icon: "☏" },
];

export default function App() {
  const [token, setToken] = useState(auth.get());

  const [reviewer, setReviewer] = useState(false);

  useEffect(() => {
    if (!token) return;
    api<Meta>("/api/meta").then((m) => setReviewer(m.role === "reviewer")).catch(() => {}); // only a label: the server enforces it
  }, [token]);

  useEffect(() => {
    const logout = () => setToken(null);
    window.addEventListener("tomato-logout", logout); // any 401 from the API logs out
    return () => window.removeEventListener("tomato-logout", logout);
  }, []);

  if (!token) return <Login onLogin={(t) => { auth.set(t); setToken(t); }} />;

  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand"><span className="logo">●</span> Tomato <small>AI Platform</small></div>
        <nav>
          {NAV.map((n) => (
            <NavLink key={n.to} to={n.to} end={n.to === "/"} className={({ isActive }) => (isActive ? "active" : "")}>
              <span className="nav-icon" aria-hidden>{n.icon}</span>{n.label}
            </NavLink>
          ))}
        </nav>
        {reviewer && <p className="muted small">Reviewer login: look at everything, chat with the refund agent, use the Playground. Changes need an admin.</p>}
        <button className="ghost logout" onClick={() => { auth.clear(); setToken(null); }}>Log out</button>
      </aside>
      <main className="content">
        <Routes>
          <Route path="/" element={<DashboardPage />} />
          <Route path="/teams" element={<TeamsPage />} />
          <Route path="/teams/:id" element={<TeamDetailPage />} />
          <Route path="/playground" element={<PlaygroundPage />} />
          <Route path="/prompts" element={<PromptsPage />} />
          <Route path="/evals" element={<EvalsPage />} />
          <Route path="/experiments" element={<ExperimentsPage />} />
          <Route path="/shadow" element={<ShadowPage />} />
          <Route path="/traces" element={<TracesPage />} />
          <Route path="/agent" element={<AgentPage />} />
          <Route path="*" element={<Navigate to="/" />} />
        </Routes>
      </main>
    </div>
  );
}
