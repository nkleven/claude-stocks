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

  function connect() {
    if (stopped) return;
    source = new EventSource("/api/v1/events/stream");
    const current = source;
    current.addEventListener("refresh", () => {
      if (stopped || source !== current) return;
      delay = 3_000;
      publish(true, true);
    });
    const reconnect = () => {
      if (stopped || source !== current) return;
      current.close();
      source = undefined;
      publish(false, true);
      timer = setTimeout(connect, delay);
      delay = Math.min(delay * 2, 60_000);
    };
    current.onerror = reconnect;
    current.addEventListener("unavailable", reconnect);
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
