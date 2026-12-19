"""Imports must not run twice at once, and an error mid season pack must not lose files already moved."""
import os
import shutil
import subprocess
import zipfile
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import Base
from app.downloadclients.base import ClientError, ClientItem
from app.models import (Blocklist, DownloadClient, Episode, History, MediaFile, Movie, QualityProfile,
                        QueueItem, Season, Series, utcnow)
from app.services import importer, library, queue


@contextmanager
def _session():
    # The importer commits mid-test. Keep its queue entries out of other client tests.
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False, autoflush=False) as session:
        session.add(QualityProfile(id=1, name="Test"))
        session.commit()
        yield session
    engine.dispose()


def _series(s, root, title):
    pid = s.query(QualityProfile).first().id
    se = Series(title=title, year=2020, quality_profile_id=pid, root_folder=str(root), path=str(root / title))
    se.seasons.append(Season(number=1, monitored=True))
    for n in (1, 2, 3):
        se.episodes.append(Episode(season=1, number=n, title=f"Folge {n}", monitored=True,
                                   air_date_utc=library._dt(f"2020-01-0{n}T20:00:00")))
    s.add(se)
    s.flush()
    return se


def test_sample_markers_apply_to_direct_files_and_folders(tmp_path):
    dl = tmp_path / "Sample.Show.S01"
    dl.mkdir()
    main = dl / "Resampled.S01E01.Sampler.mkv"
    main.write_bytes(b"short episode")
    for name in ("Show.S01E01_SaMpLe02.MKV", "smpl-show.mp4", "[Sample].avi", "Samples/obfuscated.ts",
                 "SAMPLE-01/subdir/001.mkv"):
        clip = dl / name
        clip.parent.mkdir(parents=True, exist_ok=True)
        with clip.open("wb") as file:
            file.truncate(1024 * 1024 + 1)
        assert importer.video_files(str(clip), 1) == []
        assert importer.video_files(str(clip), 0) == [str(clip)]
    assert importer.video_files(str(dl), 1) == [str(main)]


def test_sample_in_known_title_is_not_a_marker(tmp_path):
    main = tmp_path / "The.Sample.Show.S01E01.mkv"
    main.write_bytes(b"episode")
    (tmp_path / "The.Sample.Show.S01E01-sample.mkv").write_bytes(b"clip")
    (tmp_path / "sample.mkv").write_bytes(b"clip")
    series = Series(title="The Sample Show")
    assert importer._download_files(series, QueueItem(), str(tmp_path), {"probe_files": False}, []) == [str(main)]


@pytest.mark.parametrize("runtime, duration, keep", [
    (None, 1, True), (5, 1, True), (10, 2.1, True), (10, 2, False),
    (90, 3, False), (90, 3.1, True), (90, 0, True), (90, None, True),
])
def test_duration_requires_reliable_evidence(tmp_path, monkeypatch, runtime, duration, keep):
    movie = Movie(id=1, runtime=runtime)
    job = QueueItem(media_type="movie", movie_id=movie.id)
    src = tmp_path / "main.mkv"
    src.write_bytes(b"movie")
    monkeypatch.setattr(importer.mediainfo, "probe", lambda path: {"duration_min": duration} if duration is not None else None)
    skipped = []
    files = importer._download_files(movie, job, str(src), {}, skipped)
    assert files == ([str(src)] if keep else [])
    assert skipped == ([] if keep else [src.name])


def test_runtime_probe_respects_settings_size_and_specials(tmp_path, monkeypatch):
    def unexpected(path):
        pytest.fail(f"unexpected probe: {path}")

    monkeypatch.setattr(importer.mediainfo, "probe", unexpected)
    series = Series(id=1, title="Show", runtime=42)
    series.episodes.append(Episode(id=1, season=0, number=1))
    job = QueueItem(media_type="series", series_id=1, title="Show.S00E01")
    src = tmp_path / "file.mkv"
    src.write_bytes(b"special")
    assert importer._download_files(series, job, str(src), {}, []) == [str(src)]
    job.title = "Show.S01E01"
    for cfg in ({"sample_max_mb": 0}, {"probe_files": False}):
        assert importer._download_files(series, job, str(src), cfg, []) == [str(src)]
    with src.open("wb") as file:
        file.truncate(1024 * 1024 + 1)
    assert importer._download_files(series, job, str(src), {"sample_max_mb": 1}, []) == [str(src)]


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg nicht installiert")
def test_unmarked_clip_cannot_replace_movie(tmp_path):
    clip = tmp_path / "a17b1234.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=64x64:rate=1:duration=60",
                    "-c:v", "mpeg4", str(clip)], check=True)
    old = tmp_path / "library" / "Film.mkv"
    old.parent.mkdir()
    old.write_bytes(b"original")
    with _session() as db:
        movie = Movie(title="Film", year=2020, runtime=90, quality_profile_id=1,
                      root_folder=str(tmp_path), path=str(old.parent))
        movie.file = MediaFile(media_type="movie", path=str(old), size=8)
        db.add(movie)
        db.flush()
        job = QueueItem(download_client_id=1, download_id="clip", protocol="usenet", title="Film.2020.1080p.WEB",
                        media_type="movie", movie_id=movie.id, output_path=str(clip))
        db.add(job)
        db.commit()
        assert not queue._do_import(db, job, DownloadClient(name="Test", kind="sabnzbd"))
        assert job.status == "import_blocked" and "Sample" in job.messages[0] and clip.name in job.messages[0]
        assert clip.exists() and old.read_bytes() == b"original" and movie.file.path == str(old)
        assert not db.query(History).count() and not job.import_state


def test_episode_clip_is_filtered_before_mapping_and_short_episode_survives(tmp_path, monkeypatch):
    dl = tmp_path / "Show.S01.1080p.WEB"
    dl.mkdir()
    clip = dl / "Show.S01E01.aaa.mkv"
    clip.write_bytes(b"clip")
    (dl / "Show.S01E01.main.mkv").write_bytes(b"main")
    (dl / "Show.S01E02.mkv").write_bytes(b"short")

    def probe(path):
        if Path(path).parent == dl:
            return {"duration_min": 1 if Path(path).read_bytes() != b"main" else 42}
        return None

    monkeypatch.setattr(importer.mediainfo, "probe", probe)
    with _session() as db:
        series = _series(db, tmp_path / "library", "Show")
        series.runtime = 42
        first, second = series.episodes[:2]
        second.runtime = 1
        job = QueueItem(download_client_id=1, download_id="mixed", protocol="usenet", title=dl.name,
                        media_type="series", series_id=series.id, episode_ids=[first.id, second.id])
        db.add(job)
        db.commit()
        assert importer.process_download(db, job, str(dl), "move") == (True, [])
        assert clip.exists() and Path(first.file.path).read_bytes() == b"main"
        assert Path(second.file.path).read_bytes() == b"short" and db.query(History).count() == 2


def test_sample_does_not_prevent_unpacking_main_file(tmp_path, monkeypatch):
    dl = tmp_path / "Show.S01E01.1080p.WEB"
    dl.mkdir()
    (dl / "obfuscated.mkv").write_bytes(b"clip")
    with zipfile.ZipFile(dl / "resampled.zip", "w") as archive:
        archive.writestr("Show.S01E01.mkv", b"main")
        archive.writestr("Samples/Show.S01E01.mkv", b"named clip")
    monkeypatch.setattr(importer.mediainfo, "probe", lambda path: (
        {"duration_min": 1} if path.endswith("obfuscated.mkv") else None))
    with _session() as db:
        series = _series(db, tmp_path / "library", "Show")
        first = series.episodes[0]
        first.runtime = 42
        job = QueueItem(download_client_id=1, download_id="zip", protocol="usenet", title=dl.name,
                        media_type="series", series_id=series.id, episode_ids=[first.id])
        db.add(job)
        db.commit()
        assert importer.process_download(db, job, str(dl), "move") == (True, [])
        assert Path(first.file.path).read_bytes() == b"main"


def test_running_import_is_not_started_twice(tmp_root):
    with _session() as s:
        se = _series(s, tmp_root / "safety", "Doppelshow")
        q = QueueItem(download_client_id=1, download_id="x1", protocol="usenet", title="Doppelshow.S01-GRP",
                      media_type="series", series_id=se.id, status="importing")
        s.add(q)
        s.flush()
        queue._importing.add(q.id)
        try:
            assert queue.import_running(q.id)
            assert queue._import(s, q, None) is False  # second caller backs off without touching the item
            assert q.status == "importing" and not q.messages
            # a different download has to wait too: only one import at a time overall
            other = QueueItem(download_client_id=1, download_id="x9", protocol="usenet", title="Andere.Show.S01-GRP",
                              media_type="series", series_id=se.id, status="downloading")
            s.add(other)
            s.flush()
            assert queue._import(s, other, None) is False and other.status == "downloading"
        finally:
            queue._importing.discard(q.id)
        s.rollback()


def test_error_mid_season_pack_keeps_files_already_imported(tmp_root, monkeypatch):
    dl = tmp_root / "safety-dl" / "Packshow.S01.1080p.WEB-DL-GRP"
    dl.mkdir(parents=True)
    for n in (1, 2, 3):
        (dl / f"Packshow.S01E0{n}.1080p.WEB-DL-GRP.mkv").write_bytes(b"\0" * 2048)
    with _session() as s:
        se = _series(s, tmp_root / "safety", "Packshow")
        q = QueueItem(download_client_id=1, download_id="x2", protocol="usenet", title="Packshow.S01.1080p.WEB-DL-GRP",
                      media_type="series", series_id=se.id, episode_ids=[e.id for e in se.episodes])
        s.add(q)
        s.commit()
        sid = se.id
        real, calls = importer.transfer, []

        def flaky(src, dest, mode, use_hardlinks=True):
            calls.append(src)
            if "S01E02" in src:
                raise OSError("Netzlaufwerk weg")
            return real(src, dest, mode, use_hardlinks)

        monkeypatch.setattr(importer, "transfer", flaky)
        ok, messages = importer.process_download(s, q, str(dl), "move")
        assert not ok and any("Netzlaufwerk weg" in m for m in messages)
        s.rollback()  # whatever the caller does afterwards: E01 and E03 are already committed
        s.expire_all()
        have = sorted(e.number for e in s.get(Series, sid).episodes if e.file_id)
        assert have == [1, 3]
        assert s.query(MediaFile).filter(MediaFile.series_id == sid).count() == 2


def test_empty_download_does_not_claim_earlier_episode_files(tmp_root):
    empty = tmp_root / "safety-dl" / "Leershow.S01-GRP"
    (empty / "Leershow.S01E01-GRP").mkdir(parents=True)
    (empty / "Leershow.S01E01-GRP" / "House-of-Usenet.com.url").write_text("x")
    with _session() as s:
        se = _series(s, tmp_root / "safety", "Leershow")
        q = QueueItem(download_client_id=1, download_id="x3", protocol="usenet", title="Leershow.S01-GRP",
                      media_type="series", series_id=se.id, episode_ids=[e.id for e in se.episodes])
        s.add(q)
        s.flush()
        assert importer.process_download(s, q, str(empty), "move")[0] is False  # nothing there, nothing linked
        for e in se.episodes:
            f = MediaFile(media_type="episode", series_id=se.id, path=str(tmp_root / f"l{e.number}.mkv"), size=1)
            Path(f.path).write_bytes(b"x")
            s.add(f)
            s.flush()
            e.file_id = f.id
        ok, messages = importer.process_download(s, q, str(empty), "move")
        assert not ok and "Keine Videodateien" in messages[0]
        assert not s.query(History).count()
        s.rollback()


def test_completed_without_output_path_waits_instead_of_blocking(monkeypatch):
    with _session() as s:
        c = DownloadClient(name="SAB-Test", kind="sabnzbd", tv_category="tv", movie_category="movies")
        s.add(c)
        s.flush()
        q = QueueItem(download_client_id=c.id, download_id="nzo_wait", protocol="usenet", title="Warteshow.S01E01-GRP",
                      media_type="series", status="downloading")
        s.add(q)
        s.flush()

        class Fake:
            def items(self, cats):
                return [ClientItem(download_id="nzo_wait", title=q.title, category="tv", status="completed",
                                   size=10, size_left=0, progress=100.0, output_path=None)]

        monkeypatch.setattr(queue, "get_client", lambda cfg: Fake())
        monkeypatch.setattr(queue, "_import", lambda *a: (_ for _ in ()).throw(AssertionError("must not import")))
        queue.check_downloads(s)
        assert q.status == "downloading" and not q.messages
        s.rollback()


def test_failed_usenet_job_keeps_release_size(monkeypatch):
    """SABnzbd's history counts only what it fetched before aborting – that must not replace the release size."""
    with _session() as s:
        c = DownloadClient(name="SAB-Abbruch", kind="sabnzbd", tv_category="tv", movie_category="movies",
                           remove_failed=False)
        s.add(c)
        s.flush()
        q = QueueItem(download_client_id=c.id, download_id="nzo_abort", protocol="usenet", title="Abbruch.S01E01-GRP",
                      media_type="series", status="downloading", size=4 * 1024 ** 3, size_left=4 * 1024 ** 3,
                      progress=0.0)
        s.add(q)
        s.flush()

        class Fake:
            def items(self, cats):
                return [ClientItem(download_id="nzo_abort", title=q.title, category="tv", status="failed",
                                   size=21 * 1024 ** 2, size_left=0, progress=99.0,
                                   message="Abgebrochen, kann nicht fertiggestellt werden")]

        monkeypatch.setattr(queue, "get_client", lambda cfg: Fake())
        monkeypatch.setattr("app.core.scheduler.commands.enqueue", lambda *a, **k: None)
        queue.check_downloads(s)
        assert q.status == "failed"
        assert q.size == 4 * 1024 ** 3 and q.size_left == 4 * 1024 ** 3 and q.progress == 0.0
        assert "Abgebrochen" in q.messages[-1]
        s.rollback()


@pytest.mark.parametrize("tamper", [False, True])
def test_interrupted_import_links_only_the_moved_file(tmp_path, monkeypatch, tamper):
    empty = tmp_path / "safety-dl" / "Neustartshow.S01E02-GRP"
    empty.mkdir(parents=True)
    with _session() as s:
        se = _series(s, tmp_path / "safety", "Neustartshow")
        e2 = next(e for e in se.episodes if e.number == 2)
        q = QueueItem(download_client_id=1, download_id="x4", protocol="usenet", title="Neustartshow.S01E02.1080p.WEB-GRP",
                      media_type="series", series_id=se.id, episode_ids=[e2.id])
        s.add(q)
        s.commit()
        src = empty / (q.title + ".mkv")
        src.write_bytes(b"fresh")
        real = importer.transfer

        def crash(*args):
            real(*args)
            raise RuntimeError("restart")

        with monkeypatch.context() as patch:
            patch.setattr(importer, "transfer", crash)
            with pytest.raises(RuntimeError, match="restart"):
                importer.process_download(s, q, str(empty), "move")
        s.rollback()
        s.expire_all()
        moved = Path(q.import_state["pending"]["dest"])
        assert moved.is_file() and not src.exists()
        if tamper:
            ts = moved.stat().st_mtime_ns
            moved.write_bytes(b"other")
            os.utime(moved, ns=(ts, ts))
        ok, messages = importer.process_download(s, q, str(empty), "move")
        if tamper:
            assert not ok and not e2.file_id and not s.query(History).count()
            return
        assert ok and "Unterbrochener Import" in messages[0]
        assert e2.file is not None and e2.file.path == str(moved)
        assert e2.file.release_name == "Neustartshow.S01E02.1080p.WEB-GRP"
        h = s.query(History).filter(History.download_id == "x4").one()
        assert h.event == "imported" and h.data["recovered"]
        s.rollback()


def test_empty_download_without_file_in_library_stays_blocked(tmp_root):
    empty = tmp_root / "safety-dl" / "Nichtsshow.S01E01-GRP"
    empty.mkdir(parents=True)
    with _session() as s:
        se = _series(s, tmp_root / "safety", "Nichtsshow")
        q = QueueItem(download_client_id=1, download_id="x5", protocol="usenet", title="Nichtsshow.S01E01-GRP",
                      media_type="series", series_id=se.id, episode_ids=[se.episodes[0].id])
        s.add(q)
        s.flush()
        ok, messages = importer.process_download(s, q, str(empty), "move")
        assert not ok and messages == ["Keine Videodateien im Download gefunden"]
        s.rollback()


def test_import_replaces_untracked_copy_of_same_episode(tmp_root):
    """A file we don't track for the same episode must not stay next to the new one (Jellyfin shows both)."""
    dl = tmp_root / "safety-dl" / "Doppelshow.S01E01.2160p.WEB-NEW"
    dl.mkdir(parents=True)
    (dl / "Doppelshow.S01E01.2160p.WEB-NEW.mkv").write_bytes(b"\1" * 4096)
    with _session() as s:
        se = _series(s, tmp_root / "safety", "Doppelshow")
        season = tmp_root / "safety" / "Doppelshow" / "Season 01"
        season.mkdir(parents=True, exist_ok=True)
        orphan = season / "Doppelshow - S01E01 - Folge 1 [WEBDL-2160p]-old.mkv"
        orphan.write_bytes(b"\0" * 2048)
        other = season / "Doppelshow - S01E02 - Folge 2 [WEBDL-2160p]-old.mkv"  # a different episode stays
        other.write_bytes(b"\0" * 2048)
        e1 = next(e for e in se.episodes if e.number == 1)
        q = QueueItem(download_client_id=1, download_id="x6", protocol="usenet", title=dl.name,
                      media_type="series", series_id=se.id, episode_ids=[e1.id])
        s.add(q)
        s.flush()
        ok, _ = importer.process_download(s, q, str(dl), "move")
        assert ok
        assert not orphan.exists() and other.exists()
        assert os.path.exists(e1.file.path) and e1.file.path.endswith("-NEW.mkv")
        h = s.query(History).filter(History.download_id == "x6").one()
        assert h.event == "upgraded" and h.data["replaced_untracked"] == [str(orphan)]
        s.rollback()


@pytest.mark.parametrize("protocol", ["usenet", "torrent"])
def test_partial_pack_keeps_client_data_and_resumes_once(tmp_path, monkeypatch, protocol):
    dl = tmp_path / "Pack.S01.1080p.WEB"
    dl.mkdir()
    first = dl / "Pack.S01E01.mkv"
    first.write_bytes(b"one")
    extra = dl / "Pack.S01E03.mkv"
    extra.write_bytes(b"unrequested")
    removals = []
    with _session() as db:
        series = _series(db, tmp_path / "library", "Pack")
        client = DownloadClient(name="Test", kind="sabnzbd", remove_completed=True)
        db.add(client)
        db.flush()
        job = QueueItem(download_client_id=client.id, download_id="pack", protocol=protocol, title=dl.name,
                        media_type="series", series_id=series.id, episode_ids=[e.id for e in series.episodes[:2]])
        db.add(job)
        db.commit()
        ci = ClientItem("pack", dl.name, "tv", "completed", progress=100, output_path=str(dl), can_remove=True)
        fake = SimpleNamespace(items=lambda cats: [ci], remove=lambda key, delete_data: removals.append((key, delete_data)))
        monkeypatch.setattr(queue, "get_client", lambda c: fake)
        assert queue.check_downloads(db)["imported"] == 0
        db.commit()
        db.expire_all()
        assert job.status == "import_blocked" and not removals
        assert any("S01E02" in m for m in job.messages)
        assert extra.read_bytes() == b"unrequested" and not series.episodes[2].file_id
        saved = series.episodes[0].file_id
        assert saved and first.exists() == (protocol == "torrent")
        extra.rename(tmp_path / extra.name)
        job.status = "completed"
        assert not queue.check_downloads(db)["imported"] and not removals
        (dl / "Pack.S01E02.mkv").write_bytes(b"two")
        job.status = "completed"
        assert queue.check_downloads(db)["imported"] == 1
        db.commit()
        assert removals == [("pack", True)]
        assert series.episodes[0].file_id == saved and series.episodes[1].file_id
        assert db.query(History).filter_by(download_id="pack").count() == 2


@pytest.mark.parametrize("suffix", ["S01E02", "S01E01E02", "S01E01E09"])
def test_episode_must_match_entire_requested_set(tmp_path, suffix):
    dl = tmp_path / "Show.S01E01.1080p.WEB"
    dl.mkdir()
    src = dl / f"Show.{suffix}.mkv"
    src.write_bytes(b"video")
    with _session() as db:
        series = _series(db, tmp_path / "library", "Show")
        job = QueueItem(download_client_id=1, download_id="episode", protocol="usenet", title=dl.name,
                        media_type="series", series_id=series.id, episode_ids=[series.episodes[0].id])
        db.add(job)
        db.commit()
        assert not importer.process_download(db, job, str(dl), "move")[0]
        assert src.is_file() and not db.query(MediaFile).count() and not db.query(History).count()


@pytest.mark.parametrize("kind", ["movie", "series"])
@pytest.mark.parametrize("upgrade", ["same", "lower", "higher", "manual", "converted", "missing"])
def test_queue_rechecks_av1_before_overwriting(tmp_path, monkeypatch, kind, upgrade):
    resolution = {"lower": 720, "higher": 2160}.get(upgrade, 1080)
    name = "Test.S01E01" if kind == "series" else "Test.2020"
    dl = tmp_path / f"{name}.{resolution}p.WEB"
    dl.mkdir()
    src = dl / (dl.name + ".mkv")
    src.write_bytes(b"new")
    old = tmp_path / "library" / "Test" / "old.mkv"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"av1")
    if upgrade == "missing":
        old.unlink()

    def probe(path):
        if upgrade == "converted" and path == str(old):
            return {"video_codec": "AV1", "resolution": 1080}
        return None

    monkeypatch.setattr(importer.mediainfo, "probe", probe)
    with _session() as db:
        job = QueueItem(download_client_id=1, download_id="av1", protocol="usenet", title=dl.name,
                        media_type=kind, manual=upgrade == "manual")
        file = MediaFile(media_type=kind, path=str(old), size=3, quality="WEBDL-1080p", media_info={"codec": "AV1"})
        if upgrade == "converted":
            file.size, file.media_info = 100, {"codec": "HEVC"}
        if kind == "movie":
            target = Movie(title="Test", year=2020, quality_profile_id=1,
                           root_folder=str(old.parent.parent), path=str(old.parent))
            db.add(target)
            db.flush()
            job.movie_id = file.movie_id = target.id
        else:
            series = _series(db, old.parent.parent, "Test")
            target = series.episodes[0]
            job.series_id = file.series_id = series.id
            job.episode_ids = [target.id]
        target.file = file
        db.add_all([file, job])
        db.commit()
        ok, messages = importer.process_download(db, job, str(dl), "move")
        if upgrade in ("higher", "manual"):
            assert ok and not src.exists() and Path(target.file.path).read_bytes() == b"new"
        else:
            assert not ok and src.exists() and target.file_id == file.id
            if upgrade != "missing":
                assert old.read_bytes() == b"av1" and "AV1" in messages[0]
            assert not db.query(History).count()


def test_copy_does_not_replace_new_conversion(tmp_path, monkeypatch):
    src, dest = tmp_path / "source.mkv", tmp_path / "library.mkv"
    src.write_bytes(b"download")
    dest.write_bytes(b"old")
    copy = importer._copy

    def convert_during_copy(*args):
        copy(*args)
        dest.write_bytes(b"converted to AV1")

    monkeypatch.setattr(importer, "_copy", convert_during_copy)
    with pytest.raises(OSError, match="Zieldatei"):
        importer.transfer(str(src), str(dest), "copy", use_hardlinks=False)
    assert src.read_bytes() == b"download" and dest.read_bytes() == b"converted to AV1"


def test_conversion_at_different_path_survives_move_and_retry(tmp_path, monkeypatch):
    dl = tmp_path / "Show.S01E01.1080p.WEB"
    dl.mkdir()
    (dl / (dl.name + ".mkv")).write_bytes(b"download")
    old = tmp_path / "old.mkv"
    old.write_bytes(b"old")
    real = importer.transfer

    def convert_during_move(*args):
        result = real(*args)
        old.write_bytes(b"converted")
        return result

    with _session() as db:
        series = _series(db, tmp_path / "library", "Show")
        episode = series.episodes[0]
        episode.file = MediaFile(media_type="episode", series_id=series.id, path=str(old), size=3, quality="WEBDL-1080p")
        job = QueueItem(download_client_id=1, download_id="new", protocol="usenet", title=dl.name,
                        media_type="series", series_id=series.id, episode_ids=[episode.id])
        db.add(job)
        db.commit()
        monkeypatch.setattr(importer, "transfer", convert_during_move)
        assert not importer.process_download(db, job, str(dl), "move")[0]
        monkeypatch.setattr(importer.mediainfo, "probe", lambda path: (
            {"video_codec": "AV1", "resolution": 1080} if path == str(old) else None))
        ok, messages = importer.process_download(db, job, str(dl), "move")
        assert not ok and "AV1" in messages[0] and old.read_bytes() == b"converted"
        assert Path(job.import_state["pending"]["dest"]).read_bytes() == b"download"
        assert episode.file.path == str(old) and not db.query(History).count()


def test_untracked_av1_episode_is_not_recycled(tmp_path):
    dl = tmp_path / "Show.S01E01.1080p.WEB"
    dl.mkdir()
    src = dl / (dl.name + ".mkv")
    src.write_bytes(b"download")
    with _session() as db:
        series = _series(db, tmp_path / "library", "Show")
        episode = series.episodes[0]
        old = Path(series.path) / "Season 01" / "Show.S01E01.1080p.AV1.mkv"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"converted")
        job = QueueItem(download_client_id=1, download_id="new", protocol="usenet", title=dl.name,
                        media_type="series", series_id=series.id, episode_ids=[episode.id])
        db.add(job)
        db.commit()
        ok, messages = importer.process_download(db, job, str(dl), "move")
        assert not ok and "AV1" in messages[0] and not episode.file_id
        assert old.read_bytes() == b"converted" and src.exists()


def test_empty_movie_needs_this_jobs_receipt(tmp_path):
    dl = tmp_path / "Movie.2020.1080p.WEB"
    dl.mkdir()
    folder = tmp_path / "library"
    folder.mkdir()
    previous = folder / "Movie.2020.mkv"
    previous.write_bytes(b"old")
    with _session() as db:
        movie = Movie(title="Movie", year=2020, quality_profile_id=1, root_folder=str(tmp_path), path=str(folder))
        db.add(movie)
        db.flush()
        job = QueueItem(download_client_id=1, download_id="movie", protocol="usenet",
                        title=dl.name, media_type="movie", movie_id=movie.id)
        db.add(job)
        db.commit()
        assert not importer.process_download(db, job, str(dl), "move")[0]
        assert not movie.file_id and previous.exists() and not db.query(History).count()
        (dl / "Movie.2020.mkv").write_bytes(b"new")
        assert importer.process_download(db, job, str(dl), "move")[0]
        db.expire_all()
        assert importer.process_download(db, job, str(dl), "move")[0]
        other = QueueItem(download_client_id=1, download_id="other", protocol="usenet",
                          title=dl.name, media_type="movie", movie_id=movie.id)
        db.add(other)
        db.commit()
        assert not importer.process_download(db, other, str(dl), "move")[0]
        Path(movie.file.path).unlink()
        assert not importer.process_download(db, job, str(dl), "move")[0]
        assert db.query(History).count() == 1


@pytest.mark.parametrize("state", ["absent", "disabled", "offline", "ambiguous", "blackhole", "late"])
def test_submission_timeouts_reconcile_before_releasing_lock(monkeypatch, state):
    def items(categories):
        if state == "offline":
            raise ClientError("offline")
        if state == "ambiguous":
            return [ClientItem(key, "Film.mc-abc.nzb", None, "queued") for key in ("one", "two")]
        if state == "late":
            return [ClientItem("one", "Film.mc-abc.nzb", None, "queued")] if job.added < utcnow() - timedelta(days=1) else []
        return []

    monkeypatch.setattr(queue, "get_client", lambda c: SimpleNamespace(items=items))
    monkeypatch.setattr("app.core.scheduler.commands.enqueue", lambda *a, **k: pytest.fail("unexpected retry"))
    with _session() as db:
        client = DownloadClient(name="Test", kind="sabnzbd", enabled=state != "disabled", remove_failed=True)
        db.add(client)
        db.flush()
        job = QueueItem(download_client_id=client.id, download_id="pending:bh-abc" if state == "blackhole" else "pending:abc",
                        title="Film", protocol="usenet", media_type="movie", movie_id=1, status="submitting",
                        added=utcnow() - timedelta(minutes=3))
        db.add(job)
        db.commit()
        assert queue.check_downloads(db)["failed"] == 0 and job.status == "submitting"
        job.added = utcnow() - timedelta(minutes=16 if state != "late" else 10)
        db.commit()
        stats = queue.check_downloads(db)
        if state != "absent":
            assert job.status == "submitting" and not stats["failed"]
            job.added = utcnow() - timedelta(days=10)
            db.commit()
            stats = queue.check_downloads(db)
        if state == "late":
            assert job.status == "queued" and job.download_id == "one" and not stats["failed"]
        else:
            assert stats["failed"] == 1 and job.status == "failed" and job.finished and job.messages
            assert db.query(History).filter_by(event="failed").count() == 1
        assert not db.query(Blocklist).count()
