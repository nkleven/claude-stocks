"use client";

import { WebhookSettings } from "@/components/WebhookSettings";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { RISK_FIELDS, type Profile, type SettingsState } from "@/app/config/PaperSettings";
import { useSession } from "@/components/Shell";
import { Loading } from "@/components/ui";
import { api, changePassword, post, restoreSession } from "@/lib/api";
import { passkeyProblem, registerPasskey, removePasskey, type Passkey } from "@/lib/passkeys";
import { money, pct } from "@/lib/format";
import { firstIncomplete, notFlatAccount, SETUP_REASON, type NotFlatAccount, type SetupSection, type SetupStatus } from "@/lib/setup";
import type { Notification } from "@/lib/types";
import { useApi } from "@/lib/useApi";

interface Props {
  status: SetupStatus;
  act: (task: () => Promise<void>) => Promise<void>;
  done: (section: SetupSection, skipped?: boolean) => Promise<void>;
  reload: () => Promise<SetupStatus>;
  next: () => Promise<void>;
  reason?: string;
  standalone?: boolean;
}
interface Strategy { name: string; description: string }
interface Preview { changes: { path: string; before: unknown; after: unknown }[] }

function Field({ label, name, type = "text", required = true, autoComplete, defaultValue }: {
  label: string; name: string; type?: string; required?: boolean; autoComplete?: string; defaultValue?: string;
}) {
  return <label className="setup-field">{label}<input name={name} type={type} required={required}
    autoComplete={autoComplete} defaultValue={defaultValue} maxLength={type === "password" ? 4096 : 256} /></label>;
}
function values(e: FormEvent<HTMLFormElement>) {
  e.preventDefault();
  const form = e.currentTarget;
  const data = new FormData(form);
  return { form, get: (name: string) => String(data.get(name) ?? "") };
}
function Continue({ children = "Save and continue", disabled = false }: { children?: ReactNode; disabled?: boolean }) {
  return <button type="submit" className="primary" disabled={disabled}>{children}</button>;
}
function Changes({ preview }: { preview: Preview }) {
  return <div className="note" role="status"><strong>Review before saving</strong>
    {preview.changes.length === 0 ? <p>No values change. You are confirming the existing settings.</p> :
      <ul>{preview.changes.map((change) => {
        const risk = RISK_FIELDS.find(([key]) => change.path === `risk.${key}`);
        const label = risk?.[1] ?? change.path.replace(/^strategies\./, "").replace(/\.enabled$/, "").replaceAll("_", " ");
        const format = (value: unknown) => typeof value === "boolean" ? (value ? "enabled" : "disabled") :
          typeof value === "number" && risk?.[2] === "percent" ? pct(value, 2) :
            typeof value === "number" && risk?.[2] === "dollars" ? money(value, 0) : String(value);
        return <li key={change.path}>{label}: {format(change.before)} to {format(change.after)}</li>;
      })}</ul>}
  </div>;
}

export function PasswordStep({ status, act, next }: Props) {
  const session = useSession();
  if (!status.password_change_required) return <><p>Your account already has its own password.</p><button className="primary" onClick={() => void act(next)}>Continue to the next unfinished step</button></>;
  return <form className="stack" onSubmit={(e) => {
    const { get, form } = values(e);
    void act(async () => {
      if (get("password") !== get("confirm")) throw new Error("The new passwords do not match.");
      await changePassword(get("current"), get("password"));
      form.reset(); await next();
    });
  }}>
    <p>Choose at least 12 characters with three of: uppercase, lowercase, a number, a symbol. Other sessions are signed out.</p>
    <input type="text" name="username" value={session?.username ?? ""} autoComplete="username" readOnly hidden />
    <Field label="Current password" name="current" type="password" autoComplete="current-password" />
    <Field label="New password" name="password" type="password" autoComplete="new-password" />
    <Field label="Confirm new password" name="confirm" type="password" autoComplete="new-password" />
    <Continue>Choose my password</Continue>
  </form>;
}

function defaultPasskeyName(): string {
  if (typeof navigator === "undefined") return "Passkey";
  const agent = navigator.userAgent;
  if (/iPhone|iPad/.test(agent)) return "iPhone or iPad";
  if (/Android/.test(agent)) return "Android device";
  if (/Mac OS X/.test(agent)) return "Mac";
  if (/Windows/.test(agent)) return "Windows Hello";
  return "Passkey";
}

function PasskeySection({ act, reload, onCodes }: Pick<Props, "act" | "reload"> & { onCodes: (codes: string[]) => void }) {
  const [passkeys, setPasskeys] = useState<Passkey[]>();
  const [removing, setRemoving] = useState<number>();
  const problem = passkeyProblem();
  const load = useCallback(async () => {
    const list = await api<Passkey[]>("/api/v1/auth/passkeys");
    setPasskeys(Array.isArray(list) ? list : []);
  }, []);
  useEffect(() => { load().catch(() => setPasskeys([])); }, [load]);
  return <section className="stack" aria-labelledby="passkeys-heading">
    <h3 id="passkeys-heading">Passkeys <span className="muted small">(recommended)</span></h3>
    <p>Sign in with your fingerprint, face or device PIN. There is no password or code to type, and a passkey only works on this application&apos;s own address, so it cannot be phished.</p>
    {problem && <p className="note" role="status">{problem}</p>}
    {passkeys && passkeys.length > 0 && <ul className="passkey-list">{passkeys.map((key) => <li key={key.id}>
      <div><strong>{key.name}</strong>
        <span className="muted small"> Added {new Date(key.created_at).toLocaleDateString()}
          {key.last_used_at ? `, last used ${new Date(key.last_used_at).toLocaleDateString()}` : ", not used yet"}
          {key.backed_up ? ". Synced to your other devices." : "."}</span></div>
      {removing === key.id ? <form className="passkey-remove" onSubmit={(e) => {
        const { get } = values(e);
        void act(async () => { setPasskeys(await removePasskey(key.id, get("password"))); setRemoving(undefined); await restoreSession(); await reload(); });
      }}>
        <Field label={`Current password to remove ${key.name}`} name="password" type="password" autoComplete="current-password" />
        <div className="actions"><button type="submit">Remove passkey</button><button type="button" onClick={() => setRemoving(undefined)}>Cancel</button></div>
      </form> : <button type="button" onClick={() => setRemoving(key.id)}>Remove</button>}
    </li>)}</ul>}
    {!problem && <form className="stack" onSubmit={(e) => {
      const { get } = values(e);
      void act(async () => {
        const added = await registerPasskey(get("name").trim() || "Passkey");
        if (added.recovery_codes) onCodes(added.recovery_codes);
        await load(); await restoreSession(); await reload();
      });
    }}>
      <Field label="Passkey name (to tell your passkeys apart)" name="name" defaultValue={defaultPasskeyName()} />
      <div><button type="submit" className={passkeys && passkeys.length > 0 ? undefined : "primary"}>{passkeys && passkeys.length > 0 ? "Add another passkey" : "Add a passkey"}</button></div>
    </form>}
  </section>;
}

export function MfaStep({ status, act, done, reload, standalone = false }: Props) {
  const [enrolment, setEnrolment] = useState<{ secret: string; qr_code: string }>();
  const [codes, setCodes] = useState<string[]>();
  const [saved, setSaved] = useState(false);
  const totp = status.totp_enabled ?? status.mfa_enabled;
  const showCodes = (fresh: string[]) => { setCodes(fresh); setSaved(false); };
  return <div className="stack">
    <p>Protect sign-in with a second factor: a passkey, an authenticator app, or both. {status.mfa_required ? "This installation requires one for administrators." : "Recommended, but optional on this installation."}</p>
    <PasskeySection act={act} reload={reload} onCodes={showCodes} />
    <section className="stack" aria-labelledby="authenticator-heading">
      <h3 id="authenticator-heading">Authenticator app</h3>
      {totp ? <p>An authenticator app is set up for this account.</p> : <>
        {!enrolment && <><p>Use a 6-digit code from an app such as Microsoft Authenticator, Google Authenticator or 1Password.</p>
          <div><button disabled={!status.vault_ready} onClick={() => void act(async () => {
            const result = await post<{ secret: string; qr_code: string }>("/api/v1/auth/mfa/setup");
            setEnrolment({ secret: result.secret, qr_code: result.qr_code });
          })}>Set up an authenticator</button></div></>}
        {enrolment && <form className="stack" onSubmit={(e) => {
          const { get, form } = values(e);
          void act(async () => {
            const result = await post<{ recovery_codes: string[] }>("/api/v1/auth/mfa/enable", { code: get("code") });
            setEnrolment(undefined); showCodes(result.recovery_codes); form.reset();
            await restoreSession(); await reload();
          });
        }}>
          <p>Scan this QR code with your authenticator app, then enter the 6-digit code it shows. The code is not saved in your browser.</p>
          {enrolment.qr_code && <img className="totp-qr" src={enrolment.qr_code} width={220} height={220} alt="QR code to add this account to an authenticator app" />}
          <details><summary>Can&apos;t scan the code?</summary>
            <p>In your authenticator app, add a time-based account manually with this setup key:</p>
            <code className="setup-secret">{enrolment.secret}</code>
          </details>
          <label className="setup-field">Authenticator code<input name="code" inputMode="numeric" autoComplete="one-time-code" pattern="[0-9 ]{6,8}" maxLength={8} required /></label>
          <Continue>Enable two-factor sign-in</Continue>
        </form>}
      </>}
    </section>
    {status.mfa_enabled && <section className="stack">
      <h3>Recovery codes</h3>
      <p><strong>Two-factor sign-in is enabled.</strong> If you lose your passkeys or authenticator, sign in with your password and a recovery code. Keep the codes somewhere safe outside this app. Each code works once.</p>
      {codes && <><p>These codes are shown only now. Save them before continuing.</p><pre aria-label="Recovery codes">{codes.join("\n")}</pre></>}
      <label className="setup-check"><input type="checkbox" checked={saved} onChange={(e) => setSaved(e.target.checked)} />I have saved my recovery codes outside this browser.</label>
      {(!standalone || codes) && <button className="primary" disabled={!saved} onClick={() => void act(async () => { await done("mfa"); setCodes(undefined); })}>{standalone ? "Finish saving recovery codes" : "Continue securely"}</button>}
      {!codes && totp && <details><summary>Need fresh recovery codes?</summary><form className="stack" onSubmit={(e) => {
        const { get, form } = values(e);
        void act(async () => {
          const result = await post<{ recovery_codes: string[] }>("/api/v1/auth/mfa/recovery-codes", { password: get("password"), code: get("code") });
          showCodes(result.recovery_codes); form.reset();
        });
      }}><p>This invalidates all older recovery codes. Use a fresh authenticator code, not the code just used to sign in.</p>
        <Field label="Current password" name="password" type="password" autoComplete="current-password" />
        <Field label="Fresh authenticator code" name="code" autoComplete="one-time-code" />
        <Continue>Replace recovery codes</Continue></form></details>}
    </section>}
    {!standalone && !status.mfa_required && !status.mfa_enabled && <button onClick={() => void act(() => done("mfa", true))}>Skip optional two-factor sign-in</button>}
  </div>;
}

export function BrokerStep({ status, act, next, reload, reason = SETUP_REASON, standalone = false }: Props) {
  const [broker, setBroker] = useState("alpaca");
  const [draft, setDraft] = useState<{ broker: string; key_id: string; secret_key: string }>();
  const [confirmation, setConfirmation] = useState("");
  const [flat, setFlat] = useState<NotFlatAccount>();
  const [flattenConfirmation, setFlattenConfirmation] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const flattenDialog = useRef<HTMLDialogElement>(null);
  const form = useRef<HTMLFormElement>(null);
  const connectBody = () => {
    if (!draft) throw new Error("Enter the paper connection again.");
    return {
      ...draft, expected_credential_version: status.credential_versions["paper-broker"] ?? 0,
      expected_setup_version: status.version, expected_runs: status.active_runs,
      confirmation, reason,
    };
  };
  const finish = async () => {
    setDraft(undefined); setConfirmation(""); form.current?.reset(); await reload();
  };
  const cancelFlatten = () => { flattenDialog.current?.close(); setFlat(undefined); setFlattenConfirmation(""); setDraft(undefined); setConfirmation(""); };
  return <div className="stack">
    {status.connection_saved && <div className="note"><strong>{status.broker === "simulated" ? "Persistent simulator" : "Alpaca paper"} connected.</strong>
      {status.equity !== null && <p>Paper account equity: {money(status.equity)}</p>}
      {!standalone && <button className="primary" onClick={() => void act(next)}>Continue with this paper account</button>}</div>}
    <p>Keys are checked at Alpaca&apos;s fixed paper endpoint, stored encrypted on this host, and never saved in browser storage. Setup does not place or cancel orders on its own. Both the previous and new accounts must be flat; if the new account holds positions or orders, you will be asked whether to close them.</p>
    <form className="stack" ref={form} onSubmit={(e) => {
      const { get } = values(e);
      setDraft({ broker, key_id: get("key_id"), secret_key: get("secret_key") });
      setConfirmation(""); dialog.current?.showModal();
    }}>
      <label className="setup-field">Paper broker<select value={broker} onChange={(e) => setBroker(e.target.value)}>
        <option value="alpaca">Alpaca paper account</option>
        <option value="simulated" disabled={!status.simulator_available}>Persistent local simulator</option>
      </select></label>
      {broker === "alpaca" ? <><Field label="Alpaca paper key ID" name="key_id" autoComplete="off" />
        <Field label="Alpaca paper secret key" name="secret_key" type="password" autoComplete="off" /></> :
        <p>The local simulator keeps its paper account on this host. It still needs a configured market-data source. Its fills are not brokerage results.</p>}
      <Continue disabled={!status.vault_ready}>Review paper connection</Continue>
    </form>
    <dialog ref={dialog} onCancel={() => { setDraft(undefined); setConfirmation(""); }} aria-labelledby="paper-connect-title">
      <form className="stack" onSubmit={(e) => {
        e.preventDefault();
        dialog.current?.close();
        void act(async () => {
          try {
            await post("/api/v1/setup/connection", connectBody());
          } catch (error) {
            const account = draft?.broker === "alpaca" ? notFlatAccount(error) : undefined;
            if (!account) throw error;
            setFlat(account); setFlattenConfirmation(""); flattenDialog.current?.showModal();
            return;
          }
          await finish();
        });
      }}>
        <h2 id="paper-connect-title">Connect this paper account?</h2>
        <p>This validates a flat paper account and establishes its starting balance. It cannot bypass the kill switch.</p>
        {Object.keys(status.active_runs).length > 0 && <p><strong>Previous paper runs will be archived, not deleted.</strong> The validation clock restarts. This human-confirmed baseline change can clear a loss or drawdown halt. Nothing is closed or cancelled unless you separately approve it.</p>}
        <label>Type CONNECT PAPER ACCOUNT<input autoComplete="off" value={confirmation} onChange={(e) => setConfirmation(e.target.value)} /></label>
        <div className="row"><button type="button" onClick={() => { dialog.current?.close(); setDraft(undefined); setConfirmation(""); }}>Cancel</button>
          <Continue disabled={confirmation !== "CONNECT PAPER ACCOUNT"}>Validate and connect paper account</Continue></div>
      </form>
    </dialog>
    <dialog ref={flattenDialog} onCancel={cancelFlatten} aria-labelledby="paper-flatten-title">
      <form className="stack" onSubmit={(e) => {
        e.preventDefault();
        flattenDialog.current?.close();
        void act(async () => {
          if (!draft || !flat) throw new Error("Enter the paper connection again.");
          await post("/api/v1/setup/connection/flatten", {
            key_id: draft.key_id, secret_key: draft.secret_key,
            state_digest: flat.state_digest, confirmation: flattenConfirmation, reason,
          });
          setFlat(undefined); setFlattenConfirmation("");
          await post("/api/v1/setup/connection", connectBody());
          await finish();
        });
      }}>
        <h2 id="paper-flatten-title">Close this account&apos;s positions and orders?</h2>
        {flat && <>
          <p>This paper account is not empty: {flat.position_count} open position{flat.position_count === 1 ? "" : "s"} and {flat.open_orders} working order{flat.open_orders === 1 ? "" : "s"}.</p>
          {flat.positions.length > 0 && <ul>{flat.positions.map((p) => <li key={p.symbol}>{p.symbol}: {p.qty} shares</li>)}
            {flat.position_count > flat.positions.length && <li>and {flat.position_count - flat.positions.length} more</li>}</ul>}
        </>}
        <p><strong>If you approve, setup cancels every open order, including protective stops, and closes every position at market through the Alpaca paper API.</strong> This uses paper money only and cannot be undone. Setup then connects the account and archives any previous paper run. Positions can be closed only while the US market is open.</p>
        <label>Type FLATTEN PAPER ACCOUNT<input autoComplete="off" value={flattenConfirmation} onChange={(e) => setFlattenConfirmation(e.target.value)} /></label>
        <div className="row"><button type="button" onClick={cancelFlatten}>Keep positions and cancel</button>
          <Continue disabled={flattenConfirmation !== "FLATTEN PAPER ACCOUNT"}>Close positions and connect</Continue></div>
      </form>
    </dialog>
  </div>;
}

export function ClaudeKeyStep({ status, act, reload, reason = SETUP_REASON }: Props) {
  const [message, setMessage] = useState<string>();
  const version = status.credential_versions["llm.anthropic"] ?? 0;
  function save(e: FormEvent<HTMLFormElement>) {
    const { get, form } = values(e);
    void act(async () => {
      setMessage(undefined);
      await post("/api/v1/setup/llm/anthropic", { expected_version: version, reason, api_key: get("api_key") });
      form.reset();
      await reload();
      setMessage("Claude API key saved encrypted. It is used by the paper-only Claude trader when that strategy is enabled in Settings.");
    });
  }
  function clear() {
    void act(async () => {
      setMessage(undefined);
      await post("/api/v1/setup/llm/anthropic", { expected_version: version, reason, clear: true });
      await reload();
      setMessage("Saved Claude API key removed. The ANTHROPIC_API_KEY environment variable is used if the host sets one.");
    });
  }
  return <section className="stack" aria-labelledby="claude-key">
    <h3 id="claude-key">Claude API key (optional)</h3>
    <p>Used only by the <strong>claude_trader</strong> strategy, which is paper-only and off by default. Each session it makes one Claude API call that costs money; the strategy stops calling once its monthly budget is reached. The key is not tested online here; a bad key shows up as an API error and the strategy holds.</p>
    <p><strong>{version > 0 ? `Saved (revision ${version})` : "No saved key"}</strong>{version > 0 ? "" : ": the ANTHROPIC_API_KEY environment variable is used if set."}</p>
    <p><a href="https://platform.claude.com/settings/keys" target="_blank" rel="noreferrer">Create a key in the Claude Console</a></p>
    <form className="stack" onSubmit={save}>
      <Field label="Claude API key" name="api_key" type="password" autoComplete="off" />
      <Continue disabled={!status.vault_ready}>Save Claude API key</Continue>
    </form>
    {version > 0 && <button type="button" onClick={clear}>Remove saved Claude API key</button>}
    {message && <p role="status">{message}</p>}
  </section>;
}

export function ProviderStep({ status, act, done, reload, reason = SETUP_REASON, standalone = false }: Props) {
  const [message, setMessage] = useState<string>();
  const savedExtraProviders = status.providers.some((provider) => (status.credential_versions[`provider.${provider.name}`] ?? 0) > 0);
  const sources = [
    { capability: "bars", title: "Price history", provider: "alpaca", providerName: "Alpaca", url: "https://app.alpaca.markets/signup", required: true },
    { capability: "earnings", title: "Earnings", provider: "finnhub", providerName: "Finnhub", url: "https://finnhub.io/register", required: false },
    { capability: "instruments", title: "Company information", provider: "polygon", providerName: "Polygon", url: "https://polygon.io/dashboard/signup", required: false },
  ] as const;

  function saveProvider(e: FormEvent<HTMLFormElement>, provider: string, providerName: string) {
    const { get, form } = values(e);
    void act(async () => {
      setMessage(undefined);
      await post(`/api/v1/setup/providers/${provider}`, {
        expected_version: status.credential_versions[`provider.${provider}`] ?? 0,
        reason,
        ...(provider === "alpaca" ? { key_id: get("key_id"), secret_key: get("secret_key") } : { api_key: get("api_key") }),
      });
      form.reset();
      await reload();
      setMessage(`${providerName} keys passed an online data-access test and were saved encrypted.`);
    });
  }

  return <div className="stack">
    <p>Alpaca paper keys normally include market prices. Earnings and company information are optional. Keys are tested against the provider before saving. Previously saved or externally configured keys must be entered again to verify them here.</p>
    {sources.map(({ capability, title, provider, providerName, url, required }) => {
      const configured = status.data_routing[capability];
      const verified = configured && status.verified_data_routing?.[capability] === configured;
      return <section key={capability} className={`setup-provider${verified ? " setup-provider-configured" : ""}`} aria-labelledby={`provider-${capability}`}>
        <h3 id={`provider-${capability}`}>{title} {required ? "(required)" : "(optional)"}</h3>
        <p><strong>{verified ? `Verified: ${configured}` : configured ? `Configured but not verified: ${configured}` : "Not configured"}</strong></p>
        <p><a href={url} target="_blank" rel="noreferrer">Create an account with {providerName}</a></p>
        <form className="stack" onSubmit={(e) => saveProvider(e, provider, providerName)}>
          {provider === "alpaca" ? <><Field label="Alpaca data key ID" name="key_id" autoComplete="off" /><Field label="Alpaca data secret key" name="secret_key" type="password" autoComplete="off" /></> :
            <Field label={`${providerName} API key`} name="api_key" type="password" autoComplete="off" />}
          <Continue disabled={!status.vault_ready}>Test and save {providerName} keys</Continue>
        </form>
      </section>;
    })}
    <details>
      <summary>Optional economic data (Alpha Vantage)</summary>
      <p><a href="https://www.alphavantage.co/support/#api-key" target="_blank" rel="noreferrer">Get an Alpha Vantage API key</a></p>
      <form className="stack" onSubmit={(e) => saveProvider(e, "alpha_vantage", "Alpha Vantage")}>
        <Field label="Alpha Vantage API key" name="api_key" type="password" autoComplete="off" />
        <Continue disabled={!status.vault_ready}>Test and save Alpha Vantage keys</Continue>
      </form>
    </details>
    {message && <p role="status">{message}</p>}
    {!standalone && <button className="primary" disabled={!status.data_routing.bars} onClick={() => { void act(() => done("providers", !savedExtraProviders)); }}>Continue with configured data sources</button>}
    {!status.data_routing.bars && <p className="error">Price history is required. Connect Alpaca paper keys or an Alpaca data key before continuing.</p>}
  </div>;
}

export function NotificationStep({ status, act, done, reload, reason = SETUP_REASON, standalone = false }: Props) {
  const [message, setMessage] = useState<string>();
  return <div className="stack">
    <p>Get reports and operational alerts by e-mail or webhook. Connection details stay encrypted. If you skip both, events remain visible in the dashboard, but this host cannot tell you about an outage externally.</p>
    <p className="muted small">Saving replaces the complete e-mail connection, including optional credentials. Existing secrets are never displayed or restored into this form.</p>
    <form className="stack" onSubmit={(e) => {
      const { get, form } = values(e);
      void act(async () => {
        await post("/api/v1/setup/email", {
          expected_version: status.credential_versions["notifications.email"] ?? 0, reason,
          host: get("host"), port: Number(get("port")), security: get("security"),
          username: get("username"), password: get("password"), from_address: get("from"),
          to: get("to").split(",").map((address) => address.trim()).filter(Boolean),
        });
        form.reset(); await reload(); setMessage("Encrypted e-mail settings saved. Send a test before continuing.");
      });
    }}>
      <div className="grid settings-fields"><Field label="SMTP host" name="host" autoComplete="off" />
        <Field label="SMTP port" name="port" type="number" defaultValue="587" />
        <label className="setup-field">Connection security<select name="security" defaultValue="starttls"><option value="starttls">STARTTLS</option><option value="ssl">TLS</option><option value="none">No TLS: localhost relay only</option></select></label>
        <Field label="SMTP username (optional)" name="username" required={false} autoComplete="off" />
        <Field label="SMTP password (optional)" name="password" type="password" required={false} autoComplete="off" />
        <Field label="Sender e-mail" name="from" type="email" />
      </div>
      <Field label="Recipient e-mails, separated by commas" name="to" />
      <Continue disabled={!status.vault_ready}>Save encrypted e-mail settings</Continue>
    </form>
    {message && <p role="status">{message}</p>}
    <details><summary>Webhook delivery instead of, or alongside, e-mail</summary>
      <WebhookSettings reason={reason} disabled={!status.writable || !status.vault_ready} onSaved={reload} />
    </details>
    <div className="row">
      <button disabled={!status.notifications.email_configured} onClick={() => void act(async () => {
        setMessage(undefined);
        const result = await post<Notification>("/api/v1/notifications/test");
        if (!result.channels.includes("email")) throw new Error(`The e-mail test was not delivered: ${result.reason ?? result.status}. Check the mail settings and try again.`);
        setMessage(`Test accepted through ${result.channels.join(", ")}. Check the recipient mailbox.${result.reason ? ` Delivery issue: ${result.reason}` : ""}`);
      })}>Send test e-mail</button>
      {!standalone && <><button className="primary" disabled={!status.notifications.channels.some((channel) => channel !== "log")} onClick={() => void act(() => done("notifications"))}>Continue with notifications</button>
      <button onClick={() => void act(() => done("notifications", true))}>Skip external notifications</button></>}
    </div>
  </div>;
}

export function ProfileStep({ act, done }: Props) {
  const settings = useApi<SettingsState>("/api/v1/settings");
  const profiles = useApi<Profile[]>("/api/v1/settings/profiles");
  const [selected, setSelected] = useState("conservative");
  const [preview, setPreview] = useState<Preview>();
  const choice = profiles.data?.find((profile) => profile.name === selected);
  const current = settings.data;
  return <div className="stack">
    <p>Conservative is a smaller starting point. Every profile respects this installation&apos;s hard ceilings. You can tighten limits later without a restart.</p>
    <Loading error={settings.error ?? profiles.error} loading={settings.loading || profiles.loading} />
    <div className="grid settings-profiles">{profiles.data?.map((profile) => <label className="panel" key={profile.name}>
      <span className="setup-check"><input type="radio" name="profile" value={profile.name} checked={selected === profile.name} onChange={() => { setSelected(profile.name); setPreview(undefined); }} /><strong>{profile.name}</strong></span>
      <p>{profile.description}</p><dl className="setup-limits">{RISK_FIELDS.map(([key, label, unit]) => <div key={key}><dt>{label}</dt><dd>{unit === "percent" ? pct(profile.risk[key], 2) : unit === "dollars" ? money(profile.risk[key], 0) : profile.risk[key]}</dd></div>)}</dl>
      {profile.capped_fields.length > 0 && <p>Some values were reduced to this host&apos;s tighter ceilings.</p>}
    </label>)}</div>
    {choice && current && <>
      <button onClick={() => void act(async () => { setPreview(await post<Preview>("/api/v1/settings/preview", { expected_version: current.version, patch: { risk: choice.risk } })); })}>Review profile changes</button>
      {preview && <><Changes preview={preview} /><button className="primary" onClick={() => void act(async () => {
        await post("/api/v1/settings", { expected_version: current.version, patch: { risk: choice.risk }, reason: SETUP_REASON });
        await done("risk");
      })}>Apply reviewed profile and continue</button></>}
    </>}
  </div>;
}

const EVIDENCE: Record<string, { trades: number; total: string; drawdown: string; oos?: string }> = {
  trend_following: { trades: 467, total: "+18.0%", drawdown: "4.8%", oos: "+5.2%; Sharpe 0.48; rejected" },
  breakout: { trades: 227, total: "+15.6%", drawdown: "5.4%", oos: "+5.0%; Sharpe 0.47; rejected" },
  relative_strength: { trades: 538, total: "+19.9%", drawdown: "6.1%", oos: "+2.2%; Sharpe 0.18; rejected" },
  momentum: { trades: 1035, total: "+16.1%", drawdown: "6.4%" },
  volume: { trades: 110, total: "+7.6%", drawdown: "4.5%" },
  mean_reversion: { trades: 30, total: "+0.4%", drawdown: "0.8%" },
  ma_crossover: { trades: 212, total: "+0.8%", drawdown: "8.0%" },
  pullback: { trades: 110, total: "-5.8%", drawdown: "8.1%" },
};

export function StrategyStep({ act, done }: Props) {
  const settings = useApi<SettingsState>("/api/v1/settings");
  const strategies = useApi<Strategy[]>("/api/v1/strategies");
  const benches = useApi<{ strategies: { strategy: string; benched: boolean; reason: string | null }[] }>("/api/v1/autopilot/strategies");
  const [draft, setDraft] = useState<Record<string, boolean>>();
  const [preview, setPreview] = useState<Preview>();
  const current = settings.data;
  const loaded = Boolean(current && strategies.data && benches.data && !settings.error && !strategies.error && !benches.error);
  const benched = new Set(benches.data?.strategies.filter((item) => item.benched).map((item) => item.strategy));
  const enabled = draft ?? Object.fromEntries(Object.entries(current?.config.strategies ?? {}).map(([name, value]) => [name, value.enabled && !benched.has(name)]));
  const patch = { strategies: Object.fromEntries(Object.entries(enabled).map(([name, value]) => [name, { enabled: value }])) };
  return <div className="stack">
    <p><strong>No strategy passed walk-forward validation.</strong> Paper trading gathers evidence, not guaranteed returns. Enabled strategies are candidates, not proven winners.</p>
    <p className="muted small">Published historical simulation: 2021-08-02 to 2026-12-04, IEX data, after estimated costs. These are not your paper results.</p>
    <Loading error={settings.error ?? strategies.error ?? benches.error} loading={settings.loading || strategies.loading || benches.loading} />
    {strategies.data?.map((strategy) => {
      const evidence = EVIDENCE[strategy.name];
      return <label className="panel setup-strategy" key={strategy.name}><span className="setup-check"><input type="checkbox" disabled={!loaded} checked={enabled[strategy.name] ?? false} onChange={(e) => { setDraft({ ...enabled, [strategy.name]: e.target.checked }); setPreview(undefined); }} /><strong>{strategy.name.replaceAll("_", " ")}</strong></span>
        <p>{strategy.description}</p>
        {evidence ? <p className="small">{evidence.trades} historical trades | total return {evidence.total} | maximum <abbr title="The largest decline from a previous equity peak.">drawdown</abbr> {evidence.drawdown}. Out of sample: {evidence.oos ?? "not walk-forward tested in the published comparison"}.</p> : <p>No published backtest for this strategy.</p>}
        {benched.has(strategy.name) && <p className="error">Auto-benched. Checking this box explicitly restarts its paper-evidence sample; it does not increase allocation.</p>}
      </label>;
    })}
    <a href="https://github.com/nkleven/claude-stocks/blob/main/docs/BACKTEST_RESULTS.md" target="_blank" rel="noreferrer">Read the complete historical evidence and its limitations</a>
    {current && loaded && <>
      <button disabled={!Object.values(enabled).some(Boolean)} onClick={() => void act(async () => { setPreview(await post<Preview>("/api/v1/settings/preview", { expected_version: current.version, patch })); })}>Review strategy changes</button>
      {preview && <><Changes preview={preview} /><button className="primary" onClick={() => void act(async () => {
        await post("/api/v1/settings", { expected_version: current.version, patch, reason: SETUP_REASON, resume_benched: Object.keys(enabled).filter((name) => enabled[name] && benched.has(name)) });
        await done("strategies");
      })}>Save reviewed strategies and continue</button></>}
    </>}
  </div>;
}

export function ReviewStep({ status, act }: Props) {
  const settings = useApi<SettingsState>("/api/v1/settings");
  const controls = useApi<{ state: string; reason: string }>("/api/v1/autopilot");
  const current = settings.data;
  const ready = firstIncomplete(status) === 7 && Boolean(status.data_routing.bars) && settings.data?.config_sha256 === status.config_sha256;
  return <div className="stack">
    <p>Starting performs one more clean paper-account reconciliation. It requests scheduled trading; it does not immediately buy a stock. Initial data jobs and risk checks must succeed first.</p>
    <Loading error={settings.error ?? controls.error} loading={settings.loading || controls.loading} />
    <dl className="setup-limits">
      <div><dt>Account</dt><dd>{status.broker} paper - run {status.paper_run_id}</dd></div>
      <div><dt>Verified paper equity</dt><dd>{status.equity === null ? "Not available" : money(status.equity)}</dd></div>
      <div><dt>Sign-in protection</dt><dd>{status.mfa_enabled ? "Authenticator and one-use recovery codes" : "Password only"}</dd></div>
      <div><dt>Price history</dt><dd>{status.data_routing.bars ?? "Missing"}</dd></div>
      <div><dt>External notifications</dt><dd>{status.progress.notifications ? "Skipped; dashboard records only" : status.notifications.channels.join(", ")}</dd></div>
      <div><dt>Selected strategies</dt><dd>{current ? Object.entries(current.config.strategies).filter(([, value]) => value.enabled).map(([name]) => name.replaceAll("_", " ")).join(", ") || "None selected" : "Loading saved strategies..."}</dd></div>
      <div><dt>Trading window (New York time)</dt><dd>{current ? `${current.config.schedule.trading_window_start} to ${current.config.schedule.trading_window_end}` : "Loading saved trading window..."}</dd></div>
    </dl>
    {current && <details><summary>Review every saved risk limit</summary><dl className="setup-limits">{RISK_FIELDS.map(([key, label, unit]) => <div key={key}><dt>{label}</dt><dd>{unit === "percent" ? pct(current.config.risk[key], 2) : unit === "dollars" ? money(current.config.risk[key], 0) : current.config.risk[key]}</dd></div>)}</dl></details>}
    {controls.data?.state === "halted" && <p className="error">{controls.data.reason} <Link href="/risk">Review the Risk page</Link>.</p>}
    {!ready && !settings.loading && !controls.loading && <p className="error">Finish the unfinished steps and reload this review after changing settings or connections.</p>}
    <button className="primary" disabled={!ready || controls.loading || !!controls.error || controls.data?.state === "halted"} onClick={() => void act(async () => {
      await post("/api/v1/setup/start", { expected_version: status.version, expected_config_sha256: status.config_sha256,
        expected_credentials: status.credential_versions, expected_paper_run_id: status.paper_run_id, reason: SETUP_REASON });
      window.location.assign("/");
    })}>Start autopilot</button>
    <p className="muted small">Reviewing configuration {status.config_sha256.slice(0, 12)}. Pause on Home stops new entries, not protective exits. The kill switch is separate.</p>
  </div>;
}
