from contextlib import closing
import os
import shutil
import sqlite3
import subprocess

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import Base
from app.models import History, MediaFile, Movie, Notification, QualityProfile, QueueItem, RootFolder, Series
from app.services import arr_import, backup, tools


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        session.add(QualityProfile(id=1, name="Test"))
        session.commit()
        yield session
    engine.dispose()


def test_duplicates(db, tmp_path):
    a, b, c, d = [tmp_path / name for name in "abcd"]
    a.write_bytes(b"demo")
    b.write_bytes(b"demo")
    c.write_bytes(b"test")
    os.link(a, d)
    for path in (a, b, c, d):
        db.add(MediaFile(path=str(path), media_type="movie"))
    db.commit()
    assert tools.audit(db)["groups"] == 1
    db.commit()
    result = tools.overview(db)["reports"]["duplicates"]
    assert len(result["groups"][0]["paths"]) == 2 and not result["errors"]
    assert all(p.exists() for p in (a, b, c, d))


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg unavailable")
def test_decode(db, tmp_path):
    good = tmp_path / "ok.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=64x64:duration=1",
                    "-c:v", "ffv1", str(good)], check=True)
    bad = tmp_path / "bad.mkv"
    bad.write_bytes(b"broken video")
    for path in (good, bad):
        db.add(MediaFile(path=str(path), media_type="movie"))
    db.commit()
    assert tools.audit(db, "integrity")["errors"] == 1
    db.commit()
    assert tools.overview(db)["reports"]["integrity"]["errors"][0][0] == str(bad)


def test_forecast_and_indexers(db, tmp_path):
    db.add(RootFolder(path=str(tmp_path)))
    db.add(Movie(id=3, title="Movie", quality_profile_id=1, root_folder=str(tmp_path), path="demo"))
    db.add(QueueItem(download_client_id=1, download_id="1", movie_id=3, title="movie",
                     protocol="usenet", media_type="movie", size=123))
    for event, did in [("imported", "1"), ("imported", "1"), ("failed", "2")]:
        db.add(History(event=event, download_id=did, media_type="movie", indexer="test"))
    db.commit()
    result = tools.overview(db)
    disk = result["disks"][0]
    assert disk["remaining"] == disk["free"] - 123 - result["reserve"]
    assert result["indexers"][0]["success"] == 1 and result["indexers"][0]["finished"] == 2


def test_mirror(db, tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIACRAFT_BACKUP_DIR", str(tmp_path))
    result = backup.scheduled_backup(db)
    assert (tmp_path / result["backup"]).read_bytes() == backup.backup_file(result["backup"]).read_bytes()
    monkeypatch.setenv("MEDIACRAFT_BACKUP_DIR", str(tmp_path / "missing"))
    with pytest.raises(ValueError):
        backup.mirror(result["backup"])
    assert backup.backup_file(result["backup"]).exists()


@pytest.mark.parametrize("source", ["sonarr", "radarr"])
def test_migration(db, tmp_path, monkeypatch, source):
    monkeypatch.setenv("MEDIACRAFT_MIGRATION_DIR", str(tmp_path))
    movies = source == "radarr"
    db.add(RootFolder(id=1, media_type="movie" if movies else "series", path=str(tmp_path)))
    db.commit()
    path = tmp_path / (source + ".db")
    with closing(sqlite3.connect(path)) as conn:
        if movies:
            conn.executescript("""
                CREATE TABLE MovieMetadata(Id, Title, TmdbId);
                INSERT INTO MovieMetadata VALUES (2,'Film',987);
                CREATE TABLE MovieFiles(Id, RelativePath);
                INSERT INTO MovieFiles VALUES (8,'Film.mkv');
                CREATE TABLE Movies(Id, Path, Monitored, MovieMetadataId, MovieFileId);
                INSERT INTO Movies VALUES (1,'/old/Film',1,2,8);
            """)
        else:
            conn.executescript("""
                CREATE TABLE Series(Id, Title, Path, TvdbId, Monitored);
                INSERT INTO Series VALUES (1,'Show','/old/Show',654,1);
                CREATE TABLE EpisodeFiles(Id, RelativePath);
                INSERT INTO EpisodeFiles VALUES (8,'Show.S01E02.mkv');
                CREATE TABLE Episodes(SeriesId, SeasonNumber, EpisodeNumber, Monitored, EpisodeFileId);
                INSERT INTO Episodes VALUES (1,1,2,1,8);
            """)
    media = tmp_path / ("Film/Film.mkv" if movies else "Show/Show.S01E02.mkv")
    media.parent.mkdir()
    media.write_bytes(b"demo")
    original = path.read_bytes()
    preview = arr_import.migrate(db, source, 1, 1)
    assert preview["count"] == 1 and not db.query(Movie).count() and not db.query(Series).count()
    with pytest.raises(ValueError):
        arr_import.migrate(db, source, 1, 1, "stale")
    assert arr_import.migrate(db, source, 1, 1, preview["confirmation"])["count"] == 1
    assert path.read_bytes() == original
    assert db.query(MediaFile).one().path == str(media)
    assert arr_import.migrate(db, source, 1, 1)["count"] == 0
    if movies:
        assert db.query(Movie).one().tmdb_id == 987
    else:
        assert db.query(Series).one().episodes[0].number == 2


@pytest.mark.parametrize("kind", ["plex", "jellyfin", "emby"])
def test_refresh(db, monkeypatch, kind):
    db.add(Notification(id=1, kind=kind, name="Server", enabled=True))
    db.commit()
    calls = []
    monkeypatch.setattr(tools.notifications, "test", lambda server: calls.append(server.kind))
    assert tools.refresh_server(db, 1)["server"] == "Server"
    assert calls == [kind]
