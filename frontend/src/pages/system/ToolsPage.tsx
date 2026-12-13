import { useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api";
import { useCommand, useProfiles, useRootFolders } from "../../hooks";
import { fmtDateTime, fmtSize } from "../../format";
import { Card, ErrorBox, Field, Loading, Select } from "../../components/ui";

export function ToolsPage() {
  const { data, error, refetch } = useQuery({ queryKey: ["systemTools"], queryFn: api.systemTools,
    refetchInterval: q => q.state.data?.running ? 5000 : 60000 });
  const command = useCommand();
  const refresh = useMutation({ mutationFn: api.refreshServer });
  const [starting, setStarting] = useState(false);
  if (error) return <ErrorBox error={error} />;
  if (!data) return <Loading />;
  return <div className="settings-page">
    <Card title="Speicherprognose" actions={<button className="btn" onClick={() => refetch()}>Aktualisieren</button>}>
      <p className="muted small">Schätzung je Laufwerk bei vollständigen Kopien aller vorgemerkten Downloads. Reserve {fmtSize(data.reserve)}.
        Hardlinks und ersetzte Dateien können den Platzbedarf senken.</p>
      {data.disks.map(d => <div className="import-check" key={d.path}>
        <strong>{d.path}</strong>
        <div>{d.free == null ? "Nicht erreichbar" : `${fmtSize(d.free)} frei`} · {fmtSize(d.planned)} eingeplant</div>
        {d.remaining != null && <span className={d.remaining < 0 ? "tone-text-danger" : ""}>
          {fmtSize(Math.abs(d.remaining))} {d.remaining < 0 ? "fehlen" : "verbleiben"} nach Abzug der Reserve</span>}
      </div>)}
      {!data.disks.length && <Link to="/settings/media">Bibliotheksordner einrichten</Link>}
      {!!data.unknown && <p className="tone-text-warning">{data.unknown} Aufträge ohne Größe oder Ziel fehlen in der Rechnung.</p>}
    </Card>
    <Card title="Dateiprüfung">
      <p>Nur erfasste Dateien werden gelesen. Hardlinks zählen einmal. Die vollständige Dekodierung kann mehrere Stunden dauern.</p>
      {data.running && <p role="status">Prüfung läuft im Hintergrund…</p>}
      {(["duplicates", "integrity"] as const).map(mode => {
        const report = data.reports[mode];
        return <div className="import-check" key={mode}>
          <div><button className="btn" disabled={starting || data.running} onClick={async () => {
            setStarting(true);
            try { await command("library_audit", { mode }); await refetch(); } finally { setStarting(false); }
          }}>{mode === "duplicates" ? "Duplikate mit SHA-256 suchen" : "Videos mit FFmpeg prüfen"}</button></div>
          {report && <details>
            <summary>{fmtDateTime(report.date)} · {report.count} Pfade · {report.errors.length} Hinweise
              {mode === "duplicates" && ` · ${report.groups.length} Duplikatgruppen`}</summary>
            {report.groups.map(g => <div className="import-check" key={g.paths[0]}>
              <strong>{g.paths.length} identische Dateien mit je {fmtSize(g.size)}</strong>
              {g.paths.map(p => <div key={p}>{p}</div>)}
            </div>)}
            {report.errors.map(([path, message]) => <p key={path}>{path} · {message}</p>)}
          </details>}
        </div>;
      })}
    </Card>
    <Card title="Indexer der letzten 30 Tage">
      <p className="muted small">Erfolgsquote je abgeschlossenem Download mit ID. Mehrere Dateien desselben Auftrags zählen einmal.</p>
      {data.indexers.map(i => <div className="import-check" key={i.name}>
        <strong>{i.name} · {i.finished ? `${Math.round(100 * i.success / i.finished)} % erfolgreich (${i.success}/${i.finished})` : "Noch keine Ergebnisse"}</strong>
        <div>{i.grabbed} Aufträge · {i.imported} neue Importe · {i.upgraded} Upgrades · {i.failed} Fehlermeldungen</div>
      </div>)}
      {!data.indexers.length && <p>Noch kein Verlauf vorhanden.</p>}
    </Card>
    <Card title="Medienserver">
      <Link to="/settings/notifications">Plex, Jellyfin oder Emby unter Benachrichtigungen verbinden</Link>
      {data.servers.map(s => <div className="setup-line mt" key={s.id}>
        <strong>{s.name} · {s.kind}</strong>
        <button className="btn" disabled={refresh.isPending} onClick={() => refresh.mutate(s.id)}>Bibliothek aktualisieren</button>
      </div>)}
      {refresh.data && <p role="status">{refresh.data.server} hat die Aktualisierung angenommen.</p>}
      {refresh.error && <ErrorBox error={refresh.error} title="Medienserver nicht erreichbar" />}
    </Card>
    <Card title="Externe Sicherung">
      <p className="break">{data.backup_target ? `Ziel für manuelle und geplante Kopien · ${data.backup_target}` :
        "Netzfreigabe als /backup einbinden und MEDIACRAFT_BACKUP_DIR=/backup setzen."}</p>
      <Link to="/system/backup">Sicherungsintervall einstellen oder Backup erstellen</Link>
    </Card>
    <Migration />
  </div>;
}

function Migration() {
  const roots = useRootFolders();
  const profiles = useProfiles();
  const qc = useQueryClient();
  const [source, setSource] = useState("radarr");
  const [root, setRoot] = useState(0);
  const [profile, setProfile] = useState(0);
  const preview = useMutation({ mutationFn: api.migrationPreview });
  const apply = useMutation({ mutationFn: api.migrate, onSuccess: () => {
    preview.reset();
    for (const key of ["movies", "series", "dashboard", "backups"]) qc.invalidateQueries({ queryKey: [key] });
  } });
  const reset = () => { preview.reset(); apply.reset(); };
  const opts = { source, profile_id: profile, root_id: root };
  return <Card title="Bibliothek aus Radarr oder Sonarr übernehmen">
    <p>Lege eine abgeschlossene SQLite-Kopie als /migration/{source}.db bereit. Alle Titel erhalten das gewählte Profil und den letzten Ordnernamen unter dem neuen Ziel.</p>
    <p>Überwachungsstatus wird übernommen. Pausiere automatische Suchen bis zum Dateiscan. Zugangsdaten, Verlauf und Downloads bleiben in der Quelle.</p>
    <fieldset className="migration-fields" disabled={preview.isPending || apply.isPending}>
      <Field label="Quelle"><Select value={source} onValue={v => { reset(); setRoot(0); setSource(v); }}
        options={[{ value: "radarr", label: "Radarr" }, { value: "sonarr", label: "Sonarr" }]} /></Field>
      <Field label="Zielordner"><Select value={root} onValue={v => { reset(); setRoot(v); }}
        options={[{ value: 0, label: "Ordner wählen" }, ...(roots.data ?? []).filter(r => (r.media_type === "movie") === (source === "radarr")).map(r => ({ value: r.id, label: r.path }))]} /></Field>
      <Field label="Qualitätsprofil"><Select value={profile} onValue={v => { reset(); setProfile(v); }}
        options={[{ value: 0, label: "Profil wählen" }, ...(profiles.data ?? []).map(p => ({ value: p.id, label: p.name }))]} /></Field>
      <button className="btn" disabled={!root || !profile} onClick={() => { reset(); preview.mutate(opts); }}>Vorschau laden</button>
    </fieldset>
    {(preview.isPending || apply.isPending) && <Loading />}
    {preview.error && <ErrorBox error={preview.error} />}
    {preview.data && <>
      <div className="widget-scroll">{preview.data.entries.map((r, i) => <div className="import-check" key={i}>
        <strong>{r.title}</strong>{r.reason || r.path}
      </div>)}</div>
      <button className="btn btn-primary" disabled={!preview.data.count || apply.isPending}
        onClick={() => apply.mutate({ ...opts, confirmation: preview.data!.confirmation })}>
        Sicherung erstellen und {preview.data.count} Titel übernehmen
      </button>
    </>}
    {apply.error && <ErrorBox title="Import fehlgeschlagen" error={apply.error} />}
    {apply.data && <p>{apply.data.count} Titel übernommen und {apply.data.linked} Dateien verknüpft. <Link to="/system/tasks">Dateiscan und Metadatenaktualisierung starten</Link></p>}
  </Card>;
}
