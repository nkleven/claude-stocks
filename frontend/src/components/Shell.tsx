"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { ApiError, getSession, isAdmin, logout, restoreSession, type Session } from "@/lib/api";
import type { SetupStatus } from "@/lib/setup";
import { useApi } from "@/lib/useApi";
import { Badge } from "./ui";
import { LiveUpdates } from "./LiveUpdates";
import { ThemePicker } from "./ThemePicker";

const NAV = [
  ["/", "Autopilot"],
  ["/positions", "Positions"],
  ["/journal", "Journal"],
  ["/strategies", "Strategies"],
  ["/risk", "Risk"],
] as const;
const MORE = [
  ["/regime", "Market regime"], ["/validation", "Paper validation"],
  ["/scanner", "Daily scanner"], ["/ai", "AI analysis"], ["/activity", "Trading activity"],
  ["/reports", "Reports"], ["/health", "System health"], ["/config", "Settings"],
  ["/glossary", "Glossary"], ["/help", "Help"],
] as const;

const SessionContext = createContext<Session | null>(null);
export const useSession = () => useContext(SessionContext);

interface SystemStatus {
  trading_mode: string;
  live_trading_enabled: boolean;
  environment: string;
}

function ModeBadge() {
  const { data } = useApi<SystemStatus>("/api/v1/system/status", 60_000);
  if (!data) return null;
  if (data.trading_mode === "live")
    return <Badge tone="critical">LIVE trading{data.live_trading_enabled ? "" : " (orders blocked)"}</Badge>;
  return <Badge tone="good">{data.trading_mode} mode</Badge>;
}

function SetupGate({ children, role }: { children: ReactNode; role: Session["role"] }) {
  const path = usePathname();
  const router = useRouter();
  const { data, error, loading, reload } = useApi<SetupStatus>("/api/v1/setup", 60_000);
  const redirect = path === "/" && isAdmin(role) && data?.writable && !data.completed_at;
  useEffect(() => { if (redirect) router.replace("/setup"); }, [redirect, router]);
  if (redirect || (path === "/" && loading && !data)) return <p role="status">Loading your saved setup...</p>;
  if (path === "/" && error) return <div role="alert"><p className="error">Could not check setup: {error}</p><button onClick={reload}>Try again</button></div>;
  return <>{data?.writable && !data.completed_at && <aside className="note" role="status">
    Setup is unfinished. New entries stay paused; existing exits remain managed.{" "}
    <Link href="/setup">{isAdmin(role) ? "Finish setup" : "View the setup checklist"}</Link>
  </aside>}{children}</>;
}

export function Shell({ children }: { children: ReactNode }) {
  const path = usePathname();
  const router = useRouter();
  const [session, setSession] = useState<Session | null>(null);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState<string>();
  const [signingOut, setSigningOut] = useState(false);
  const isLogin = path === "/login";
  const isChangePassword = path === "/change-password";
  const isSetup = path === "/setup";

  useEffect(() => {
    let active = true;
    async function load() {
      if (isLogin) { setSession(getSession()); setReady(true); return; }
      setReady(false); setError(undefined);
      try {
        const s = await restoreSession();
        if (!active) return;
        setSession(s); setReady(true);
        if (s.mustChangePassword && !isChangePassword && !isSetup)
          router.replace(isAdmin(s.role) ? "/setup" : "/change-password");
      } catch (e) {
        if (!active) return;
        setReady(true);
        if (e instanceof ApiError && e.status === 401) router.replace("/login");
        else setError((e as Error).message);
      }
    }
    void load();
    const out = () => {
      setSession(null);
      router.replace("/login");
    };
    const mustChange = () => router.replace(isAdmin(getSession()?.role) ? "/setup" : "/change-password");
    window.addEventListener("ats:signed-out", out);
    window.addEventListener("ats:password-change-required", mustChange);
    return () => {
      active = false;
      window.removeEventListener("ats:signed-out", out);
      window.removeEventListener("ats:password-change-required", mustChange);
    };
  }, [isLogin, isChangePassword, isSetup, router]);

  if (isLogin) return <main>{children}</main>;
  if (!ready || !session) return <main>{error ? <><p className="error" role="alert">{error}</p><button onClick={() => window.location.reload()}>Reload and try again</button></> : <p className="muted">Loading…</p>}</main>;
  if (isSetup || isChangePassword || session.mustChangePassword) {
    return (
      <SessionContext.Provider value={session}>
        <main>{isChangePassword || isSetup ? children : <p className="muted">Loading…</p>}</main>
      </SessionContext.Provider>
    );
  }

  return (
    <SessionContext.Provider value={session}>
      <a href="#main-content" className="skip-link">Skip to content</a>
      <header className="topbar">
        <div className="topbar-inner">
          <Link href="/" className="brand" aria-label="Claude Stocks home">
            <span className="brand-mark" aria-hidden="true">
              <svg viewBox="0 0 32 32" fill="none"><path d="M5 23 12 16l5 4L27 8M21 8h6v6" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" /></svg>
            </span>
            <span>CLAUDE STOCKS<small>TRADING WORKSPACE</small></span>
          </Link>
          <nav className="nav" aria-label="Main">
            {NAV.map(([href, label]) => (
              <Link key={href} href={href} className={path === href ? "active" : undefined}
                aria-current={path === href ? "page" : undefined}>
                {label}
              </Link>
            ))}
            <details className={`nav-more${[...MORE.map(([href]) => href), "/connections", "/users", "/audit"].includes(path) ? " current" : ""}`}><summary>More pages</summary><div className="nav-menu">
              {[...MORE, ...(isAdmin(session.role) ? [["/connections", "Connections"], ["/users", "Users"], ["/audit", "Audit log"]] : [])].map(([href, label]) => (
                <Link key={href} href={href} aria-current={path === href ? "page" : undefined} onClick={(event) => {
                  const details = event.currentTarget.closest("details"); if (details) details.open = false;
                }}>{label}</Link>
              ))}
            </div></details>
          </nav>
          <div className="user">
            <ModeBadge />
            <LiveUpdates />
            <span className="muted small">{session.username} · {session.role}</span>
            <Link href="/account" className="small">Account security</Link>
            <ThemePicker />
            <button
              disabled={signingOut}
              onClick={async () => {
                setSigningOut(true); setError(undefined);
                try {
                  await logout(); setSession(null); router.replace("/login");
                } catch (e) { setError((e as Error).message); }
                finally { setSigningOut(false); }
              }}
            >
              Sign out
            </button>
          </div>
        </div>
      </header>
      <main id="main-content" tabIndex={-1}>{error && <p className="error" role="alert">{error}</p>}<SetupGate role={session.role}>{children}</SetupGate></main>
      <footer>
        Paper results use simulated fills and do not predict live results. Model outputs are
        estimates, not certainties. Nothing on this dashboard is investment advice or a promise of
        returns.
      </footer>
    </SessionContext.Provider>
  );
}
