import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { api } from "../api";

// ---------------------------------------------------------------- data loading
/** Load JSON from the API. `reload()` fetches again; `refreshMs` polls (for live pages). */
export function useApi<T>(path: string | null, refreshMs?: number) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const wanted = useRef(path); // a slow answer for an earlier path must not replace a newer one

  const reload = useCallback(async () => {
    if (!path) return;
    setLoading(true);
    try {
      const fresh = await api<T>(path);
      if (wanted.current !== path) return;
      setData(fresh);
      setError(null);
    } catch (e) {
      if (wanted.current === path) setError((e as Error).message);
    } finally {
      if (wanted.current === path) setLoading(false);
    }
  }, [path]);

  useEffect(() => {
    wanted.current = path;
    reload();
    if (!refreshMs) return;
    const timer = setInterval(reload, refreshMs);
    return () => clearInterval(timer);
  }, [path, reload, refreshMs]);

  return { data, error, loading, reload, setData };
}

// ---------------------------------------------------------------- formatting
export const inr = (v: number | null | undefined, digits = 4) =>
  v == null ? "–" : `₹${v.toLocaleString("en-IN", { minimumFractionDigits: digits > 2 ? 2 : digits, maximumFractionDigits: digits })}`;
export const ms = (v: number | null | undefined) => (v == null ? "–" : v >= 1000 ? `${(v / 1000).toFixed(2)} s` : `${Math.round(v)} ms`);
export const pct = (v: number | null | undefined) => (v == null ? "–" : `${(v * 100).toFixed(1)}%`);
export const num = (v: number | null | undefined) => (v == null ? "–" : v.toLocaleString("en-IN"));
export const when = (iso: string | null | undefined) => (iso ? new Date(iso).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "medium" }) : "–");
export const shortTime = (iso: string) => new Date(iso).toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" });

// ---------------------------------------------------------------- small components
export function Card({ title, actions, children, className = "" }: { title?: ReactNode; actions?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`card ${className}`}>
      {(title || actions) && (
        <header className="card-head">
          {title && <h2>{title}</h2>}
          {actions && <div className="row">{actions}</div>}
        </header>
      )}
      {children}
    </section>
  );
}

export function Stat({ label, value, hint, tone }: { label: string; value: ReactNode; hint?: ReactNode; tone?: "good" | "bad" | "warn" }) {
  return (
    <div className={`stat ${tone ?? ""}`}>
      <div className="stat-label">{label}</div>
      <div className="stat-value">{value}</div>
      {hint && <div className="stat-hint">{hint}</div>}
    </div>
  );
}

export function Badge({ children, tone = "neutral" }: { children: ReactNode; tone?: "neutral" | "good" | "bad" | "warn" | "info" }) {
  return <span className={`badge ${tone}`}>{children}</span>;
}

export function StatusBadge({ code }: { code: number }) {
  return <Badge tone={code < 300 ? "good" : code === 429 || code >= 500 ? "bad" : "warn"}>{code}</Badge>;
}

export function ErrorBox({ error }: { error: string | null }) {
  return error ? <div className="error-box" role="alert">{error}</div> : null;
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}

export function Modal({ title, onClose, children }: { title: string; onClose: () => void; children: ReactNode }) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className="modal-backdrop" onMouseDown={onClose}>
      <div className="modal" role="dialog" aria-label={title} onMouseDown={(e) => e.stopPropagation()}>
        <header className="card-head">
          <h2>{title}</h2>
          <button className="ghost" onClick={onClose} aria-label="Close">✕</button>
        </header>
        {children}
      </div>
    </div>
  );
}

/** A key shown exactly once, with a copy button. */
export function SecretOnce({ value, note }: { value: string; note?: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="secret">
      <p className="warn-text">{note ?? "Copy this key now. It can't be shown again."}</p>
      <div className="row">
        <code className="secret-value">{value}</code>
        <button onClick={() => { navigator.clipboard.writeText(value); setCopied(true); }}>{copied ? "Copied" : "Copy"}</button>
      </div>
    </div>
  );
}

/** Run an action with a busy flag and an error message. */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = useCallback(async <T,>(fn: () => Promise<T>): Promise<T | undefined> => {
    setBusy(true);
    setError(null);
    try {
      return await fn();
    } catch (e) {
      setError((e as Error).message);
      return undefined;
    } finally {
      setBusy(false);
    }
  }, []);
  return { busy, error, run, setError };
}
