"use client";

import { useEffect, useSyncExternalStore } from "react";
import { liveConnected, serverDisconnected, startLiveUpdates, subscribeLive } from "@/lib/liveUpdates";

export function LiveUpdates() {
  const connected = useSyncExternalStore(subscribeLive, liveConnected, serverDisconnected);
  useEffect(startLiveUpdates, []);
  return <span className="small muted" role="status">{connected
    ? "Live updates connected"
    : "Live updates unavailable; automatic polling is active"}</span>;
}
