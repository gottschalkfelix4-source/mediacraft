"""Read-only library checks and operational summaries."""
from collections import defaultdict
from datetime import timedelta
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import threading

from sqlalchemy import func

from ..models import History, MediaFile, Movie, Notification, QueueItem, RootFolder, Series, Setting, utcnow
from ..core import settings
from . import notifications
from .queue import TRACKED

_lock = threading.Lock()
SERVERS = ("plex", "jellyfin", "emby")


def _digest(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _decode(path):
    result = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
                             "-threads", "2", "-i", str(Path(path).absolute()), "-map", "0:v:0", "-map", "0:a?",
                             "-f", "null", "-"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=6 * 3600, check=False)
    return result.returncode == 0


def audit(db, mode="duplicates"):
    if mode not in ("duplicates", "integrity"):
        raise ValueError("Unbekannte Prüfung")
    if mode == "integrity" and not shutil.which("ffmpeg"):
        raise ValueError("FFmpeg ist nicht installiert")
    if not _lock.acquire(False):
        raise ValueError("Eine Dateiprüfung läuft bereits")
    try:
        paths = db.query(MediaFile.path).distinct().all()
        db.commit()
        groups, seen, problems = defaultdict(list), set(), []
        for (path,) in paths:
            try:
                st = os.stat(path)
                if not os.path.isfile(path) or not st.st_size:
                    problems.append([path, "Leer oder keine reguläre Datei"])
                    continue
                identity = (st.st_dev, st.st_ino) if st.st_ino else path
                if identity in seen:
                    continue
                seen.add(identity)
                groups[st.st_size].append(path)
            except OSError as e:
                problems.append([path, str(e)])
        duplicates = []
        for size, files in groups.items():
            hashes = defaultdict(list)
            if mode == "duplicates" and len(files) < 2:
                continue
            for path in files:
                try:
                    if mode == "duplicates":
                        hashes[_digest(path)].append(path)
                    elif not _decode(path):
                        problems.append([path, "Dekodierung fehlgeschlagen. Datei oder Codec prüfen."])
                except (OSError, subprocess.TimeoutExpired) as e:
                    problems.append([path, str(e)])
            duplicates.extend({"size": size, "paths": group} for group in hashes.values() if len(group) > 1)
        key = "_audit_" + mode
        report = {"date": utcnow().isoformat() + "Z", "count": len(paths), "groups": duplicates, "errors": problems}
        db.merge(Setting(key=key, value=report))
        return {"paths": len(paths), "groups": len(duplicates), "errors": len(problems)}
    finally:
        _lock.release()


def overview(db):
    roots = {}
    reserve = settings.get(db, "media").get("min_free_space_mb", 200) * 1024 ** 2
    for (path,) in db.query(RootFolder.path):
        try:
            free = shutil.disk_usage(path).free
            device = os.stat(path).st_dev
        except OSError:
            free, device = None, path
        roots[path] = (device, free)
    loads = defaultdict(int)
    unknown = 0
    for size, movie, series in db.query(QueueItem.size, Movie.root_folder, Series.root_folder).outerjoin(
            Movie, Movie.id == QueueItem.movie_id).outerjoin(Series, Series.id == QueueItem.series_id).filter(
                QueueItem.status.in_(TRACKED)):
        root = movie or series
        if not size or root not in roots:
            unknown += 1
        else:
            loads[roots[root][0]] += size
    disks = [{"path": path, "free": free, "planned": loads[device],
              "remaining": None if free is None else free - loads[device] - reserve} for path, (device, free) in roots.items()]
    counts = {}
    for name, event, count in db.query(History.indexer, History.event, func.count()).filter(
            History.date >= utcnow() - timedelta(days=30), History.indexer.isnot(None),
            History.event.in_(("grabbed", "imported", "upgraded", "failed"))).group_by(History.indexer, History.event):
        counts.setdefault(name, {"name": name, "grabbed": 0, "imported": 0, "upgraded": 0, "failed": 0})[event] = count
    # A season pack can generate many imports. Count one outcome per distinct client job.
    outcomes = defaultdict(dict)
    for name, download, event in db.query(History.indexer, History.download_id, History.event).filter(
            History.date >= utcnow() - timedelta(days=30), History.indexer.isnot(None),
            History.download_id.isnot(None), History.event.in_(("imported", "upgraded", "failed"))):
        if download:
            outcomes[name][download] = outcomes[name].get(download, False) or event != "failed"
    for name, row in counts.items():
        row.update(success=sum(outcomes[name].values()), finished=len(outcomes[name]))
    servers = [{"id": n.id, "name": n.name, "kind": n.kind} for n in db.query(Notification).filter(
        Notification.enabled.is_(True), Notification.kind.in_(SERVERS))]
    reports = {s.key[7:]: s.value for s in db.query(Setting).filter(Setting.key.in_(("_audit_duplicates", "_audit_integrity")))}
    return {"disks": disks, "reserve": reserve, "unknown": unknown, "indexers": list(counts.values()),
            "servers": servers, "reports": reports, "running": _lock.locked(),
            "backup_target": os.getenv("MEDIACRAFT_BACKUP_DIR") or None}


def refresh_server(db, server_id: int):
    server = db.get(Notification, server_id)
    if not server or not server.enabled or server.kind not in SERVERS:
        raise ValueError("Kein aktiver Medienserver")
    try:
        notifications.test(server)
    except Exception:
        raise ValueError("Aktualisierung fehlgeschlagen. Adresse und Zugangsdaten prüfen.") from None
    return {"server": server.name}
