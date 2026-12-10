"use client";

import { clearSession } from "./api";

type Listener = () => void;
const listeners = new Set<Listener>();
let connected = false;
let revision = 0;

export function subscribeLive(listener: Listener) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
export const liveConnected = () => connected;
export const liveRevision = () => revision;
export const serverDisconnected = () => false;
export const serverRevision = () => 0;

function publish(up: boolean, refresh: boolean) {
  connected = up;
  if (refresh) revision += 1;
  listeners.forEach((listener) => listener());
}

export function startLiveUpdates(): () => void {
  if (typeof EventSource === "undefined") return () => {};
  let stopped = false;
  let source: EventSource | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let delay = 3_000;
  // The server's last announced revision: a reconnect that reports the same one
  // has nothing new, so listeners are not asked to refetch again.
  let seen: string | undefined;

  function connect() {
    if (stopped) return;
    source = new EventSource("/api/v1/events/stream");
    const current = source;
    let healthy = false;
    current.addEventListener("refresh", (event) => {
      if (stopped || source !== current) return;
      healthy = true;
      delay = 3_000;
      let next: string | undefined;
      try { next = String(JSON.parse((event as MessageEvent).data).revision); } catch { next = undefined; }
      const changed = next === undefined || next !== seen;
      seen = next;
      publish(true, changed);
    });
    const retry = (quiet: boolean) => {
      if (stopped || source !== current) return;
      current.close();
      source = undefined;
      if (quiet) {
        // The server ends every stream after about a minute by design. Reconnect
        // without flagging a disconnect; a failed reconnect reports one.
        timer = setTimeout(connect, 250);
        return;
      }
      if (connected) publish(false, false);
      timer = setTimeout(connect, delay);
      delay = Math.min(delay * 2, 60_000);
    };
    current.onerror = () => retry(healthy);
    current.addEventListener("unavailable", () => retry(false));
    current.addEventListener("auth_required", () => {
      if (stopped || source !== current) return;
      current.close();
      source = undefined;
      publish(false, false);
      clearSession();
      window.dispatchEvent(new Event("ats:signed-out"));
    });
  }
  connect();
  return () => {
    stopped = true;
    clearTimeout(timer);
    source?.close();
    publish(false, false);
  };
}
