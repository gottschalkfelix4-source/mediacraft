"""Import library records from offline *arr database snapshots, without touching media."""
from collections import defaultdict
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from ..core.parser import VIDEO_EXTENSIONS, parse_path
from ..models import Episode, MediaFile, Movie, QualityProfile, RootFolder, Season, Series
from . import backup, library


def _rows(conn, table):
    for row in conn.execute(f'SELECT * FROM "{table}"'):
        yield {key.lower(): row[key] for key in row.keys()}


def _records(path, movies):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema=OFF")
        tables = {r[0].lower() for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        table = "movies" if movies else "series"
        if table not in tables:
            raise ValueError("Keine passende Movies- oder Series-Tabelle")
        meta = {r["id"]: r for r in _rows(conn, "MovieMetadata")} if movies and "moviemetadata" in tables else {}
        file_table = "movieFiles" if movies else "episodeFiles"
        files = {f["id"]: f.get("relativepath") for f in _rows(conn, file_table)} if file_table.lower() in tables else {}
        episodes = defaultdict(list)
        if not movies and "episodes" in tables:
            for e in _rows(conn, "Episodes"):
                e["relative"] = files.get(e.get("episodefileid"))
                episodes[e["seriesid"]].append(e)
        for row in _rows(conn, table):
            row["relative"] = files.get(row.get("moviefileid"))
            yield {**meta.get(row.get("moviemetadataid"), {}), **row}, episodes[row["id"]]


def _link(obj, record, linked):
    relative = record.get("relative")
    if not relative:
        return None
    folder = Path(obj.path).resolve()
    path = (folder / relative.replace(chr(92), "/")).resolve()
    if not path.is_relative_to(folder) or path.suffix.lower() not in VIDEO_EXTENSIONS or not path.is_file():
        return None
    if path not in linked:
        movie = isinstance(obj, Movie)
        parsed = parse_path(str(path))
        linked[path] = MediaFile(path=str(path), size=path.stat().st_size, quality=parsed.quality,
                                 languages=parsed.languages, release_name=path.stem,
                                 media_type="movie" if movie else "episode",
                                 movie_id=obj.id if movie else None, series_id=None if movie else obj.id)
    return linked[path]


def migrate(db, source, root_id, profile_id, confirmation=None):
    if source not in ("radarr", "sonarr"):
        raise ValueError("Unbekannte Quelle")
    movies = source == "radarr"
    path = Path(os.getenv("MEDIACRAFT_MIGRATION_DIR", "/migration")) / (source + ".db")
    if not path.is_file() or Path(str(path) + "-wal").exists():
        raise ValueError(f"Vollständige Offline-Kopie {path.name} ohne WAL unter {path.parent} bereitstellen")
    root = db.get(RootFolder, root_id)
    if not root or (root.media_type == "movie") != movies or not db.get(QualityProfile, profile_id):
        raise ValueError("Passenden Zielordner und ein Profil wählen")
    model = Movie if movies else Series
    id_col = Movie.tmdb_id if movies else Series.tvdb_id
    known = {value for value, in db.query(id_col) if value}
    occupied = {os.path.normcase(os.path.abspath(p)) for p, in db.query(Movie.path).union(db.query(Series.path))}
    entries, pending = [], []
    for r, episodes in _records(path, movies):
        external = int(r.get("tmdbid" if movies else "tvdbid") or 0)
        folder = (r.get("path") or "").replace(chr(92), "/").rstrip("/").split("/")[-1]
        title = r.get("title") or ""
        dest = Path(root.path) / folder
        reason = None
        if not title or external <= 0 or folder in ("", ".", "..") or ":" in folder:
            reason = "Titel, ID oder Ordner fehlt"
        elif not dest.resolve().is_relative_to(Path(root.path).resolve()) or dest.is_symlink():
            reason = "Ungültiger Zielordner"
        elif external in known or os.path.normcase(os.path.abspath(dest)) in occupied:
            reason = "ID oder Pfad bereits vorhanden"
        entries.append({"title": title, "path": str(dest), "reason": reason})
        if reason:
            continue
        known.add(external)
        occupied.add(os.path.normcase(os.path.abspath(dest)))
        pending.append((r, episodes, external, str(dest)))
    with path.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256")
    digest.update(json.dumps([source, root_id, profile_id, entries]).encode())
    token = digest.hexdigest()
    if confirmation is None:
        return {"entries": entries, "confirmation": token, "count": len(pending)}
    if token != confirmation or not pending:
        raise ValueError("Vorschau nicht mehr aktuell oder keine neuen Einträge")
    snapshot = backup.create_backup("migration")
    linked = {}
    for r, episodes, external, dest in pending:
        obj = model(title=r["title"], sort_title=library._sort_title(r["title"]), year=r.get("year"),
                    path=dest, root_folder=root.path, quality_profile_id=profile_id,
                    monitored=bool(r.get("monitored", False)), imdb_id=r.get("imdbid") or None,
                    overview=r.get("overview"))
        db.add(obj)
        db.flush()
        if movies:
            obj.file = _link(obj, r, linked)
            obj.tmdb_id = external
        else:
            obj.tvdb_id = external
            obj.season_folder = bool(r.get("seasonfolder", True))
            seasons = set()
            for e in episodes:
                season, number = e.get("seasonnumber"), e.get("episodenumber")
                if season is None or number is None:
                    continue
                seasons.add(season)
                obj.episodes.append(Episode(season=season, number=number, title=e.get("title"),
                                            file=_link(obj, e, linked),
                                            monitored=bool(e.get("monitored", False)),
                                            air_date=e.get("airdate"), air_date_utc=library._dt(e.get("airdateutc"))))
            obj.seasons = [Season(number=n, monitored=any(e.monitored for e in obj.episodes if e.season == n))
                           for n in sorted(seasons)]
    db.flush()
    return {"count": len(pending), "linked": len(linked), "backup": snapshot["name"]}
