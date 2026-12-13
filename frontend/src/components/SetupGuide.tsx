import { Link, useLocation } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Check, RefreshCw } from "lucide-react";
import { api, errorMessage } from "../api";
import { useStored } from "../hooks";
import type { Health, HealthIssue } from "../types";

const steps = [
  ["rootfolder", "Bibliotheksordner", "/settings/media", "Lege einen Zielordner für Filme oder Serien an. Prüfe bei Docker den eingebundenen Pfad und die Schreibrechte."],
  ["metadata", "Metadaten", "/settings/metadata", "Aktiviere für die Filmsuche TMDB oder OMDb und teste den hinterlegten API-Schlüssel."],
  ["indexer", "Indexer", "/indexers", "Aktiviere einen Indexer und teste Adresse, API-Schlüssel und Kategorien."],
  ["downloadclient", "Downloadclient", "/settings/downloadclients", "Prüfe Host, Port und Zugangsdaten mit dem Verbindungstest. Vergleiche die Downloadpfade beider Container."],
  ["security", "Anmeldung", "/settings/general", "Aktiviere bei Bedarf die Anmeldung, wenn andere Nutzer auf die Oberfläche zugreifen können."],
] as const;
const tips = [
  ...steps,
  ["disk", "Speicher", "/settings/media", "Prüfe freien Platz und Mindestreserve im Zielordner, bevor du den Import erneut startest."],
  ["queue", "Warteschlange", "/activity", "Öffne den blockierten Download. Prüfe die Pfadzuordnung und wiederhole anschließend den Import."],
] as const;

export function IssueHelp({ issue }: { issue: HealthIssue }) {
  const tip = tips.find(([source]) => source === issue.source);
  const limit = issue.message.includes("Kontingent");
  return <div className="issue-help">
    <div>{issue.message}</div>
    {tip && <div className="small muted">
      {limit ? "Prüfe das Zeitfenster und warte auf freie Anfragen." : tip[3]} <Link to={tip[2]}>{tip[1]} öffnen</Link>
    </div>}
  </div>;
}

export function SetupGuide({ health }: { health?: Health }) {
  const [mode, setMode] = useStored<"auto" | "open" | "closed">("mc-setup", "auto");
  const qc = useQueryClient();
  const refresh = useMutation({ mutationFn: api.refreshHealth,
    onSuccess: (next) => qc.setQueryData(["health"], next) });
  const home = useLocation().pathname === "/";
  const issues = health?.issues ?? [];
  const checked = !!health?.checked;
  const todo = steps.filter(([key]) => !checked || issues.some(i => i.source === key && !i.message.includes("Kontingent")));
  const open = mode === "open" || (mode === "auto" && home && checked && todo.some(([key]) => key === "rootfolder"));
  if (!open) return home ? <button className="link-btn setup-open" onClick={() => setMode("open")}>Einrichtungsassistent öffnen</button> : null;
  return <section className="setup-guide" aria-label="Einrichtungsassistent">
    <div className="setup-line">
      <strong>Einrichtung {checked ? `· ${steps.length - todo.length} von ${steps.length} ohne offene Hinweise` : "· noch nicht geprüft"}</strong>
      <button className="link-btn" onClick={() => setMode("closed")}>Ausblenden</button>
    </div>
    <ol>{steps.map(step => <li key={step[0]}>
      <Link to={step[2]} onClick={() => setMode("open")}>
        {todo.includes(step) ? steps.indexOf(step) + 1 : <Check size={16} aria-label="Geprüft" />} {step[1]}
      </Link>
    </li>)}</ol>
    {todo.length > 0 && <p>{todo[0][3]} <Link to={todo[0][2]} onClick={() => setMode("open")}>{todo[0][1]} einrichten</Link></p>}
    {refresh.error && <p role="alert">{errorMessage(refresh.error)}</p>}
    <div className="setup-line">
      <button className="btn" disabled={refresh.isPending} onClick={() => refresh.mutate()}>
        <RefreshCw size={15} /> {refresh.isPending ? "Prüfe…" : "Einstellungen prüfen"}
      </button>
      {todo.length === 0 && <Link to="/movies/add" onClick={() => setMode("closed")}>Ersten Film hinzufügen</Link>}
    </div>
  </section>;
}
