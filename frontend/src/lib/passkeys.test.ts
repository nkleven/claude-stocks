import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fromBase64url, passkeyProblem, signInWithPasskey, toBase64url } from "./passkeys";

const original = { location: window.location, secure: window.isSecureContext };

function at(url: string, secure = true) {
  Object.defineProperty(window, "location", { configurable: true, value: new URL(url) });
  Object.defineProperty(window, "isSecureContext", { configurable: true, value: secure });
}

beforeEach(() => {
  vi.stubGlobal("localStorage", { setItem: vi.fn(), getItem: vi.fn() });
  Object.defineProperty(window, "PublicKeyCredential", { configurable: true, value: class {} });
  Object.defineProperty(navigator, "credentials", { configurable: true, value: { get: vi.fn(), create: vi.fn() } });
});
afterEach(() => {
  Object.defineProperty(window, "location", { configurable: true, value: original.location });
  Object.defineProperty(window, "isSecureContext", { configurable: true, value: original.secure });
  vi.unstubAllGlobals();
});

describe("base64url", () => {
  it("round-trips bytes without padding or URL-unsafe characters", () => {
    const bytes = new Uint8Array([0, 251, 255, 62, 63, 1, 2]);
    const encoded = toBase64url(bytes);
    expect(encoded).not.toMatch(/[+/=]/);
    expect(new Uint8Array(fromBase64url(encoded))).toEqual(bytes);
  });
});

describe("passkeyProblem", () => {
  it("explains that an IP address cannot hold passkeys and names the localhost address", () => {
    at("http://127.0.0.1:3000/login");
    expect(passkeyProblem()).toContain("http://localhost:3000");
  });
  it("requires a secure context", () => {
    at("http://trading.example/login", false);
    expect(passkeyProblem()).toContain("HTTPS");
  });
  it("is fine on localhost and on HTTPS host names", () => {
    at("http://localhost:3000/login");
    expect(passkeyProblem()).toBeUndefined();
    at("https://trading.example/login");
    expect(passkeyProblem()).toBeUndefined();
  });
});

describe("signInWithPasskey", () => {
  it("sends the browser's signed response as base64url JSON and keeps only session metadata", async () => {
    at("http://localhost:3000/login");
    const bytes = (...values: number[]) => new Uint8Array(values).buffer;
    vi.mocked(navigator.credentials.get).mockResolvedValue({
      id: "AQI", rawId: bytes(1, 2), type: "public-key",
      response: { clientDataJSON: bytes(3), authenticatorData: bytes(4), signature: bytes(5), userHandle: bytes(6) },
      getClientExtensionResults: () => ({}),
    } as unknown as Credential);
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ ceremony: "c".repeat(32), options: { challenge: "AAEC", rpId: "localhost" } })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ username: "operator", role: "admin", expires_at: "2099-01-01T00:00:00Z", mfa: true })));
    vi.stubGlobal("fetch", fetchMock);
    const session = await signInWithPasskey();
    expect(session).toMatchObject({ username: "operator", role: "admin" });
    const challenge = vi.mocked(navigator.credentials.get).mock.calls[0][0]!.publicKey!.challenge as ArrayBuffer;
    expect(Array.from(new Uint8Array(challenge))).toEqual([0, 1, 2]);
    const sent = JSON.parse(fetchMock.mock.calls[1][1].body);
    expect(sent.credential).toMatchObject({ rawId: "AQI", response: { clientDataJSON: "Aw", authenticatorData: "BA", signature: "BQ", userHandle: "Bg" } });
    expect(localStorage.setItem).not.toHaveBeenCalled();
  });

  it("turns a cancelled browser prompt into a plain sentence", async () => {
    at("http://localhost:3000/login");
    vi.mocked(navigator.credentials.get).mockRejectedValue(new DOMException("denied", "NotAllowedError"));
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ ceremony: "c".repeat(32), options: { challenge: "AA" } }))));
    await expect(signInWithPasskey()).rejects.toThrow("cancelled or timed out");
  });
});
