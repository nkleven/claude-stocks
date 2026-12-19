// Passkeys (WebAuthn) in the browser. The API sends WebAuthn options as JSON with
// base64url strings; the browser API wants ArrayBuffers, and its responses must go
// back as base64url JSON. Nothing here is kept in browser storage.

import { acceptSession, ApiError, post, type Session } from "@/lib/api";

export interface Passkey {
  id: number;
  name: string;
  created_at: string;
  last_used_at: string | null;
  backed_up: boolean;
}

export interface PasskeyAdded {
  passkey: Passkey;
  recovery_codes: string[] | null;
}

interface Ceremony<T> { ceremony: string; options: T }

// WebAuthn JSON is loosely typed; the browser and server validate it.
type Json = Record<string, any>;

export function fromBase64url(value: string): ArrayBuffer {
  const base64 = value.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (value.length % 4)) % 4);
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  return bytes.buffer;
}

export function toBase64url(buffer: ArrayBuffer | ArrayBufferView): string {
  const bytes = buffer instanceof ArrayBuffer ? new Uint8Array(buffer) : new Uint8Array(buffer.buffer, buffer.byteOffset, buffer.byteLength);
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** Why passkeys cannot work on this page, or undefined when they can. */
export function passkeyProblem(): string | undefined {
  if (typeof window === "undefined") return undefined;
  const host = window.location.hostname;
  if (/^\d{1,3}(\.\d{1,3}){3}$/.test(host) || host.includes(":") || host.startsWith("[")) {
    return `Passkeys need a host name, not an IP address. Open ${window.location.protocol}//localhost${window.location.port ? `:${window.location.port}` : ""} instead.`;
  }
  if (!window.isSecureContext) return "Passkeys need HTTPS, except on localhost.";
  if (!("PublicKeyCredential" in window) || !navigator.credentials) return "This browser does not support passkeys.";
  return undefined;
}

/** Turn the browser's "cancelled" errors into one plain sentence. */
export function passkeyErrorMessage(cause: unknown, fallback: string): string {
  if (cause instanceof DOMException) {
    if (cause.name === "NotAllowedError" || cause.name === "AbortError") return "The passkey request was cancelled or timed out.";
    if (cause.name === "InvalidStateError") return "This device already holds a passkey for this account.";
    if (cause.name === "SecurityError") return "The browser refused passkeys on this address. Use localhost or the HTTPS address.";
  }
  return cause instanceof Error ? cause.message : fallback;
}

function creationOptions(options: Json): PublicKeyCredentialCreationOptions {
  return {
    ...options,
    challenge: fromBase64url(options.challenge),
    user: { ...options.user, id: fromBase64url(options.user.id) },
    excludeCredentials: (options.excludeCredentials ?? []).map((c: Json) => ({ ...c, id: fromBase64url(c.id) })),
  } as PublicKeyCredentialCreationOptions;
}

function requestOptions(options: Json): PublicKeyCredentialRequestOptions {
  return {
    ...options,
    challenge: fromBase64url(options.challenge),
    allowCredentials: (options.allowCredentials ?? []).map((c: Json) => ({ ...c, id: fromBase64url(c.id) })),
  } as PublicKeyCredentialRequestOptions;
}

function registrationJson(credential: PublicKeyCredential): Json {
  const response = credential.response as AuthenticatorAttestationResponse;
  return {
    id: credential.id,
    rawId: toBase64url(credential.rawId),
    type: credential.type,
    response: {
      clientDataJSON: toBase64url(response.clientDataJSON),
      attestationObject: toBase64url(response.attestationObject),
      transports: typeof response.getTransports === "function" ? response.getTransports() : [],
    },
    clientExtensionResults: credential.getClientExtensionResults(),
    authenticatorAttachment: credential.authenticatorAttachment ?? undefined,
  };
}

function assertionJson(credential: PublicKeyCredential): Json {
  const response = credential.response as AuthenticatorAssertionResponse;
  return {
    id: credential.id,
    rawId: toBase64url(credential.rawId),
    type: credential.type,
    response: {
      clientDataJSON: toBase64url(response.clientDataJSON),
      authenticatorData: toBase64url(response.authenticatorData),
      signature: toBase64url(response.signature),
      userHandle: response.userHandle ? toBase64url(response.userHandle) : undefined,
    },
    clientExtensionResults: credential.getClientExtensionResults(),
  };
}

/** Create a passkey on this device (or a phone, or a password manager) and save it. */
export async function registerPasskey(name: string): Promise<PasskeyAdded> {
  const problem = passkeyProblem();
  if (problem) throw new Error(problem);
  const started = await post<Ceremony<Json>>("/api/v1/auth/passkeys/register/options");
  let credential: Credential | null;
  try {
    credential = await navigator.credentials.create({ publicKey: creationOptions(started.options) });
  } catch (cause) {
    throw new Error(passkeyErrorMessage(cause, "The passkey was not created."));
  }
  if (!credential) throw new Error("The passkey was not created.");
  return post<PasskeyAdded>("/api/v1/auth/passkeys/register", {
    ceremony: started.ceremony,
    name,
    credential: registrationJson(credential as PublicKeyCredential),
  });
}

export function removePasskey(id: number, password: string): Promise<Passkey[]> {
  return post<Passkey[]>(`/api/v1/auth/passkeys/${id}/remove`, { password });
}

/** Sign in with a passkey this browser, phone or password manager holds. No username
 * or password: the browser offers the passkeys saved for this address. */
export async function signInWithPasskey(): Promise<Session> {
  const problem = passkeyProblem();
  if (problem) throw new Error(problem);
  const headers = { "Content-Type": "application/json" };
  const started = await fetch("/api/v1/auth/passkeys/login/options", { method: "POST", credentials: "same-origin", headers });
  const options = await started.json().catch(() => null) as Ceremony<Json> | { detail?: string } | null;
  if (!started.ok || !options || !("ceremony" in options)) {
    throw new ApiError(started.status, (options as { detail?: string } | null)?.detail ?? "Passkey sign-in is unavailable. Use your password.");
  }
  let credential: Credential | null;
  try {
    credential = await navigator.credentials.get({ publicKey: requestOptions(options.options) });
  } catch (cause) {
    throw new Error(passkeyErrorMessage(cause, "No passkey was used."));
  }
  if (!credential) throw new Error("No passkey was used.");
  const res = await fetch("/api/v1/auth/passkeys/session", {
    method: "POST",
    credentials: "same-origin",
    headers,
    body: JSON.stringify({ ceremony: options.ceremony, credential: assertionJson(credential as PublicKeyCredential) }),
  });
  const body = await res.json().catch(() => null);
  if (!res.ok) {
    const detail = body && typeof body.detail === "string" ? body.detail : "The passkey was not accepted. Use your password.";
    throw new ApiError(res.status, detail);
  }
  return acceptSession(body);
}
