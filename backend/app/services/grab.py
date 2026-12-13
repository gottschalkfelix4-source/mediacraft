"""Sending an accepted release to a download client and tracking it in the queue."""
from __future__ import annotations

import logging
import os
import secrets
from typing import Optional

from sqlalchemy.orm import Session

from ..core import decision as dec
from ..core.bencode import info_hash, magnet_hash
from ..core.events import live_state, publish
from ..downloadclients.base import AddRequest, ClientError
from ..downloadclients.manager import Blackhole, get_client, pick_client
from ..indexers import newznab
from ..indexers.newznab import Release
from ..models import Episode, History, MediaFile, Indexer, Movie, QueueItem, Series
from .notifications import notify

log = logging.getLogger("grab")


class GrabError(Exception):
    pass


def grab_decision(db: Session, d: dec.Decision, manual: bool = False) -> dict:
    # RSS and delayed searches can run between disk scans. Never act on stale metadata
    # while an external encoder is replacing the existing file.
    if not manual:
        existing = []
        if d.movie_id:
            movie = db.get(Movie, d.movie_id)
            if movie and movie.file:
                existing.append(movie.file)
        elif d.episode_ids:
            existing = db.query(MediaFile).join(Episode, Episode.file_id == MediaFile.id).filter(
                Episode.id.in_(d.episode_ids)).all()
        for f in existing:
            try:
                changed = os.path.getsize(f.path) != f.size
            except OSError:
                changed = True
            if changed or (f.media_info or {}).get("missing_since"):
                raise GrabError("Bibliotheksdatei geändert oder vorübergehend nicht verfügbar. Warte auf Dateiscan.")
    return grab(db, d.release, quality=d.quality, languages=d.parsed.languages, format_score=d.format_score,
                movie_id=d.movie_id, series_id=d.series_id, episode_ids=d.episode_ids, manual=manual,
                revision=d.parsed.revision)


def grab(db: Session, r: Release, *, quality: str, languages: list[str], format_score: int = 0,
         movie_id: Optional[int] = None, series_id: Optional[int] = None, episode_ids: list[int] | None = None,
         manual: bool = False, revision: int = 0) -> dict:
    # Search, RSS and delayed grabs may already have ranked fallback candidates.
    # A missing response does not imply the previous candidate was rejected.
    if not manual and (movie_id or series_id):
        pending = db.query(QueueItem).filter_by(status="submitting")
        pending = pending.filter(QueueItem.movie_id == movie_id if movie_id else QueueItem.series_id == series_id)
        for previous in pending:
            if movie_id or not episode_ids or not previous.episode_ids or set(episode_ids).intersection(previous.episode_ids):
                raise GrabError("Vorherige Übergabe an den Downloadclient noch unbestätigt")
    idx = db.get(Indexer, r.indexer_id)
    if not idx:
        raise GrabError("Indexer existiert nicht mehr")
    target = db.get(Movie, movie_id) if movie_id else db.get(Series, series_id)
    client_cfg = pick_client(db, r.protocol, idx.download_client_id, target.tags if target else None)
    if not client_cfg:
        raise GrabError(f"Kein passender aktiver {r.protocol}-Downloadclient (Protokoll/Tags)")
    media_type = "movie" if movie_id else "series"
    category = client_cfg.movie_category if media_type == "movie" else client_cfg.tv_category

    content: Optional[bytes] = None
    magnet: Optional[str] = None
    if r.download_url.startswith("magnet:"):
        magnet = r.download_url
    else:
        try:
            body, ctype = newznab.download(db, idx, r.download_url, manual=manual)
        except newznab.IndexerError as e:
            if r.magnet:
                magnet = r.magnet
            else:
                raise GrabError(str(e)) from e
        else:
            if ctype == "application/x-magnet":
                magnet = body.decode()
            else:
                content = body
    if r.protocol == "torrent" and content and not info_hash(content):
        if r.magnet:
            content, magnet = None, r.magnet
        else:
            raise GrabError("Indexer lieferte keine gültige .torrent-Datei")
    if r.protocol == "usenet" and content and b"<nzb" not in content[:2000].lower():
        raise GrabError("Indexer lieferte keine gültige NZB-Datei")

    client = get_client(client_cfg)
    # A client can accept a request even when its response never reaches us.
    # Torrents have an intrinsic ID. NZB clients assign one only after submission.
    key = (info_hash(content) if content else magnet_hash(magnet or "")) if r.protocol == "torrent" else None
    if isinstance(client, Blackhole):
        key = client.expected_id(r.title)
    token = key or secrets.token_hex(8)
    title = f"{r.title}.mc-{token}" if r.protocol == "usenet" and not key else r.title
    req = AddRequest(title=title, category=category, content=content, magnet=magnet,
                     seed_ratio=idx.seed_ratio, seed_time=idx.seed_time,
                     filename=f"{title}.{'torrent' if r.protocol == 'torrent' else 'nzb'}")
    item = QueueItem(download_client_id=client_cfg.id, download_id=f"pending:{token}",
                     protocol=r.protocol, title=r.title, media_type=media_type, movie_id=movie_id, series_id=series_id,
                     episode_ids=episode_ids or [], quality=quality, languages=languages, format_score=format_score,
                     indexer_id=idx.id, indexer_name=idx.name, guid=r.guid, size=r.size, size_left=r.size,
                     status="submitting", manual=manual, messages=["Bestätigung des Downloadclients ausstehend"])
    db.add(item)
    db.commit()
    try:
        download_id = client.add(req)
    except ClientError as e:
        item.messages = [f"Übergabe nicht bestätigt: {e}. Client prüfen und ggf. Eintrag entfernen."]
        db.commit()
        raise GrabError(f"{client_cfg.name}: {e}") from e
    item.download_id = download_id.lower() if r.protocol == "torrent" else download_id
    item.status = "grabbed"
    item.messages = []
    db.add(History(event="grabbed", media_type=media_type, movie_id=movie_id, series_id=series_id,
                   episode_ids=episode_ids or [], source_title=r.title, quality=quality, indexer=idx.name,
                   download_client=client_cfg.name, download_id=item.download_id,
                   data={"size": r.size, "guid": r.guid, "info_url": r.info_url, "protocol": r.protocol,
                         "languages": languages, "format_score": format_score, "manual": manual,
                         "info_hash": r.info_hash or (magnet_hash(magnet) if magnet else None), "revision": revision}))
    db.commit()
    name = target.title if target else r.title
    log.info("Grabbed '%s' von %s → %s", r.title, idx.name, client_cfg.name)
    live_state["active_downloads"] = True  # poll the client quickly from now on
    publish("queue.updated", {"id": item.id})
    notify("grab", f"{name}: {r.title} ({quality}) via {idx.name}",
           {"title": r.title, "quality": quality, "indexer": idx.name,
            "poster": (target.images or {}).get("poster") if target else None, "movie_id": movie_id,
            "series_id": series_id, "episode_ids": episode_ids or [], "release_title": r.title, "size": r.size,
            "download_id": item.download_id, "download_client": client_cfg.name})
    return {"queue_id": item.id, "download_id": item.download_id, "client": client_cfg.name, "title": r.title}
