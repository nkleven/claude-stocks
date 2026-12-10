import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api, clearSession } from "./api";
import { liveConnected, liveRevision, startLiveUpdates } from "./liveUpdates";
import { useApi } from "./useApi";

vi.mock("./api", () => ({ api: vi.fn(), clearSession: vi.fn() }));

class Source {
  static instances: Source[] = [];
  handlers = new Map<string, (event?: { data: string }) => void>();
  onerror: (() => void) | null = null;
  closed = false;
  constructor(public url: string) { Source.instances.push(this); }
  addEventListener(name: string, handler: (event?: { data: string }) => void) { this.handlers.set(name, handler); }
  close() { this.closed = true; }
  emit(name: string, data?: unknown) {
    this.handlers.get(name)?.(data === undefined ? undefined : { data: JSON.stringify(data) });
  }
}

function Readout({ refresh }: { refresh?: number }) {
  const state = useApi<{ value: string }>("/example", refresh);
  return <p>{state.data?.value ?? "Waiting"}</p>;
}

let stop: (() => void) | undefined;
beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", Source);
  Source.instances = [];
  vi.mocked(api).mockReset().mockResolvedValue({ value: "Stored evidence" });
  vi.mocked(clearSession).mockClear();
});
afterEach(() => {
  cleanup();
  stop?.(); stop = undefined;
  vi.useRealTimers(); vi.unstubAllGlobals();
});

describe("live refresh with polling fallback", () => {
  it("stops periodic polling while live and resumes it after a stream failure", async () => {
    await act(async () => { render(<Readout refresh={1_000} />); });
    expect(api).toHaveBeenCalledTimes(1);
    await act(async () => { vi.advanceTimersByTime(1_000); });
    expect(api).toHaveBeenCalledTimes(2);
    stop = startLiveUpdates();
    const source = Source.instances[0];
    expect(source.url).toBe("/api/v1/events/stream");
    await act(async () => { source.emit("refresh"); });
    expect(liveConnected()).toBe(true);
    const liveCalls = vi.mocked(api).mock.calls.length;
    await act(async () => { vi.advanceTimersByTime(5_000); });
    expect(api).toHaveBeenCalledTimes(liveCalls);
    await act(async () => { source.onerror?.(); });
    expect(source.closed).toBe(true);
    expect(liveConnected()).toBe(true); // a planned stream end reconnects quietly
    await act(async () => { vi.advanceTimersByTime(250); });
    const retry = Source.instances[1];
    await act(async () => { retry.onerror?.(); });
    expect(retry.closed).toBe(true);
    expect(liveConnected()).toBe(false);
    const fallbackCalls = vi.mocked(api).mock.calls.length;
    await act(async () => { vi.advanceTimersByTime(1_000); });
    expect(api).toHaveBeenCalledTimes(fallbackCalls + 1);
  });

  it("reconnects after a planned stream end without a disconnect or a duplicate refresh", async () => {
    stop = startLiveUpdates();
    const first = Source.instances[0];
    await act(async () => { first.emit("refresh", { revision: "r1" }); });
    const before = liveRevision();
    await act(async () => { first.onerror?.(); });
    expect(liveConnected()).toBe(true);
    await act(async () => { vi.advanceTimersByTime(250); });
    const second = Source.instances[1];
    await act(async () => { second.emit("refresh", { revision: "r1" }); });
    expect(liveConnected()).toBe(true);
    expect(liveRevision()).toBe(before);
    await act(async () => { second.emit("refresh", { revision: "r2" }); });
    expect(liveRevision()).toBe(before + 1);
  });

  it("does not invalidate a static settings editor while the operator is drafting", async () => {
    await act(async () => { render(<Readout />); });
    stop = startLiveUpdates();
    await act(async () => { Source.instances[0].emit("refresh"); });
    expect(api).toHaveBeenCalledTimes(1);
  });

  it("clears revoked session metadata and stops reconnecting after an auth refusal", async () => {
    const signedOut = vi.fn();
    window.addEventListener("ats:signed-out", signedOut);
    stop = startLiveUpdates();
    const source = Source.instances[0];
    source.emit("auth_required");
    expect(clearSession).toHaveBeenCalledOnce();
    expect(signedOut).toHaveBeenCalledOnce();
    expect(source.closed).toBe(true);
    vi.advanceTimersByTime(120_000);
    expect(Source.instances).toHaveLength(1);
    window.removeEventListener("ats:signed-out", signedOut);
  });
});
