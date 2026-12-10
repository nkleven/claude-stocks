"use client";

import Link from "next/link";
import { useEffect, useState, type CSSProperties } from "react";
import { useSession } from "@/components/Shell";
import { api, isAdmin, logout, post } from "@/lib/api";
import { firstIncomplete, setupStepStates, SETUP_REASON, SETUP_STEPS, type SetupSection, type SetupStatus } from "@/lib/setup";
import { BrokerStep, MfaStep, NotificationStep, PasswordStep, ProfileStep, ProviderStep, ReviewStep, StrategyStep } from "./steps";
import { SetupWelcome } from "./Welcome";

const STEP_DETAILS = [
  "Make your account yours",
  "Add a layer of protection",
  "Connect your paper account",
  "Bring your market data in",
  "Choose how to stay informed",
  "Set your comfort zone",
  "Select your trading strategies",
  "Review before you begin",
] as const;

const STEP_ICONS = [
  "M12 15v2m-5-7V7a5 5 0 0 1 10 0v3M5 10h14v11H5z",
  "M12 22s8-4 8-11V5l-8-3-8 3v6c0 7 8 11 8 11zM9 12l2 2 4-4",
  "M3 7h18v13H3zM3 10h18M7 16h4M7 7V4h10v3",
  "M4 19V5m0 14h16M7 15l4-4 3 2 5-6",
  "M18 8a6 6 0 0 0-12 0c0 7-2 7-2 9h16c0-2-2-2-2-9M10 20h4",
  "M12 3a9 9 0 1 0 9 9M12 7v5l4 2M17 3v5h5",
  "M4 7h16M4 12h16M4 17h16M8 5v4m8 1v4m-5 1v4",
  "M5 3h14v18H5zM8 8h8M8 12h8M8 16h5",
] as const;

function StepIcon({ index }: { index: number }) {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={STEP_ICONS[index]} /></svg>;
}

export default function SetupPage() {
  const session = useSession();
  const [status, setStatus] = useState<SetupStatus>();
  const [step, setStep] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();

  async function reload() {
    const current = await api<SetupStatus>("/api/v1/setup");
    setStatus(current);
    return current;
  }

  useEffect(() => {
    let active = true;
    api<SetupStatus>("/api/v1/setup").then((current) => {
      if (active) { setStatus(current); setStep(firstIncomplete(current)); }
    }).catch((e: Error) => { if (active) setError(e.message); });
    return () => { active = false; };
  }, []);

  async function act(task: () => Promise<void>) {
    setBusy(true); setError(undefined);
    try { await task(); }
    catch (e) { setError(e instanceof Error ? e.message : "The request could not be completed. Reload and try again."); }
    finally { setBusy(false); }
  }

  async function next() { setStep(firstIncomplete(await reload())); }

  async function done(section: SetupSection, skipped = false) {
    if (!status) throw new Error("Reload setup before continuing.");
    await post(`/api/v1/setup/steps/${section}`, {
      expected_version: status.version, skipped, reason: SETUP_REASON,
    });
    await next();
  }

  const props = status ? { status, act, done, reload, next } : null;
  const states = status ? setupStepStates(status) : [];
  const completed = states.filter((state) => state !== "pending").length;
  const percent = Math.round(completed / SETUP_STEPS.length * 100);
  return <div className="setup-shell">
    <header className="setup-topbar">
      <div className="setup-brand"><span className="setup-brand-mark" aria-hidden="true">
        <svg viewBox="0 0 32 32" fill="none"><path d="M5 23 12 16l5 4L27 8" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"/><path d="M21 8h6v6" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"/></svg>
      </span><span>CLAUDE <strong>STOCKS</strong><small>YOUR PAPER TRADING WORKSPACE</small></span></div>
      <div className="setup-topbar-actions"><span className="setup-mode"><span aria-hidden="true" />PAPER MODE</span>
        <button className="setup-signout" disabled={busy} onClick={() => void act(async () => { await logout(); window.location.assign("/login"); })}>Sign out <span aria-hidden="true">↗</span></button></div>
    </header>
    {error && <div className="setup-alert" role="alert"><strong>Setup could not continue.</strong><p>{error}</p>
      <button disabled={busy} onClick={() => void act(next)}>Reload current progress</button>{" "}
      <a href="https://github.com/nkleven/claude-stocks/blob/main/docs/RUNBOOK.md" target="_blank" rel="noreferrer">Troubleshooting guide</a>
    </div>}
    {!status && !error && <p role="status">Loading your saved setup...</p>}
    {status && !isAdmin(session?.role) && <section className="panel"><h2>An administrator finishes setup</h2>
      <p>Your role can view progress, but cannot change account connections or risk settings. Ask your app administrator to finish this checklist.</p><Link href="/">Back to Home</Link></section>}
    {status && isAdmin(session?.role) && !status.writable && <section className="panel"><h2>Paper setup is unavailable</h2>
      <p>This installation is not in paper mode. Setup cannot change its trading mode or enable orders.</p><Link href="/">Back to Home</Link></section>}
    {status?.completed_at && status.writable && isAdmin(session?.role) && <section className="panel">
      <h2>Setup is complete</h2><p>Your choices are saved. Home shows whether the autopilot is running, paused or waiting for the market.</p><Link href="/">Go to the control center</Link>
    </section>}
    {props && status?.writable && !status.completed_at && isAdmin(session?.role) && <>
      {!status.vault_ready && <div className="setup-alert" role="alert">This host is missing persistent credential encryption. The host administrator must finish the encryption-key installation before accounts or MFA can be saved. Do not enter broker keys yet. On the host, run <code>python3 scripts/init_env.py</code>, then restart the stack.</div>}
      <div className="setup-intro">
        <div><p className="setup-eyebrow"><span aria-hidden="true">✦</span> YOUR JOURNEY STARTS HERE</p>
          <h1>Build your paper-trading <span>workspace.</span></h1>
          <p>Thoughtful setup today. A clearer picture tomorrow. Let&apos;s get your autopilot ready, one step at a time.</p>
          <div className="setup-intro-tags"><span><span aria-hidden="true">◈</span> Paper trading only</span><span><span aria-hidden="true">◷</span> About 10 minutes</span><span><span aria-hidden="true">◇</span> Progress saved securely</span></div>
        </div>
        <div className="setup-progress-card">
          <div className="setup-progress-ring" style={{ "--setup-progress": `${percent}%` } as CSSProperties}>
            <div><strong>{percent}<small>%</small></strong><span>COMPLETE</span></div>
          </div>
          <div><span className="setup-overline">YOUR PROGRESS</span><strong>{completed} of {SETUP_STEPS.length} checkpoints</strong>
            <p>{completed === 0 ? "Every great journey starts somewhere." : "Your progress is saved on this host."}</p></div>
          <div className="setup-progress-meter" role="progressbar" aria-label="Setup checkpoints completed"
            aria-valuemin={0} aria-valuemax={SETUP_STEPS.length} aria-valuenow={completed}
            aria-valuetext={`${completed} of ${SETUP_STEPS.length} checkpoints completed or skipped`}><span style={{ width: `${percent}%` }} /></div>
        </div>
      </div>
      <div className="setup-layout">
        <aside className="setup-sidebar">
          <div className="setup-sidebar-heading"><span className="setup-overline">YOUR CHECKLIST</span><span>{completed}/{SETUP_STEPS.length}</span></div>
          <nav aria-label="Setup steps"><ol className="setup-steps">{SETUP_STEPS.map((title, index) => {
            const locked = status.password_change_required && index !== 0;
            const state = states[index];
            return <li key={title}>
              <button disabled={busy || locked} aria-current={step === index ? "step" : undefined}
                onClick={() => { setStep(index); setError(undefined); }}>
                <span className="setup-step-icon"><StepIcon index={index} /></span>
                <span className="setup-step-copy"><strong>{title}</strong>{" "}<small>{locked ? "Locked" : state === "skipped" ? "Skipped" : state === "complete" ? "Complete" : step === index ? "In progress" : "Up next"}</small></span>
                <span className={`setup-step-indicator ${state}`} aria-hidden="true">{state === "complete" ? "✓" : state === "skipped" ? "–" : String(index + 1).padStart(2, "0")}</span>
              </button>
            </li>;
          })}</ol></nav>
          <div className="setup-sidebar-note"><span aria-hidden="true">✧</span><p><strong>Built for a thoughtful start.</strong><br />You can return to your saved progress at any time.</p></div>
        </aside>
        <div className="setup-main">
          <section className="setup-workspace" aria-labelledby="setup-heading" aria-busy={busy}>
            <div className="setup-workspace-heading">
              <span className="setup-workspace-icon"><StepIcon index={step} /></span>
              <div><p className="setup-overline">CHECKPOINT {String(step + 1).padStart(2, "0")} <span>/ {String(SETUP_STEPS.length).padStart(2, "0")}</span></p>
                <h2 id="setup-heading">{SETUP_STEPS[step]}</h2><p>{STEP_DETAILS[step]}</p></div>
            </div>
            <div className="setup-workspace-body">
              <fieldset className="settings-fieldset" disabled={busy}>
                {step === 0 && <PasswordStep {...props} />}
                {step === 1 && <MfaStep {...props} />}
                {step === 2 && <BrokerStep {...props} />}
                {step === 3 && <ProviderStep {...props} />}
                {step === 4 && <NotificationStep {...props} />}
                {step === 5 && <ProfileStep key={status.config_sha256} {...props} />}
                {step === 6 && <StrategyStep key={status.config_sha256} {...props} />}
                {step === 7 && <ReviewStep key={status.config_sha256} {...props} />}
              </fieldset>
              {busy && <p role="status">Saving and checking your request. Please keep this page open...</p>}
            </div>
          </section>
          <SetupWelcome fresh={Object.keys(status.progress).length === 0} />
          <p className="setup-disclaimer"><span aria-hidden="true">ⓘ</span> <span><strong>Paper trading, real perspective.</strong> Fills are simulated, and losses are possible. No strategy passed our walk-forward rules. This program gathers evidence; it does not promise a profit. Every order still needs the risk engine&apos;s approval.</span></p>
        </div>
      </div>
    </>}
  </div>;
}
