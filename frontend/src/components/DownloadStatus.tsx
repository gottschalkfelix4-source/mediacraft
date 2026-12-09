import { useMemo } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, ArrowUpCircle, PauseCircle } from "lucide-react";
import { api } from "../api";
import { Badge, Progress } from "./ui";
import { fmtDuration, fmtSize } from "../format";
import type { QueueItem } from "../types";

// queue states that belong in the file column (failed/removed/imported fall back to the normal display)
const SHOWN = new Set(["grabbed", "queued", "downloading", "paused", "warning", "completed", "importing", "import_blocked"]);

// when several downloads cover the same item, show the one that is furthest along
const RANK: Record<string, number> = { importing: 7, import_blocked: 6, completed: 5, downloading: 4, warning: 3, paused: 2, queued: 1, grabbed: 0 };

function keep(map: Map<number, QueueItem>, id: number, q: QueueItem) {
  const cur = map.get(id);
  const better = !cur || (RANK[q.status] ?? 0) > (RANK[cur.status] ?? 0)
    || (RANK[q.status] === RANK[cur.status] && (q.progress ?? 0) > (cur.progress ?? 0));
  if (better) map.set(id, q);
}

/** Running downloads keyed by movie id and episode id. Updates live via the queue.updated SSE event. */
export function useDownloads() {
  const { data } = useQuery({ queryKey: ["queue"], queryFn: api.queue, refetchInterval: 30_000 });
  return useMemo(() => {
    const movies = new Map<number, QueueItem>();
    const episodes = new Map<number, QueueItem>();
    for (const q of data ?? []) {
      if (!SHOWN.has(q.status)) continue;
      if (q.movie_id) keep(movies, q.movie_id, q);
      for (const e of q.episode_ids ?? []) keep(episodes, e, q);
    }
    return { movies, episodes };
  }, [data]);
}

/** A file is already there: the download only replaces it, so the file stays in front and this is a hint. */
export function replacesFile(q: QueueItem | undefined, hasFile: boolean): boolean {
  return !!q && hasFile && q.status !== "importing" && q.status !== "import_blocked";
}

export function UpgradeHint({ q }: { q: QueueItem }) {
  const pct = q.status === "completed" ? 100 : q.progress || 0;
  const state = q.status === "completed" ? "wartet auf Import" : q.status === "paused" ? "pausiert" : pct ? `${pct.toFixed(0)} %` : "wartet";
  return (
    <span className="small muted nowrap" title={`Ersatz wird geladen (${state}):
${q.title}${q.download_client ? `
${q.download_client}` : ""}`}>
      <ArrowUpCircle size={12} /> {state}
    </span>
  );
}

export function DownloadStatus({ q, wide }: { q: QueueItem; wide?: boolean }) {
  const tip = `${q.title}${q.download_client ? `\n${q.download_client}` : ""}${q.messages?.length ? "\n" + q.messages.join("\n") : ""}`;
  if (q.status === "importing") {
    const pct = q.import_progress ?? 0;
    return (
      <span className={`dl-status dl-progress ${wide ? "wide" : ""}`} title={`${tip}
Wird in die Bibliothek kopiert`}>
        <Progress value={pct} small tone="success" />
        <span className="small nowrap dl-import-label">Import {q.import_progress != null ? `${pct.toFixed(0)} %` : "…"}</span>
      </span>
    );
  }
  if (q.status === "import_blocked") {
    return (
      <Link to="/activity" className="dl-status" title={tip}>
        <Badge tone="warning">
          <AlertTriangle size={12} /> Import blockiert
        </Badge>
      </Link>
    );
  }
  const pct = q.status === "completed" ? 100 : q.progress || 0;
  const label =
    q.status === "completed" ? "wartet auf Import"
    : q.status === "paused" ? "pausiert"
    : q.status === "grabbed" || q.status === "queued" || (!pct && q.status !== "warning") ? "wartet"
    : `${pct.toFixed(pct < 10 ? 1 : 0)} %${q.eta_seconds ? ` · ${fmtDuration(q.eta_seconds)}` : ""}`;
  return (
    <span className={`dl-status dl-progress ${wide ? "wide" : ""}`} title={`${tip}\n${fmtSize(q.size - q.size_left)} von ${fmtSize(q.size)}`}>
      <Progress value={pct} small tone={q.status === "warning" ? "warning" : q.status === "paused" ? "muted" : "info"} />
      <span className="small muted nowrap">
        {q.status === "paused" && <PauseCircle size={11} />} {label}
      </span>
    </span>
  );
}
