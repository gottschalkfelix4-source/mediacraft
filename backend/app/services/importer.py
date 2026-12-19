"""Importing finished downloads (or arbitrary files) into the library: hardlink/copy/move,
renaming, upgrades (old file -> recycle bin), extra files and history."""
from __future__ import annotations

import errno
import hashlib
import logging
import os
import re
import shutil
import tempfile
import threading
from collections import Counter
import time
from pathlib import Path
from typing import Optional

from sqlalchemy.orm import Session

from ..core import customformats, mediainfo, naming, qualities
from ..core import settings as settings_mod
from ..core.decision import av1_resolution, map_episodes, movie_title_matches, refine_for_series, series_title_matches
from ..core.events import publish
from ..core.parser import VIDEO_EXTENSIONS, ParsedRelease, has_episode_info, parse, parse_path
from ..core.samples import marked_sample
from ..models import Episode, History, MediaFile, Movie, QualityProfile, QueueItem, Series
from . import recycle
from .notifications import notify

log = logging.getLogger("import")


class ImportError_(Exception):
    pass


# ------------------------------------------------------------------------------------- files
def video_files(path: str, sample_max_mb: int = 150, *, title: str | None = None,
                skipped_samples: list[str] | None = None) -> list[str]:
    p = Path(path)
    out = []
    for f in [p] if p.is_file() else p.rglob("*"):
        if f.suffix.lower() not in VIDEO_EXTENSIONS or not f.is_file():
            continue
        if sample_max_mb > 0 and marked_sample(f, title):
            if skipped_samples is not None:
                skipped_samples.append(f.name)
            continue
        if re.search(r"\b(trailer|featurette|behind[ ._-]the[ ._-]scenes|deleted[ ._-]scenes?)\b", f.name, re.I):
            continue
        out.append(str(f))
    return sorted(out)


def _free_space_ok(dest_dir: str, size: int, min_free_mb: int) -> bool:
    try:
        probe = dest_dir
        while not os.path.exists(probe) and os.path.dirname(probe) != probe:
            probe = os.path.dirname(probe)
        free = shutil.disk_usage(probe).free
        return free - size > min_free_mb * 1024 * 1024
    except OSError:
        return True


# queue id -> {"done": bytes, "total": bytes} while a download is being imported (served by GET /queue)
import_progress: dict[int, dict] = {}
_tracking = threading.local()


class _ImportTracker:
    """Counts transferred bytes of a download's video files and announces progress (max. 2x per second)."""

    def __init__(self, qid: int, files: list[str]):
        self.qid, self.files = qid, set(files)
        self.total = sum(os.path.getsize(f) for f in files) or 1
        self.done, self._last = 0, 0.0
        import_progress[qid] = {"done": 0, "total": self.total}
        publish("queue.updated", {"id": qid})

    def add(self, n: int) -> None:
        self.done = min(self.done + n, self.total)
        import_progress[self.qid] = {"done": self.done, "total": self.total}
        now = time.monotonic()
        if now - self._last >= 0.5 or self.done >= self.total:
            self._last = now
            publish("queue.updated", {"id": self.qid})


def _copy(src: str, dest: str, report) -> None:
    """Chunked copy so the import progress can be shown; keeps timestamps/permissions like copy2."""
    with open(src, "rb") as fi, open(dest, "wb") as fo:
        while chunk := fi.read(8 << 20):
            fo.write(chunk)
            if report:
                report(len(chunk))
    shutil.copystat(src, dest)


def _file_version(path: str) -> tuple | None:
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def transfer(src: str, dest: str, mode: str, use_hardlinks: bool = True) -> str:
    """mode: move | copy. Copies try a hardlink first. Returns the method actually used."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.exists(dest) and os.path.samefile(src, dest):
        return "hardlink"
    tracker = getattr(_tracking, "tracker", None)
    report = tracker.add if tracker and src in tracker.files else None
    size = os.path.getsize(src)
    if mode == "move":
        try:
            os.replace(src, dest)
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
        else:
            if report:
                report(size)
            return "move"

    # Stage on the destination filesystem so publication is a single atomic replace.
    before = _file_version(dest)
    with tempfile.TemporaryDirectory(dir=os.path.dirname(dest), prefix=".mc-") as work:
        staged = os.path.join(work, "incoming")
        method = "copy"
        if mode != "move" and use_hardlinks:
            try:
                os.link(src, staged)
                method = "hardlink"
            except OSError as e:
                log.debug("Hardlink fehlgeschlagen (%s), kopiere", e)
        if method == "copy":
            _copy(src, staged, report)
        if os.path.getsize(staged) != size:
            raise OSError("Unvollständige Übertragung")
        if _file_version(dest) != before:
            raise OSError("Zieldatei wurde während der Übertragung geändert")
        os.replace(staged, dest)
    if mode == "move":
        os.remove(src)
        return "move"
    if method == "hardlink" and report:
        report(size)
    return method


def remove_old(db: Session, f: MediaFile, cfg: dict) -> None:
    if not f.path or not os.path.exists(f.path):
        return
    try:
        recycle.remove(f.path, cfg)
    except OSError as e:
        log.warning("Alte Datei konnte nicht entfernt werden: %s", e)


def _extras(src_video: str, dest_video: str, cfg: dict, mode: str) -> None:
    if not cfg.get("import_extra_files"):
        return
    exts = {"." + e.strip().lower() for e in cfg.get("extra_extensions", "").split(",") if e.strip()}
    src = Path(src_video)
    stem = src.stem
    dest_stem = os.path.splitext(dest_video)[0]
    candidates = list(src.parent.glob("*")) + list((src.parent / "Subs").glob("*")) if (src.parent / "Subs").is_dir() else list(src.parent.glob("*"))
    videos_in_folder = len([c for c in src.parent.iterdir() if c.suffix.lower() in VIDEO_EXTENSIONS])
    for f in candidates:
        if not f.is_file() or f.suffix.lower() not in exts:
            continue
        if f.suffix.lower() == ".nfo":
            continue  # scene nfos are useless for media servers
        if videos_in_folder > 1 and not f.stem.startswith(stem):
            continue
        suffix = f.stem[len(stem):] if f.stem.startswith(stem) else ""
        lang = re.search(r"\.(de|ger|german|deu|en|eng|english|forced|sdh|[a-z]{2,3})$", f.stem, re.I)
        if not suffix and lang:
            suffix = "." + lang.group(1).lower()
        try:
            transfer(str(f), f"{dest_stem}{suffix}{f.suffix.lower()}", "copy" if mode != "move" else "move",
                     cfg.get("use_hardlinks", True))
        except OSError as e:
            log.warning("Extra-Datei %s nicht importiert: %s", f, e)


def _file_info(p: ParsedRelease, release_name: Optional[str]) -> dict:
    return {"quality": p.quality, "revision": p.revision, "release_group": p.release_group, "edition": p.edition,
            "codec": p.codec, "hdr": p.hdr, "audio": p.audio, "audio_channels": p.audio_channels,
            "languages": p.languages, "release_name": release_name}


def probe_file(mf: MediaFile, cfg: dict) -> bool:
    """Read the real streams of a library file (if enabled and a probe tool is installed)."""
    if not cfg.get("probe_files", True) or not mf.path or not os.path.isfile(mf.path):
        return False
    result = mediainfo.probe(mf.path)
    mediainfo.apply(mf, result, cfg.get("probe_update_languages", True))
    return result is not None


def _chmod(path: str, cfg: dict) -> None:
    if cfg.get("file_chmod") and os.name != "nt":
        try:
            os.chmod(path, int(str(cfg["file_chmod"]), 8))
        except (OSError, ValueError):
            pass


def _guard_upgrade(src: str, dest: str, quality: str, old: list[MediaFile], paths: list[str],
                   cfg: dict, recovered: bool) -> dict:
    """Recheck the files about to be replaced, including conversions since the last scan."""
    if recovered:
        # The move is done. Only older files at different paths may still be removed.
        src, paths = dest, []
        old = [f for f in old if os.path.normcase(f.path) != os.path.normcase(dest) and os.path.isfile(f.path)]
    else:
        paths = [dest, *paths]
    tracked = {os.path.normcase(f.path): f for f in old}
    versions = {}
    incoming = None
    for path in dict.fromkeys([*(f.path for f in old), *paths]):
        f = tracked.get(os.path.normcase(path))
        if not os.path.isfile(path):
            if f:
                raise ImportError_("Bibliotheksdatei fehlt, Dateiaustausch wird abgewartet")
            continue
        if f and (f.media_info or {}).get("missing_since"):
            raise ImportError_("Dateiaustausch wird abgewartet")
        if os.path.normcase(path) != os.path.normcase(dest):
            versions[path] = _file_version(path)
        probe = mediainfo.probe(path) if cfg.get("probe_files", True) else None
        has_codec = (probe or {}).get("video_codec")
        if f and os.path.getsize(path) != f.size and not has_codec:
            raise ImportError_("Bibliotheksdatei wurde verändert, bitte neu einlesen")
        current = MediaFile(path=path, quality=f.quality if f else parse_path(path).quality,
                            media_info={"probe": probe} if has_codec else (f.media_info if f else {}))
        resolution = av1_resolution(current)
        if resolution is None:
            continue
        if incoming is None:
            actual = mediainfo.probe(src) if cfg.get("probe_files", True) else None
            incoming = (actual or {}).get("resolution") or parse_path(src).resolution or qualities.get(quality).resolution
        if not resolution or incoming <= resolution:
            raise ImportError_("AV1-Datei vorhanden, kein Auflösungsgewinn")
    return versions


def _check_replacements(versions: dict) -> None:
    # A conversion may finish while another file is being copied or probed.
    for path, version in versions.items():
        if _file_version(path) != version:
            raise ImportError_("Bibliotheksdatei wurde während des Imports geändert, bitte neu einlesen")


def _signature(path: str) -> list:
    """Bounded read, even for large videos. A move preserves timestamps across filesystems."""
    stat = os.stat(path)
    with open(path, "rb") as stream:
        digest = hashlib.sha256(stream.read(65536))
        if stat.st_size > 65536:
            stream.seek(max(65536, stat.st_size - 65536))
            digest.update(stream.read(65536))
    return [stat.st_size, stat.st_mtime_ns, digest.hexdigest()]


def _transfer_video(db: Session, q: QueueItem | None, src: str, dest: str, mode: str, cfg: dict,
                    targets: list[int], recovered: bool) -> str:
    if recovered:
        pending = q.import_state["pending"]
        if dest != pending["dest"] or targets != pending["targets"] or _signature(dest) != pending["signature"]:
            raise ImportError_("Unterbrochener Import stimmt nicht mehr mit dem Ziel überein")
        return "move"
    if not os.path.getsize(src):
        raise ImportError_("Leere Videodatei")
    if q and mode == "move":
        # A crash after os.replace but before the media record commits loses the source.
        signature = _signature(src)
        pending = {"src": src, "dest": dest, "targets": targets, "signature": signature,
                   "preexisting": os.path.isfile(dest) and _signature(dest) == signature}
        q.import_state = {**(q.import_state or {}), "pending": pending}
        db.commit()
    method = transfer(src, dest, mode, cfg.get("use_hardlinks", True))
    _chmod(dest, cfg)
    _extras(src, dest, cfg, mode)
    return method


def _record_import(q: QueueItem | None, targets: list[int], mf: MediaFile, src: str) -> None:
    if q:
        done = dict((q.import_state or {}).get("done", {}))
        for target in targets:
            done[str(target)] = {"id": mf.id, "path": mf.path, "added": mf.added.isoformat(), "src": src}
        q.import_state = {"done": done}  # clear pending in the same transaction as the file links


# ------------------------------------------------------------------------------------- movies
def movie_file_name(db: Session, movie: Movie, info: dict, ext: str) -> str:
    cfg = settings_mod.get(db, "media")
    if not cfg.get("rename", True) and info.get("original_file"):
        return info["original_file"]
    return naming.render(cfg["movie_file"], naming.movie_values(movie, info), cfg["colon_replacement"]) + ext


def import_movie_file(db: Session, movie: Movie, src: str, p: ParsedRelease, *, mode: str = "copy",
                      queue_item: Optional[QueueItem] = None, release_name: Optional[str] = None,
                      recovered: bool = False) -> MediaFile:
    cfg = settings_mod.get(db, "media")
    profile = db.get(QualityProfile, movie.quality_profile_id)
    size = queue_item.import_state["pending"]["signature"][0] if recovered else os.path.getsize(src)
    if not recovered and not _free_space_ok(movie.path, size, cfg.get("min_free_space_mb", 200)):
        raise ImportError_("Nicht genug freier Speicherplatz")
    if queue_item and queue_item.languages and p.languages == ["english"]:
        p.languages = queue_item.languages
    info = _file_info(p, release_name or (queue_item.title if queue_item else None))
    info["original_file"] = os.path.basename(src)
    dest = os.path.join(movie.path, movie_file_name(db, movie, info, os.path.splitext(src)[1].lower()))
    score, _ = customformats.score_for(db, profile, parse(release_name) if release_name else p, size)
    old = db.get(MediaFile, movie.file_id) if movie.file_id else None
    versions = {}
    if queue_item and not queue_item.manual:
        paths = [] if old or recovered else video_files(movie.path, cfg.get("sample_max_mb", 150), title=movie.title)
        versions = _guard_upgrade(src, dest, p.quality, [old] if old else [], paths, cfg, recovered)
    method = _transfer_video(db, queue_item, src, dest, mode, cfg, [movie.id], recovered)
    mf = MediaFile(media_type="movie", movie_id=movie.id, path=dest, size=size, quality=p.quality, proper=p.revision,
                   languages=p.languages, release_group=p.release_group, release_name=info["release_name"],
                   format_score=score, edition=p.edition,
                   media_info={"codec": p.codec, "hdr": p.hdr, "audio": p.audio, "channels": p.audio_channels})
    probe_file(mf, cfg)
    _check_replacements(versions)
    db.add(mf)
    db.flush()
    upgraded = old is not None
    if old:
        movie.file_id = None
        db.flush()
        if os.path.normcase(old.path) != os.path.normcase(dest):
            remove_old(db, old, cfg)
        db.delete(old)
    movie.file = mf
    _record_import(queue_item, [movie.id], mf, src)
    event = "upgraded" if upgraded else "imported"
    db.add(History(event=event, media_type="movie", movie_id=movie.id, source_title=info["release_name"] or os.path.basename(src),
                   quality=p.quality, download_id=queue_item.download_id if queue_item else None,
                   indexer=queue_item.indexer_name if queue_item else None,
                   data={"path": dest, "method": method, "size": size, "languages": p.languages,
                         **({"recovered": True} if recovered else {})}))
    db.flush()
    log.info("Importiert (%s): %s → %s", method, os.path.basename(src), dest)
    publish("movie.updated", {"id": movie.id})
    notify("upgrade" if upgraded else "import", f"{movie.title} ({movie.year}) – {p.quality}",
           {"title": movie.title, "path": dest, "poster": (movie.images or {}).get("poster"), "movie_id": movie.id,
            "file_id": mf.id, "quality": p.quality, "release_title": info["release_name"],
            "download_id": queue_item.download_id if queue_item else None})
    return mf


# ------------------------------------------------------------------------------------- episodes
def episode_dest(db: Session, series: Series, episodes: list[Episode], info: dict, ext: str) -> str:
    cfg = settings_mod.get(db, "media")
    first = min(episodes, key=lambda e: (e.season, e.number))
    folder = series.path
    if series.season_folder:
        if first.season == 0:
            folder = os.path.join(folder, cfg.get("specials_folder") or "Specials")
        else:
            folder = os.path.join(folder, naming.render(cfg["season_folder"], {"season": first.season}))
    if not cfg.get("rename", True) and info.get("original_file"):
        return os.path.join(folder, info["original_file"])
    template = {"daily": cfg["daily_file"], "anime": cfg["anime_file"]}.get(series.series_type, cfg["episode_file"])
    values = naming.episode_values(series, episodes, info, cfg.get("multi_episode_style", "extend"))
    return os.path.join(folder, naming.render_episode_file(template, values, cfg["colon_replacement"]) + ext)


def _untracked_copies(db: Session, series: Series, episodes: list[Episode], dest: str) -> list[str]:
    """Video files next to ``dest`` that we don't track and that hold only these episodes.

    They are left over from an import that was cut off before it was saved (or put there by hand); keeping
    them would show the episode twice in Jellyfin/Plex, so the new import replaces them like a tracked file.
    """
    folder = os.path.dirname(dest)
    if not os.path.isdir(folder):
        return []
    wanted = {e.id for e in episodes}
    out = []
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if os.path.normcase(path) == os.path.normcase(dest) or not os.path.isfile(path) \
                or os.path.splitext(name)[1].lower() not in VIDEO_EXTENSIONS:
            continue
        if db.query(MediaFile.id).filter(MediaFile.path == path).first():
            continue
        pp = refine_for_series(series, parse_path(path))
        ids = {e.id for e in map_episodes(series, pp)} if pp.is_tv else set()
        if ids and ids <= wanted:
            out.append(path)
    return out


def import_episode_file(db: Session, series: Series, episodes: list[Episode], src: str, p: ParsedRelease, *,
                        mode: str = "copy", queue_item: Optional[QueueItem] = None,
                        release_name: Optional[str] = None, recovered: bool = False) -> MediaFile:
    cfg = settings_mod.get(db, "media")
    profile = db.get(QualityProfile, series.quality_profile_id)
    size = queue_item.import_state["pending"]["signature"][0] if recovered else os.path.getsize(src)
    if not recovered and not _free_space_ok(series.path, size, cfg.get("min_free_space_mb", 200)):
        raise ImportError_("Nicht genug freier Speicherplatz")
    if queue_item and queue_item.languages and p.languages == ["english"]:
        p.languages = queue_item.languages
    info = _file_info(p, release_name or (queue_item.title if queue_item else None))
    info["original_file"] = os.path.basename(src)
    dest = episode_dest(db, series, episodes, info, os.path.splitext(src)[1].lower())
    score, _ = customformats.score_for(db, profile, p, size)
    targets = sorted(e.id for e in episodes)
    old_files = {e.file_id: db.get(MediaFile, e.file_id) for e in episodes if e.file_id}
    replaced = [] if recovered else _untracked_copies(db, series, episodes, dest)
    versions = {}
    if queue_item and not queue_item.manual:
        versions = _guard_upgrade(src, dest, p.quality, [f for f in old_files.values() if f], replaced, cfg, recovered)
    method = _transfer_video(db, queue_item, src, dest, mode, cfg, targets, recovered)
    mf = MediaFile(media_type="episode", series_id=series.id, path=dest, size=size, quality=p.quality,
                   proper=p.revision, languages=p.languages, release_group=p.release_group,
                   release_name=info["release_name"], format_score=score,
                   media_info={"codec": p.codec, "hdr": p.hdr, "audio": p.audio, "channels": p.audio_channels})
    probe_file(mf, cfg)
    _check_replacements(versions)
    db.add(mf)
    db.flush()
    for e in episodes:
        e.file = mf
    _record_import(queue_item, targets, mf, src)
    db.flush()
    for fid, f in old_files.items():
        still_used = db.query(Episode).filter(Episode.file_id == fid).count()
        if f and not still_used:
            if os.path.normcase(f.path) != os.path.normcase(dest):
                remove_old(db, f, cfg)
            db.delete(f)
    for path in replaced:
        try:
            recycle.remove(path, cfg)
            log.info("Nicht verknüpfte Datei derselben Folge ersetzt: %s", path)
        except OSError as e:
            log.warning("Nicht verknüpfte Datei konnte nicht entfernt werden: %s (%s)", path, e)
    upgraded = bool(old_files or replaced)
    label = ", ".join(f"S{e.season:02d}E{e.number:02d}" for e in sorted(episodes, key=lambda e: (e.season, e.number)))
    db.add(History(event="upgraded" if upgraded else "imported", media_type="series", series_id=series.id,
                   episode_ids=[e.id for e in episodes], source_title=info["release_name"] or os.path.basename(src),
                   quality=p.quality, download_id=queue_item.download_id if queue_item else None,
                   indexer=queue_item.indexer_name if queue_item else None,
                   data={"path": dest, "method": method, "size": size, "languages": p.languages,
                         **({"replaced_untracked": replaced} if replaced else {}),
                         **({"recovered": True} if recovered else {})}))
    db.flush()
    log.info("Importiert (%s): %s %s → %s", method, series.title, label, dest)
    publish("series.updated", {"id": series.id})
    notify("upgrade" if upgraded else "import", f"{series.title} {label} – {p.quality}",
           {"title": series.title, "path": dest, "poster": (series.images or {}).get("poster"), "series_id": series.id,
            "episode_ids": [e.id for e in episodes], "file_id": mf.id, "quality": p.quality,
            "release_title": info["release_name"], "download_id": queue_item.download_id if queue_item else None})
    return mf


# ------------------------------------------------------------------------------------- downloads
def _expected_minutes(target: Movie | Series, q: QueueItem, src: str) -> int | None:
    if isinstance(target, Movie):
        return target.runtime
    parsed = refine_for_series(target, parse_path(src))
    episodes = map_episodes(target, parsed) if not parsed.full_season else []
    if not episodes:
        if q.episode_ids:
            ids = set(q.episode_ids)
            episodes = [e for e in target.episodes if e.id in ids]
        else:
            episodes = map_episodes(target, refine_for_series(target, parse(q.title)))
    # Specials and short episodes can legitimately be as brief as a sample.
    if any(e.season == 0 for e in episodes) or 0 in parsed.seasons:
        return None
    return min((e.runtime or target.runtime or 0 for e in episodes), default=target.runtime)


def _download_files(target: Movie | Series | None, q: QueueItem, path: str, cfg: dict, skipped: list[str]) -> list[str]:
    limit = cfg.get("sample_max_mb", 150)
    files = video_files(path, limit, title=target.title if target else None, skipped_samples=skipped)
    if not target or limit <= 0 or not cfg.get("probe_files", True):
        return files
    keep = []
    for src in files:
        if 0 < os.path.getsize(src) <= limit * 1024 * 1024:
            expected = _expected_minutes(target, q, src)
            if expected and expected >= 10:
                info = mediainfo.probe(src)
                duration = (info or {}).get("duration_min") or 0
                if 0 < duration <= min(3, expected / 5):
                    log.info("Sample übersprungen: %s (%s von ca. %s Minuten)", src, duration, expected)
                    skipped.append(os.path.basename(src))
                    continue
        keep.append(src)
    return keep


def process_download(db: Session, q: QueueItem, path: str, mode: str) -> tuple[bool, list[str]]:
    """Import a finished download. Returns (fully_imported, messages)."""
    from . import unpack

    cfg = settings_mod.get(db, "media")
    skipped: list[str] = []
    target = db.get(Movie, q.movie_id) if q.media_type == "movie" else db.get(Series, q.series_id)
    files = _download_files(target, q, path, cfg, skipped) if path and os.path.exists(path) else []
    extracted = None
    if not files and path and os.path.isdir(path) and cfg.get("unpack_archives", True):
        try:
            extracted = unpack.unpack(path, skip_samples=cfg.get("sample_max_mb", 150) > 0,
                                      title=target.title if target else None)
        except unpack.UnpackError as e:
            unpack.cleanup(os.path.join(path, unpack.UNPACK_DIR))
            return False, [f"Entpacken fehlgeschlagen: {e}"]
        if extracted:
            files = _download_files(target, q, extracted, cfg, skipped)
            path = extracted
            mode = "move"  # the extracted copy is ours
    if q.media_type == "movie" and files:
        files = [max(files, key=os.path.getsize)]  # only the main file is imported
    _tracking.tracker = _ImportTracker(q.id, files) if files else None
    try:
        return _process_download(db, q, path, mode, files, skipped)
    finally:
        _tracking.tracker = None
        import_progress.pop(q.id, None)
        unpack.cleanup(extracted)


def _completed_targets(db: Session, q: QueueItem) -> dict[int, str]:
    """Only trust links saved by this job that still point at an actual library file."""
    completed = {}
    for key, receipt in (q.import_state or {}).get("done", {}).items():
        target = db.get(Movie if q.media_type == "movie" else Episode, int(key))
        if not target or target.file_id != receipt["id"]:
            continue
        file = db.get(MediaFile, target.file_id)
        if (file and file.path == receipt["path"] and file.added.isoformat() == receipt["added"]
                and os.path.isfile(file.path) and os.path.getsize(file.path)):
            completed[target.id] = receipt["src"]
    return completed


def _process_download(db: Session, q: QueueItem, path: str, mode: str, files: list[str],
                      skipped: list[str]) -> tuple[bool, list[str]]:
    completed = _completed_targets(db, q)
    pending = (q.import_state or {}).get("pending")
    recover = None
    if pending and not os.path.exists(pending["src"]):
        if pending["preexisting"] or not os.path.isfile(pending["dest"]):
            return False, ["Unterbrochener Import nicht eindeutig nachweisbar, bitte Ziel prüfen"]
        # Rebuild metadata from the original release. _transfer_video verifies the exact
        # destination, content signature and targets before any library changes.
        recover = pending["src"]
        files = [recover, *files]
    messages: list[str] = []
    if q.media_type == "movie":
        movie = db.get(Movie, q.movie_id)
        if not movie:
            return False, ["Film existiert nicht mehr in der Bibliothek"]
        if movie.id in completed:
            return True, ["Bereits importiert"]
        if not files:
            return False, [_empty_message(path, skipped)]
        src = files[0]
        p = parse_path(src)
        rp = parse(q.title)
        if p.quality == "Unknown" or rp.quality != "Unknown":
            p.quality, p.source, p.resolution = rp.quality, rp.source, rp.resolution
            p.revision = max(p.revision, rp.revision)
        p.languages = rp.languages if rp.languages != ["english"] else p.languages
        p.release_group = p.release_group or rp.release_group
        p.edition = p.edition or rp.edition
        try:
            import_movie_file(db, movie, src, p, mode=mode, queue_item=q, release_name=q.title,
                              recovered=src == recover)
            db.commit()
        except (OSError, ImportError_) as e:
            db.rollback()
            return False, [f"Import fehlgeschlagen: {e}"]
        return True, ["Unterbrochener Import abgeschlossen"] if recover else []

    series = db.get(Series, q.series_id)
    if not series:
        return False, ["Serie existiert nicht mehr in der Bibliothek"]
    rp = refine_for_series(series, parse(q.title))
    allowed = set(q.episode_ids or [e.id for e in map_episodes(series, rp)])
    if not allowed:
        return False, ["Keine eindeutigen Zielepisoden für diesen Download"]
    missing = allowed - completed.keys()
    if not files and not completed:
        return False, [_empty_message(path, skipped)]
    for src in files:
        p = refine_for_series(series, parse_path(src))
        if not p.is_tv or not (p.episodes or p.absolute_episodes or p.air_date):
            # file without episode info inside a single-episode release
            if len(files) == 1 and rp.is_tv and (rp.episodes or rp.absolute_episodes or rp.air_date):
                p = rp
            else:
                messages.append(f"{os.path.basename(src)}: keine Episodennummer erkannt")
                if src == recover:
                    break
                continue
        eps = map_episodes(series, p)
        ids = {e.id for e in eps}
        if not ids or not ids <= allowed or len(ids) < len(set(p.episodes or p.absolute_episodes)):
            messages.append(f"{os.path.basename(src)}: enthält unbekannte oder nicht angeforderte Episoden")
            if src == recover:
                break
            continue
        if not ids <= missing:
            if not all(completed.get(i) == src for i in ids):
                messages.append(f"{os.path.basename(src)}: Überschneidung mit bereits importierten Episoden")
            continue
        if p.quality == "Unknown" and rp.quality != "Unknown":
            p.quality, p.source, p.resolution = rp.quality, rp.source, rp.resolution
        if rp.languages != ["english"]:
            p.languages = rp.languages
        p.release_group = p.release_group or rp.release_group
        try:
            import_episode_file(db, series, eps, src, p, mode=mode, queue_item=q, release_name=q.title,
                                recovered=src == recover)
            # the file is already moved: persist it now. Holding one transaction over a whole season pack would
            # block the database for minutes, and a later error would roll back records of files already moved.
            db.commit()
            missing -= ids
        except (OSError, ImportError_) as e:
            db.rollback()
            messages.append(f"{os.path.basename(src)}: Import fehlgeschlagen: {e}")
            if src == recover or not os.path.exists(src):
                break  # keep the journal until this move has been resolved
    if missing:
        labels = [f"S{e.season:02d}E{e.number:02d}" for e in series.episodes if e.id in missing]
        messages.append(f"{len(missing)} erwartete Episode(n) fehlen: {', '.join(sorted(labels)) or 'unbekannt'}")
    if messages:
        return False, messages
    if recover:
        return True, ["Unterbrochener Import abgeschlossen"]
    return True, [] if files else ["Bereits importiert"]


def _empty_message(path: str, skipped: list[str]) -> str:
    if not path or not os.path.exists(path):
        return f"Pfad nicht gefunden: {path} (Remote-Path-Mapping prüfen)"
    if skipped:
        label = "Sample" if len(skipped) == 1 else "Samples"
        return f"Keine Hauptdatei gefunden. {len(skipped)} {label} übersprungen: {', '.join(skipped[:3])}"
    return "Keine Videodateien im Download gefunden"


# ------------------------------------------------------------------------------------- manual import
def scan_for_manual_import(db: Session, path: str) -> list[dict]:
    """Suggest a mapping for every video file below ``path``."""

    cfg = settings_mod.get(db, "media")
    files = video_files(path, cfg.get("sample_max_mb", 150))
    movies = db.query(Movie).all()
    series_all = db.query(Series).all()
    out = []
    for f in files:
        p = parse_path(f)
        item: dict = {"path": f, "size": os.path.getsize(f), "parsed": p.to_dict(), "quality": p.quality,
                      "languages": p.languages, "movie_id": None, "series_id": None, "episode_ids": [], "rejections": []}
        if not has_episode_info(p):
            s_abs = next((s for s in series_all if has_episode_info(refine_for_series(s, p))), None)
            if s_abs:
                p = refine_for_series(s_abs, p)
                item.update(parsed=p.to_dict(), languages=p.languages)
        if p.is_tv:
            s = next((s for s in series_all if series_title_matches(s, p)), None)
            if s:
                item["series_id"] = s.id
                item["episode_ids"] = [e.id for e in map_episodes(s, p)]
                if not item["episode_ids"]:
                    item["rejections"].append("Episode nicht gefunden")
            else:
                item["rejections"].append(f"Serie '{p.title}' nicht in der Bibliothek")
        else:
            m = next((m for m in movies if movie_title_matches(m, p)), None)
            if m:
                item["movie_id"] = m.id
            else:
                item["rejections"].append(f"Film '{p.title}' nicht in der Bibliothek")
        out.append(item)
    return out


def _manual_target(db: Session, it: dict):
    p = parse_path(it["path"])
    if it.get("quality"):
        p.quality = it["quality"]
    if it.get("languages"):
        p.languages = it["languages"]
    info = dict(_file_info(p, None), original_file=os.path.basename(it["path"]))
    ext = os.path.splitext(it["path"])[1].lower()
    if it.get("movie_id"):
        movie = db.get(Movie, it["movie_id"])
        if not movie:
            raise ImportError_("Film nicht gefunden")
        dest = os.path.join(movie.path, movie_file_name(db, movie, info, ext))
        return p, movie, [], dest, [movie.file] if movie.file else []
    if it.get("series_id") and it.get("episode_ids"):
        series = db.get(Series, it["series_id"])
        eps = [db.get(Episode, i) for i in it["episode_ids"]]
        if not series or any(not e or e.series_id != series.id for e in eps):
            raise ImportError_("Episodenzuordnung prüfen")
        dest = episode_dest(db, series, eps, info, ext)
        return p, series, eps, dest, list({e.file_id: e.file for e in eps if e.file}.values())
    raise ImportError_("Keine Zuordnung angegeben")


def _preview_version(src, dest, old) -> str:
    # Metadata only: do not read multi-gigabyte videos to validate a preview.
    state = [(str(path), _file_version(path)) for path in [src, dest, *(f.path for f in old)]]
    return hashlib.sha256(repr(state).encode()).hexdigest()


def manual_preview(db: Session, items: list[dict]) -> list[dict]:
    rows = []
    reserve = settings_mod.get(db, "media").get("min_free_space_mb", 200) * 1024 * 1024
    targets = {}
    volumes = {}
    for it in items:
        row = {"path": it.get("path", "")}
        rows.append(row)
        try:
            src = Path(row["path"])
            if not src.is_file():
                raise ImportError_("Quelldatei fehlt")
            p, target, eps, dest, old = _manual_target(db, it)
            size = src.stat().st_size
            row.update(destination=dest, quality=p.quality, size=size, version=_preview_version(src, dest, old),
                       previous=sorted({f.quality for f in old}), exists=os.path.lexists(dest))
            key = os.path.normcase(os.path.abspath(dest))
            keys = [("path", key), ("path", os.path.normcase(os.path.abspath(src)))]
            keys.extend([("episode", e.id) for e in eps] if eps else [("movie", target.id)])
            for k in keys:
                if k in targets:
                    targets[k]["error"] = row["error"] = "Doppelte Quelle oder Zuordnung. Nur eine Datei auswählen."
                targets[k] = row
            if row["exists"] and not any(os.path.normcase(os.path.abspath(f.path)) == key for f in old):
                raise ImportError_("Ziel bereits durch eine andere Datei belegt")
            if row["exists"] and os.path.samefile(src, dest):
                raise ImportError_("Quelle und Ziel sind bereits dieselbe Datei")
            folder = Path(dest).absolute().parent
            while not folder.exists() and folder.parent != folder:
                folder = folder.parent
            device = folder.stat().st_dev
            if device not in volumes:
                volumes[device] = [shutil.disk_usage(folder).free, 0]
            volumes[device][1] += size
            row["free"] = volumes[device][0]
            if row["free"] - size <= reserve:
                raise ImportError_("Speicherplatz inklusive Mindestreserve reicht nicht aus")
            row["space_warning"] = row["free"] - volumes[device][1] <= reserve
        except (OSError, ImportError_, ValueError, KeyError, TypeError) as e:
            row["error"] = str(e)
    return rows


def manual_import(db: Session, items: list[dict], mode: str = "copy") -> list[dict]:
    results = []
    for it, row in zip(items, manual_preview(db, items), strict=True):
        try:
            if row.get("error"):
                raise ImportError_(row["error"])
            p, target, eps, dest, old = _manual_target(db, it)
            if (dest != it.get("expected_destination", dest)
                    or os.path.lexists(dest) != it.get("expected_exists", row["exists"])
                    or _preview_version(it["path"], dest, old) != it.get("expected_version", row["version"])):
                raise ImportError_("Quelle oder Ziel hat sich geändert. Vorschau erneut öffnen.")
            if eps:
                import_episode_file(db, target, eps, it["path"], p, mode=mode)
            else:
                import_movie_file(db, target, it["path"], p, mode=mode)
            db.commit()
            results.append({"path": it["path"], "ok": True})
        except Exception as e:
            db.rollback()
            results.append({"path": row["path"], "ok": False, "error": str(e)})
    return results


# ------------------------------------------------------------------------------------- rename
def rename_preview(db: Session, movie: Movie | None = None, series: Series | None = None) -> list[dict]:
    out = []
    if movie and movie.file:
        f = movie.file
        p = parse(f.release_name) if f.release_name else parse_path(f.path)
        info = {**_file_info(p, f.release_name), "quality": f.quality, "revision": f.proper,
                "languages": f.languages, "release_group": f.release_group, "edition": f.edition}
        new = os.path.join(movie.path, movie_file_name(db, movie, info, os.path.splitext(f.path)[1]))
        if os.path.normcase(new) != os.path.normcase(f.path):
            out.append({"file_id": f.id, "existing": f.path, "new": new})
    if series:
        by_file: dict[int, list[Episode]] = {}
        for e in series.episodes:
            if e.file_id:
                by_file.setdefault(e.file_id, []).append(e)
        for fid, eps in by_file.items():
            f = db.get(MediaFile, fid)
            p = parse(f.release_name) if f.release_name else parse_path(f.path)
            info = {**_file_info(p, f.release_name), "quality": f.quality, "revision": f.proper,
                    "languages": f.languages, "release_group": f.release_group}
            new = episode_dest(db, series, eps, info, os.path.splitext(f.path)[1])
            if os.path.normcase(new) != os.path.normcase(f.path):
                out.append({"file_id": f.id, "existing": f.path, "new": new})
    targets = Counter(os.path.normcase(os.path.abspath(r["new"])) for r in out)
    for r in out:
        if targets[os.path.normcase(os.path.abspath(r["new"]))] > 1:
            r["conflict"] = "Mehrere Dateien haben denselben Zielnamen."
        elif os.path.lexists(r["new"]):
            r["conflict"] = "Ziel ist bereits belegt."
        elif not os.path.isfile(r["existing"]):
            r["conflict"] = "Quelldatei fehlt."
    return out


def _rename_exclusive(src: str, dest: str) -> None:
    # Unlike rename on POSIX, link never overwrites a concurrent arrival.
    try:
        os.link(src, dest)
    except FileExistsError:
        raise
    except OSError:
        with open(src, "rb") as source, open(dest, "xb") as target:
            try:
                shutil.copyfileobj(source, target, 8 << 20)
                target.flush()
                shutil.copystat(src, dest)
            except OSError:
                target.close()
                os.unlink(dest)
                raise
    os.unlink(src)


def rename_apply(db: Session, movie: Movie | None = None, series: Series | None = None) -> int:
    n = 0
    plan = rename_preview(db, movie, series)
    for r in plan:
        if r.get("conflict"):
            raise ImportError_(f"{r['conflict']} {r['new']}")
    for r in plan:
        f = db.get(MediaFile, r["file_id"])
        try:
            os.makedirs(os.path.dirname(r["new"]), exist_ok=True)
            _rename_exclusive(r["existing"], r["new"])
            old_dir = os.path.dirname(r["existing"])
            f.path = r["new"]
            n += 1
            db.add(History(event="renamed", media_type="movie" if movie else "series",
                           movie_id=movie.id if movie else None, series_id=series.id if series else None,
                           source_title=os.path.basename(r["existing"]), data=r))
            db.commit()  # retain earlier successful renames if a later target appears
            try:
                os.rmdir(old_dir)
            except OSError:
                pass
        except OSError as e:
            raise ImportError_(f"Umbenennen fehlgeschlagen: {e}") from e
    db.flush()
    if n:
        target = movie or series
        notify("rename", f"{target.title}: {n} Datei(en) umbenannt",
               {"movie_id": movie.id if movie else None, "series_id": series.id if series else None})
    return n
