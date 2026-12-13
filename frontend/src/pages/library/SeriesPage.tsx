import { LibraryWindow } from "./LibraryWindow";
import { useState } from "react";
import { Link } from "react-router-dom";
import { Plus, Bookmark, BookmarkX, RefreshCw, Tv } from "lucide-react";
import { useDirectory, useProfiles, useCommand, useStored } from "../../hooks";
import { Empty, ErrorBox, Loading, PageHeader, Progress, Badge } from "../../components/ui";
import { Poster } from "../../components/Media";
import { fmtDate, fmtSize, SERIES_STATUS_LABELS, SERIES_TYPE_LABELS } from "../../format";
import { SelectAllBox, SelectionBar, useSelection } from "../../components/MassEditor";
import { LibraryToolbar, type FilterMode, type SortMode, type ViewMode } from "./common";
import type { Series } from "../../types";

export function seriesProgress(s: Series) {
  const have = s.stats?.monitored_have ?? 0;
  const aired = s.stats?.monitored_aired ?? 0;
  const pct = aired ? (100 * have) / aired : have ? 100 : 0;
  const tone = aired === 0 ? "muted" : have >= aired ? "success" : s.monitored ? (s.status === "ended" ? "danger" : "warning") : "muted";
  return { have, aired, pct, tone };
}

export function SeriesPage() {
  const { data: profiles = [] } = useProfiles();
  const [view, setView] = useStored<ViewMode>("mc-series-view", "grid");
  const [filter, setFilter] = useStored<FilterMode>("mc-series-filter", "all");
  const [sort, setSort] = useStored<SortMode>("mc-series-sort", "title");
  const [search, setSearch] = useState("");
  const [selecting, setSelecting] = useState(false);

  const command = useCommand();

  const { data, isLoading, error } = useDirectory("series", search, filter, sort);
  const list = data ?? [];
  const sel = useSelection(list);
  const filtered = filter !== "all" || !!search.trim();

  return (
    <div className="page">
      <PageHeader title="Serien">
        <button className="btn" onClick={() => command("refresh_all")} title="Metadaten aller Filme und Serien aktualisieren">
          <RefreshCw size={15} /> Alle aktualisieren
        </button>
        <Link to="/series/add" className="btn btn-primary">
          <Plus size={16} /> Serie hinzufügen
        </Link>
      </PageHeader>
      <LibraryToolbar view={view} setView={setView} filter={filter} setFilter={setFilter} sort={sort} setSort={setSort} search={search} setSearch={setSearch} count={list.length}>
        <button
          className={`btn btn-sm ${selecting ? "btn-primary" : ""}`}
          onClick={() => {
            setSelecting(!selecting);
            sel.clear();
            if (!selecting) setView("table");
          }}
          title="Mehrere Einträge auf einmal bearbeiten"
        >
          {selecting ? "Auswahl beenden" : "Auswählen"}
        </button>
      </LibraryToolbar>
      {isLoading && <Loading />}
      {error ? <ErrorBox error={error} /> : null}
      {data && data.length === 0 && !filtered && (
        <Empty icon={<Tv size={36} />} title="Noch keine Serien">
          <Link to="/series/add" className="btn btn-primary">
            <Plus size={16} /> Erste Serie hinzufügen
          </Link>
        </Empty>
      )}
      {data && filtered && list.length === 0 && <Empty title="Keine Treffer für diesen Filter" />}
      {view === "grid" ? (
        <div className="poster-grid">
          <LibraryWindow kind="series" entries={list}>{(s) => {
            const p = seriesProgress(s);
            return (
              <Link to={`/series/${s.id}`} key={s.id} className={`poster-card ${s.monitored ? "" : "state-unmonitored"}`} title={s.title}>
                <Poster src={s.images?.poster} title={s.title} kind="series" />
                <div className="poster-card-status">{!s.monitored && <BookmarkX size={14} />}</div>
                <div className="poster-card-info">
                  <div className="poster-card-title">{s.title}</div>
                  <div className="poster-card-sub">
                    {p.have}/{p.aired} · {SERIES_STATUS_LABELS[s.status] ?? s.status}
                  </div>
                  <Progress value={p.pct} tone={p.tone} small title={`${p.have} von ${p.aired} überwachten, ausgestrahlten Episoden vorhanden`} />
                </div>
              </Link>
            );
          }}</LibraryWindow>
        </div>
      ) : (
        list.length > 0 && (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  {selecting && (
                    <th className="w-check">
                      <SelectAllBox all={list.map((x) => x.id)} selected={sel.ids} onChange={(on) => sel.setAll(list.map((x) => x.id), on)} />
                    </th>
                  )}
                  <th className="w-icon" />
                  <th>Titel</th>
                  <th>Jahr</th>
                  <th>Status</th>
                  <th>Sender</th>
                  <th>Typ</th>
                  <th>Profil</th>
                  <th>Nächste Folge</th>
                  <th className="w-progress">Episoden</th>
                  <th className="num">Größe</th>
                </tr>
              </thead>
              <LibraryWindow kind="series" entries={list} table>{(s) => {
                  const p = seriesProgress(s);
                  return (
                    <tr key={s.id} className={sel.ids.has(s.id) ? "row-selected" : ""}>
                        {selecting && (
                          <td>
                            <input type="checkbox" aria-label={`${s.title} auswählen`} checked={sel.ids.has(s.id)} onChange={() => sel.toggle(s.id)} />
                          </td>
                        )}
                      <td title={s.monitored ? "Überwacht" : "Nicht überwacht"}>{s.monitored ? <Bookmark size={15} className="accent" /> : <BookmarkX size={15} className="muted" />}</td>
                      <td>
                        <Link to={`/series/${s.id}`} className="strong">
                          {s.title}
                        </Link>
                      </td>
                      <td>{s.year ?? "–"}</td>
                      <td>
                        <Badge tone={s.status === "continuing" ? "success" : s.status === "ended" ? "muted" : "info"}>{SERIES_STATUS_LABELS[s.status] ?? s.status}</Badge>
                      </td>
                      <td>{s.network ?? "–"}</td>
                      <td>{SERIES_TYPE_LABELS[s.series_type] ?? s.series_type}</td>
                      <td>{profiles.find((x) => x.id === s.quality_profile_id)?.name ?? "–"}</td>
                      <td>{fmtDate(s.stats?.next_airing)}</td>
                      <td>
                        <div className="progress-labeled">
                          <Progress value={p.pct} tone={p.tone} />
                          <span>
                            {p.have}/{p.aired}
                          </span>
                        </div>
                      </td>
                      <td className="num">{fmtSize(s.stats?.size_on_disk ?? 0)}</td>
                    </tr>
                  );
                }}
              </LibraryWindow>
            </table>
          </div>
        )
      )}
      {selecting && <SelectionBar kind="series" ids={sel.ids} visible={list} entries={sel.entries} onClear={sel.clear} />}
    </div>
  );
}
