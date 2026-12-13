import { useEffect, useState } from "react";
import { useQueryClient, type QueryClient, type QueryKey } from "@tanstack/react-query";
import { API_BASE } from "./api";
import { useToast } from "./components/Toast";
import { commandLabel } from "./format";
import type { SSEMessage } from "./types";

/** IDs of commands started from this UI (finished toasts are shown for these). */
export const userCommandIds = new Set<number>();

/** Fixed windows keep progress updates flowing even during long bursts. */
export function liveBatch(qc: QueryClient) {
  const pending = new Map<string, QueryKey>();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let disconnected = false;
  function reset() {
    clearTimeout(timer);
    timer = undefined;
    pending.clear();
  }
  function flush() {
    for (const key of pending.values()) {
      if (key.length > 1 && pending.has(JSON.stringify([key[0]]))) continue;
      void qc.invalidateQueries({ queryKey: key });
    }
    reset();
  }
  return {
    add(key: QueryKey) {
      pending.set(JSON.stringify(key), key);
      timer ??= setTimeout(flush, 300);
    },
    disconnect() { disconnected = true; },
    open() {
      if (!disconnected) return;
      disconnected = false;
      reset();
      userCommandIds.clear();
      // SSE does not replay missed updates. Revalidate active views and mark idle ones stale.
      void qc.invalidateQueries();
    },
    reset,
  };
}

/** Connects to /api/v1/events once and maps events onto react-query invalidations + toasts. */
export function useLiveEvents(enabled: boolean): boolean {
  const qc = useQueryClient();
  const toast = useToast();
  const [connected, setConnected] = useState(false);

  useEffect(() => {
    if (!enabled || typeof EventSource === "undefined") return;
    const es = new EventSource(`${API_BASE}/events`, { withCredentials: true });
    const batch = liveBatch(qc);
    es.onopen = () => { batch.open(); setConnected(true); };
    es.onerror = () => { batch.disconnect(); setConnected(false); };
    es.onmessage = (ev) => {
      let msg: SSEMessage;
      try {
        msg = JSON.parse(ev.data) as SSEMessage;
      } catch {
        return;
      }
      const t = msg.type || "";
      const id = msg.data?.id as number | undefined;
      if (/^(movie|series|history|import|download)\./.test(t)) batch.add(["activityStats"]);
      if (t.startsWith("movie.")) {
        batch.add(["movies"]);
        if (id) batch.add(["movie", id]);
        batch.add(["dashboard"]);
        batch.add(["wanted"]);
        batch.add(["calendar"]);
      } else if (t.startsWith("series.") || t.startsWith("episode")) {
        batch.add(["series", "directory"]);
        batch.add(["series", "details"]);
        batch.add(["series", "summary"]);
        if (id) {
          batch.add(["series", id]);
          batch.add(["episodes", id]);
        }
        batch.add(["dashboard"]);
        batch.add(["wanted"]);
        batch.add(["calendar"]);
      } else if (t === "queue.updated" || t.startsWith("queue.")) {
        batch.add(["queue"]);
        batch.add(["dashboard"]);
      } else if (t === "command.finished") {
        const name = String(msg.data?.name ?? "");
        const status = String(msg.data?.status ?? "");
        batch.add(["commands"]);
        batch.add(["tasks"]);
        if (name.includes("library_audit")) batch.add(["systemTools"]);
        const silent = /check_downloads|health_check|housekeeping/.test(name);
        // a command may have changed a lot – refresh the usual suspects
        let keys: string[];
        if (/health_check/.test(name)) keys = ["health"];
        else if (/check_downloads/.test(name)) keys = ["queue", "history", "dashboard"];
        else if (/housekeeping/.test(name)) keys = ["health", "history"];
        else keys = ["movies", "series", "movie", "episodes", "queue", "history", "dashboard", "wanted",
          "health", "indexers", "indexers-usage", "indexer-usage", "blocklist"];
        for (const k of keys) batch.add([k]);
        const mine = userCommandIds.has(Number(msg.data?.id));
        userCommandIds.delete(Number(msg.data?.id));
        const scheduled = name.startsWith("task:") && !mine;
        if (status === "failed" && (!scheduled || !silent)) toast.error(`${commandLabel(name)} fehlgeschlagen`, String(msg.data?.error ?? ""));
        else if (status !== "failed" && (mine || (!silent && !scheduled))) toast.success(`${commandLabel(name)} abgeschlossen`);
      } else if (t.startsWith("command.")) {
        batch.add(["commands"]);
        batch.add(["tasks"]);
      } else if (t.startsWith("indexer")) {
        batch.add(["indexers"]);
        batch.add(["indexers-usage"]);
      } else if (t.startsWith("history") || t.startsWith("download") || t.startsWith("import")) {
        batch.add(["history"]);
        batch.add(["queue"]);
      }
    };
    return () => {
      batch.reset();
      es.close();
      setConnected(false);
    };
  }, [enabled, qc, toast]);

  return connected;
}
