"use client";

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { api } from "./api";
import { liveConnected, liveRevision, serverDisconnected, serverRevision, subscribeLive } from "./liveUpdates";

export interface ApiState<T> {
  data: T | undefined;
  error: string | undefined;
  loading: boolean;
  reload: () => void;
}

/** Opt-in refreshing views use SSE invalidations, with polling while disconnected. */
export function useApi<T>(path: string | null, refreshMs?: number): ApiState<T> {
  const [data, setData] = useState<T>();
  const [error, setError] = useState<string>();
  const [loading, setLoading] = useState(path !== null);
  const seq = useRef(0);
  const connected = useSyncExternalStore(subscribeLive, liveConnected, serverDisconnected);
  const revision = useSyncExternalStore(subscribeLive, liveRevision, serverRevision);
  const refresh = refreshMs ? revision : 0;

  const load = useCallback(() => {
    if (path === null) return;
    const mine = ++seq.current;
    setLoading(true);
    api<T>(path)
      .then((d) => {
        if (mine === seq.current) {
          setData(d);
          setError(undefined);
        }
      })
      .catch((e: Error) => mine === seq.current && setError(e.message))
      .finally(() => mine === seq.current && setLoading(false));
  }, [path]);

  useEffect(() => {
    load();
    return () => { seq.current += 1; };
  }, [load, refresh]);

  useEffect(() => {
    if (!refreshMs || connected) return;
    const id = window.setInterval(load, refreshMs);
    return () => window.clearInterval(id);
  }, [load, refreshMs, connected]);

  return { data, error, loading, reload: load };
}
