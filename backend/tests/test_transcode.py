from datetime import timedelta
import shutil
import subprocess

import pytest

from app.core import decision as dec
from app.core.parser import parse
from app.db import SessionLocal
from app.indexers.newznab import Release
from app.models import Episode, MediaFile, Movie, QualityProfile, Series, utcnow
from app.services import grab, maintenance


def _setup(db, folder, series=False):
    profile = db.query(QualityProfile).filter_by(name="HD-1080p").one()
    obj = (Series if series else Movie)(title="Demo", quality_profile_id=profile.id,
                                        root_folder=str(folder), path=str(folder))
    db.add(obj)
    db.flush()
    path = folder / ("Demo.S01E01.mkv" if series else "Demo.mkv")
    path.write_bytes(b"before" * 100)
    f = MediaFile(media_type="episode" if series else "movie", path=str(path), size=600,
                  quality="WEBDL-1080p", format_score=55, proper=1, languages=["german"],
                  media_info={"codec": "x264", "probed": True})
    if series:
        f.series_id = obj.id
        obj.episodes.append(Episode(season=1, number=1, file=f))
    else:
        f.movie_id = obj.id
        obj.file = f
    db.flush()
    return obj, f, path, profile


def _decision(movie_id=None):
    title = "Demo.1080p.BluRay.x264"
    return dec.Decision(Release("1", title, 0, "test", "usenet", "url"), parse(title),
                        movie_id=movie_id, quality="Bluray-1080p", quality_rank=99)


@pytest.mark.parametrize("series", [True, False])
def test_renamed_av1_keeps_original_ranking(tmp_path, series):
    with SessionLocal() as db:
        obj, f, path, profile = _setup(db, tmp_path, series)
        fid = f.id
        path.unlink()
        scan = maintenance.scan_series if series else maintenance.scan_movie
        assert scan(db, obj)["unlinked"] == 0
        assert f.media_info["missing_since"] and dec.cutoff_met(profile, f)
        new = path.with_suffix(".AV1.mp4")
        new.write_bytes(b"after")
        scan(db, obj)
        db.flush()
        db.expire_all()
        assert (obj.episodes[0].file_id if series else obj.file_id) == fid
        assert f.path == str(new) and f.size == 5 and not f.media_info.get("missing_since")
        assert (f.quality, f.format_score, f.proper, f.languages) == ("WEBDL-1080p", 55, 1, ["german"])
        d = _decision()
        dec._upgrade_check(dec.Context(db), d, profile, f, "Demo")
        assert not d.approved and "AV1" in d.rejections[0]
        profile.cutoff = "Bluray-2160p"
        d = _decision()
        d.quality = "Bluray-2160p"
        dec._upgrade_check(dec.Context(db), d, profile, f, "Demo")
        assert d.approved


def test_missing_grace_expires(tmp_path):
    with SessionLocal() as db:
        movie, f, path, profile = _setup(db, tmp_path)
        path.unlink()
        maintenance.scan_movie(db, movie)
        f.media_info = {"missing_since": (utcnow() - timedelta(hours=13)).isoformat()}
        assert maintenance.scan_movie(db, movie)["unlinked"] == 1
        assert not movie.file_id


def test_same_name_and_pre_scan_guard(tmp_path, monkeypatch):
    with SessionLocal() as db:
        movie, f, path, profile = _setup(db, tmp_path)
        path.write_bytes(b"new")
        with pytest.raises(grab.GrabError, match="Dateiscan"):
            grab.grab_decision(db, _decision(movie.id))
        monkeypatch.setattr("app.core.mediainfo.probe", lambda path: {
            "video_codec": "AV1", "resolution": 1080, "audio_tracks": [], "audio_languages": [], "hdr": []})
        maintenance.scan_movie(db, movie)
        assert f.size == 3 and dec.av1_resolution(f) == 1080 and dec.cutoff_met(profile, f)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg unavailable")
def test_real_av1_without_filename_hint(tmp_path):
    if "libaom-av1" not in subprocess.check_output(["ffmpeg", "-v", "error", "-encoders"], text=True):
        pytest.skip("No AV1 encoder")
    with SessionLocal() as db:
        movie, f, path, profile = _setup(db, tmp_path)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=size=1280x720:rate=1",
                        "-frames:v", "1", "-c:v", "libaom-av1", "-cpu-used", "8", str(path)], check=True)
        maintenance.scan_movie(db, movie)
        assert dec.av1_resolution(f) == 720 and f.size == path.stat().st_size
