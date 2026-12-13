import { LibraryWindow } from "./LibraryWindow";
import { useState } from "react";
import { Link } from "react-router-dom";
import { Plus, Bookmark, BookmarkX, CheckCircle2, CircleDashed, RefreshCw, Film } from "lucide-react";
import { useDirectory, useProfiles, useCommand, useStored } from "../../hooks";
import { Empty, ErrorBox, Loading, PageHeader, Badge } from "../../components/ui";
import { DownloadStatus, replacesFile, UpgradeHint, useDownloads } from "../../components/DownloadStatus";
import { Poster } from "../../components/Media";
import { fmtDate, fmtSize, AVAILABILITY_LABELS, MOVIE_STATUS_LABELS } from "../../format";
import { SelectAllBox, SelectionBar, useSelection } from "../../components/MassEditor";
import { LibraryToolbar, type FilterMode, type SortMode, type ViewMode } from "./common";
import type { Movie } from "../../types";

export function MoviesPage() {
  const { data: profiles = [] } = useProfiles();
  const [view, setView] = useStored<ViewMode>("mc-movies-view", "grid");
  const [filter, setFilter] = useStored<FilterMode>("mc-movies-filter", "all");
  const [sort, setSort] = useStored<SortMode>("mc-movies-sort", "title");
  const [search, setSearch] = useState("");
  const [selecting, setSelecting] = useState(false);

  const command = useCommand();

  const { data, isLoading, error } = useDirectory("movies", search, filter, sort);
  const list = data ?? [];
  const sel = useSelection(list);
  const filtered = filter !== "all" || !!search.trim();

  const downloads = useDownloads();
  const profileName = (id: number) => profiles.find((p) => p.id === id)?.name ?? "–";

  return (
    <div className="page">
      <PageHeader title="Filme">
        <button className="btn" onClick={() => command("refresh_all")} title="Metadaten aller Filme und Serien aktualisieren">
          <RefreshCw size={15} /> Alle aktualisieren
        </button>
        <Link to="/movies/add" className="btn btn-primary">
          <Plus size={16} /> Film hinzufügen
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
        <Empty icon={<Film size={36} />} title="Noch keine Filme">
          <Link to="/movies/add" className="btn btn-primary">
            <Plus size={16} /> Ersten Film hinzufügen
          </Link>
        </Empty>
      )}
      {data && filtered && list.length === 0 && <Empty title="Keine Treffer für diesen Filter" />}
      {view === "grid" ? (
        <div className="poster-grid">
          <LibraryWindow kind="movies" entries={list}>{(m) => (
            <MovieCard key={m.id} m={m} />
          )}</LibraryWindow>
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
                  <th>Profil</th>
                  <th>Verfügbarkeit</th>
                  <th>Datei</th>
                  <th className="num">Größe</th>
                  <th>Hinzugefügt</th>
                </tr>
              </thead>
              <LibraryWindow kind="movies" entries={list} table>{(m) => (
                  <tr key={m.id} className={sel.ids.has(m.id) ? "row-selected" : ""}>
                      {selecting && (
                        <td>
                          <input type="checkbox" aria-label={`${m.title} auswählen`} checked={sel.ids.has(m.id)} onChange={() => sel.toggle(m.id)} />
                        </td>
                      )}
                    <td title={m.monitored ? "Überwacht" : "Nicht überwacht"}>{m.monitored ? <Bookmark size={15} className="accent" /> : <BookmarkX size={15} className="muted" />}</td>
                    <td>
                      <Link to={`/movies/${m.id}`} className="strong">
                        {m.title}
                      </Link>
                    </td>
                    <td>{m.year ?? "–"}</td>
                    <td>{MOVIE_STATUS_LABELS[m.status] ?? m.status}</td>
                    <td>{profileName(m.quality_profile_id)}</td>
                    <td>{AVAILABILITY_LABELS[m.minimum_availability] ?? m.minimum_availability}</td>
                    <td>{downloads.movies.get(m.id) && !replacesFile(downloads.movies.get(m.id), !!m.file) ? <DownloadStatus q={downloads.movies.get(m.id)!} /> : m.file ? <span className="file-cell"><Badge tone="success">{m.file.quality}</Badge>{downloads.movies.get(m.id) && <UpgradeHint q={downloads.movies.get(m.id)!} />}</span> : <Badge tone={m.monitored ? "danger" : "muted"}>fehlt</Badge>}</td>
                    <td className="num">{m.file ? fmtSize(m.file.size) : "–"}</td>
                    <td>{fmtDate(m.added)}</td>
                  </tr>
                )}
              </LibraryWindow>
            </table>
          </div>
        )
      )}
      {selecting && <SelectionBar kind="movie" ids={sel.ids} visible={list} entries={sel.entries} onClear={sel.clear} />}
    </div>
  );
}

function MovieCard({ m }: { m: Movie }) {
  const state = m.has_file ? "has-file" : m.monitored ? (m.status === "released" ? "missing" : "upcoming") : "unmonitored";
  return (
    <Link to={`/movies/${m.id}`} className={`poster-card state-${state}`} title={m.title}>
      <Poster src={m.images?.poster} title={m.title} />
      <div className="poster-card-status">
        {m.has_file ? <CheckCircle2 size={14} /> : <CircleDashed size={14} />}
        {!m.monitored && <BookmarkX size={14} />}
      </div>
      <div className="poster-card-bar" />
      <div className="poster-card-info">
        <div className="poster-card-title">{m.title}</div>
        <div className="poster-card-sub">
          {m.year ?? ""} {m.file ? `· ${m.file.quality}` : ""}
        </div>
      </div>
    </Link>
  );
}
