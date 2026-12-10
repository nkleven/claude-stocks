"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { useSession } from "@/components/Shell";
import { api, isAdmin, logout, post } from "@/lib/api";
import { firstIncomplete, SETUP_REASON, SETUP_STEPS, type SetupSection, type SetupStatus } from "@/lib/setup";
import { BrokerStep, MfaStep, NotificationStep, PasswordStep, ProfileStep, ProviderStep, ReviewStep, StrategyStep } from "./steps";
import { SetupWelcome } from "./Welcome";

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
  return <div className="setup-shell stack">
    <header className="page-head">
      <div><p className="setup-eyebrow">CLAUDE STOCKS / PAPER ONLY</p><h1>Your paper-trading autopilot</h1>
        <p className="muted">A short setup, then a daily glance. Progress is saved on this host.</p></div>
      <button disabled={busy} onClick={() => void act(async () => { await logout(); window.location.assign("/login"); })}>Sign out</button>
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
      <SetupWelcome fresh={Object.keys(status.progress).length === 0} />
      <nav aria-label="Setup steps"><ol className="setup-steps">{SETUP_STEPS.map((title, index) => <li key={title}>
        <button disabled={busy || (status.password_change_required && index !== 0)} aria-current={step === index ? "step" : undefined}
          onClick={() => { setStep(index); setError(undefined); }}>{index + 1}. {title}</button>
      </li>)}</ol></nav>
      {!status.vault_ready && <div className="setup-alert" role="alert">This host is missing persistent credential encryption. The host administrator must finish the encryption-key installation before accounts or MFA can be saved. Do not enter broker keys yet. On the host, run <code>python3 scripts/init_env.py</code>, then restart the stack.</div>}
      <section className="panel" aria-labelledby="setup-heading" aria-busy={busy}>
        <p className="muted small">STEP {step + 1} OF {SETUP_STEPS.length}</p><h2 id="setup-heading">{SETUP_STEPS[step]}</h2>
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
      </section>
      <p className="note">Paper only: fills are simulated, and losses are possible. No strategy passed our walk-forward rules. This program gathers evidence; it does not promise a profit. Every order still needs the risk engine&apos;s approval.</p>
    </>}
  </div>;
}
