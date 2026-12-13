import errno
import io
import sqlite3
import zipfile
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import config
from app.db import session_scope
from app.downloadclients.base import ClientItem
from app.indexers.newznab import Release
from app.models import DownloadClient, History, Indexer, MediaFile, QueueItem, utcnow
from app.services import backup, grab, importer, queue


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_failed_copy_preserves_both_files(tmp_path, monkeypatch, mode):
    src, dest = tmp_path / "source", tmp_path / "movie"
    src.write_bytes(b"new")
    dest.write_bytes(b"old")

    def fail_copy(source, staged, report):
        Path(staged).write_bytes(b"n")
        raise OSError(errno.ENOSPC, "disk full")

    def cross_device(*args):
        raise OSError(errno.EXDEV, "other volume")

    monkeypatch.setattr(importer, "_copy", fail_copy)
    monkeypatch.setattr(importer.os, "replace", cross_device)
    with pytest.raises(OSError, match="disk full"):
        importer.transfer(str(src), str(dest), mode, False)
    assert src.read_bytes() == b"new" and dest.read_bytes() == b"old"
    assert set(tmp_path.iterdir()) == {src, dest}


def test_rename_checks_preview_and_racing_target(tmp_path, monkeypatch):
    src, dest = tmp_path / "source.mkv", tmp_path / "target.mkv"
    src.write_bytes(b"old")
    f = MediaFile(id=1, path=str(src), release_name="Film.2022", quality="HDTV-720p")
    movie = SimpleNamespace(path=str(tmp_path), file=f)
    monkeypatch.setattr(importer, "movie_file_name", lambda *args: dest.name)
    assert "conflict" not in importer.rename_preview(None, movie)[0]
    dest.write_bytes(b"other")
    assert importer.rename_preview(None, movie)[0]["conflict"]
    with pytest.raises(importer.ImportError_):
        importer.rename_apply(None, movie)
    with pytest.raises(FileExistsError):
        importer._rename_exclusive(str(src), str(dest))
    assert src.read_bytes() == b"old" and dest.read_bytes() == b"other"


def test_invalid_sqlite_with_valid_header():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mediacraft.db", b"SQLite format 3" + bytes(500))
    with pytest.raises(ValueError):
        backup.validate(buf.getvalue())


@pytest.mark.parametrize("fail", [False, True])
def test_restore_pair(tmp_path, monkeypatch, fail):
    db = tmp_path / "live.db"
    cfg = tmp_path / "config.json"
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", db)
    monkeypatch.setattr(config, "_CONFIG_FILE", cfg)
    with closing(sqlite3.connect(db)) as conn:
        for table in ("movies", "series", "queue", "settings"):
            conn.execute(f"CREATE TABLE {table}(id INTEGER)")
        conn.execute("PRAGMA user_version=1")
    cfg.write_bytes(b'{"version":1}')
    backup.stage_restore_from(backup.create_backup()["name"])
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA user_version=2")
    cfg.write_bytes(b'{"version":2}')
    replace = Path.replace

    def selective_error(self, target):
        if fail and target == cfg:
            raise OSError("locked config")
        return replace(self, target)

    monkeypatch.setattr(Path, "replace", selective_error)
    config._apply_pending_restore()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == (2 if fail else 1)
    assert cfg.read_bytes() == (b'{"version":2}' if fail else b'{"version":1}')
    assert (tmp_path / "restore_failed.zip").exists() == fail


@pytest.mark.parametrize("protocol", ["torrent", "usenet"])
def test_lost_client_response(monkeypatch, protocol):
    accepted = []
    digest = "a" * 40

    def accept(req):
        accepted.append(ClientItem(digest if protocol == "torrent" else "nzo123", req.title, req.category, "queued"))
        raise RuntimeError("interrupted")

    with session_scope() as db:
        idx = Indexer(name="Recovery", url="http://example.invalid", enabled=False)
        client = DownloadClient(name="Recovery", kind="sabnzbd", enabled=False)
        db.add_all([idx, client])
        db.flush()
        monkeypatch.setattr(grab, "pick_client", lambda *args: client)
        monkeypatch.setattr(grab, "get_client", lambda c: SimpleNamespace(add=accept))
        monkeypatch.setattr(grab.newznab, "download", lambda *a, **kw: (b"<nzb/>", "application/x-nzb"))
        url = "magnet:?xt=urn:btih:" + digest if protocol == "torrent" else "test"
        release = Release("guid", "Film.2023", idx.id, idx.name, protocol, url)
        with pytest.raises(RuntimeError, match="interrupted"):
            grab.grab(db, release, quality="Unknown", languages=[], movie_id=987654)
        with pytest.raises(grab.GrabError, match="unbestätigt"):
            grab.grab(db, release, quality="Unknown", languages=[], movie_id=987654)
        assert len(accepted) == 1
        cid = client.id
    with session_scope() as db:
        item = db.query(QueueItem).filter_by(download_client_id=cid).one()
        client = db.get(DownloadClient, cid)
        item.added = utcnow() - timedelta(minutes=3)
        assert item.status == "submitting"
        assert queue._recover_submission(db, item, client, {}) is None
        ci = accepted[0]
        if protocol == "usenet":
            assert queue._recover_submission(db, item, client, {"a": ci, "b": ci}) is None
        assert queue._recover_submission(db, item, client, {ci.download_id: ci}) is ci
        assert item.status == "grabbed" and item.download_id == ci.download_id
        assert db.query(History).filter_by(download_id=ci.download_id, movie_id=987654).count() == 1
        db.delete(item)
        db.delete(client)
        db.delete(db.get(Indexer, item.indexer_id))
