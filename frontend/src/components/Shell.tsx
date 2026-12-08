"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { ApiError, getSession, logout, restoreSession, type Session } from "@/lib/api";
import { useApi } from "@/lib/useApi";
import { Badge } from "./ui";

const NAV = [
  ["/", "Overview"],
  ["/scanner", "Daily scanner"],
  ["/ai", "AI analysis"],
  ["/activity", "Trading activity"],
  ["/strategies", "Strategies"],
  ["/risk", "Risk"],
  ["/config", "Settings"],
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

export function Shell({ children }: { children: ReactNode }) {
  const path = usePathname();
  const router = useRouter();
  const [session, setSession] = useState<Session | null>(null);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState<string>();
  const [signingOut, setSigningOut] = useState(false);
  const isLogin = path === "/login";
  const isChangePassword = path === "/change-password";

  useEffect(() => {
    let active = true;
    async function load() {
      if (isLogin) { setSession(getSession()); setReady(true); return; }
      setReady(false); setError(undefined);
      try {
        const s = await restoreSession();
        if (!active) return;
        setSession(s); setReady(true);
        if (s.mustChangePassword && !isChangePassword) router.replace("/change-password");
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
    const mustChange = () => router.replace("/change-password");
    window.addEventListener("ats:signed-out", out);
    window.addEventListener("ats:password-change-required", mustChange);
    return () => {
      active = false;
      window.removeEventListener("ats:signed-out", out);
      window.removeEventListener("ats:password-change-required", mustChange);
    };
  }, [isLogin, isChangePassword, router]);

  if (isLogin) return <main>{children}</main>;
  if (!ready || !session) return <main>{error ? <><p className="error" role="alert">{error}</p><button onClick={() => window.location.reload()}>Reload and try again</button></> : <p className="muted">Loading…</p>}</main>;
  if (isChangePassword || session.mustChangePassword) {
    return (
      <SessionContext.Provider value={session}>
        <main>{isChangePassword ? children : <p className="muted">Loading…</p>}</main>
      </SessionContext.Provider>
    );
  }

  return (
    <SessionContext.Provider value={session}>
      <header className="topbar">
        <div className="topbar-inner">
          <Link href="/" className="brand">ATS</Link>
          <nav className="nav" aria-label="Main">
            {NAV.map(([href, label]) => (
              <Link key={href} href={href} className={path === href ? "active" : undefined}
                aria-current={path === href ? "page" : undefined}>
                {label}
              </Link>
            ))}
          </nav>
          <div className="user">
            <ModeBadge />
            <span className="muted small">{session.username} · {session.role}</span>
            <Link href="/change-password" className="small">Change password</Link>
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
      <main>{error && <p className="error" role="alert">{error}</p>}{children}</main>
      <footer>
        Paper results use simulated fills and do not predict live results. Model outputs are
        estimates, not certainties. Nothing on this dashboard is investment advice or a promise of
        returns.
      </footer>
    </SessionContext.Provider>
  );
}
