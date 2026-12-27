import { useState, type FormEvent } from "react";
import { api } from "../api";

export default function Login({ onLogin }: { onLogin: (token: string) => void }) {
  const [token, setToken] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api("/api/meta", { token: token.trim() }); // any admin endpoint: 200 = the token is right
      onLogin(token.trim());
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login">
      <form className="card login-card" onSubmit={submit}>
        <div className="brand big"><span className="logo">●</span> Tomato</div>
        <p className="muted">AI Platform admin. Sign in with the admin or reviewer token.</p>
        <label>
          Token
          <input type="password" value={token} onChange={(e) => setToken(e.target.value)} autoFocus autoComplete="current-password" />
        </label>
        {error && <div className="error-box" role="alert">{error}</div>}
        <button className="primary" disabled={busy || !token.trim()}>{busy ? "Checking…" : "Sign in"}</button>
      </form>
    </div>
  );
}
