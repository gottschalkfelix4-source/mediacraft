from datetime import timedelta

from app.api.routes.stats import activity
from app.core.decision import Decision, explain_ranking, rank
from app.core.parser import parse
from app.db import SessionLocal
from app.indexers.newznab import Release
from app.models import History, MediaFile, Movie, QualityProfile, Setting, utcnow
from app.services import importer, maintenance


def test_preview_is_read_only_and_matches_import(tmp_path):
    with SessionLocal() as db:
        movie = Movie(title="Preview", year=2024, path=str(tmp_path / "dest"), root_folder=str(tmp_path),
                      quality_profile_id=db.query(QualityProfile).first().id)
        db.add(movie)
        db.commit()  # simulate a previously saved title across failed import requests
        src = tmp_path / "Preview.2024.1080p.mkv"
        src.write_bytes(b"demo")
        item = {"path": str(src), "movie_id": movie.id, "quality": "Bluray-1080p"}
        row, = importer.manual_preview(db, [item])
        assert not row.get("error") and row["size"] == 4 and row["quality"] == item["quality"]
        assert not (tmp_path / "dest").exists()
        assert all(r["error"] for r in importer.manual_preview(db, [item, item]))
        item["expected_destination"] = row["destination"]
        item["expected_exists"] = False
        item["expected_version"] = row["version"]
        src.write_bytes(b"changed")
        assert "geändert" in importer.manual_import(db, [item])[0]["error"]
        assert not (tmp_path / "dest").exists()
        src.write_bytes(b"demo")
        item["expected_version"] = importer.manual_preview(db, [item])[0]["version"]
        assert importer.manual_import(db, [item])[0]["ok"]
        db.refresh(movie)
        assert movie.file.path == row["destination"]
        assert src.read_bytes() == b"demo"
        file = movie.file
        db.delete(movie)
        db.flush()
        db.delete(file)
        db.query(History).filter_by(movie_id=movie.id).delete()
        db.commit()


def test_preview_refuses_unrelated_target(tmp_path):
    from pathlib import Path

    with SessionLocal() as db:
        movie = Movie(title="Preview", year=2024, path=str(tmp_path), root_folder=str(tmp_path),
                      quality_profile_id=db.query(QualityProfile).first().id)
        db.add(movie)
        db.flush()
        src = tmp_path / "input.mkv"
        src.write_bytes(b"demo")
        item = {"path": str(src), "movie_id": movie.id}
        row, = importer.manual_preview(db, [item])
        dest = Path(row["destination"])
        dest.write_bytes(b"other")
        assert importer.manual_preview(db, [item])[0]["error"]
        assert not importer.manual_import(db, [item])[0]["ok"]
        assert dest.read_bytes() == b"other"


def test_activity_and_daily_sample():
    with SessionLocal() as db:
        before = activity(db)
        yesterday = (utcnow() - timedelta(days=1)).date().isoformat()
        db.merge(Setting(key="_library_size_daily", value={yesterday: 10}))
        db.add(MediaFile(media_type="movie", path="demo", size=456))
        for event in ("grabbed", "imported", "upgraded", "failed"):
            db.add(History(event=event, media_type="movie"))
        db.flush()
        maintenance.record_library_size(db)
        db.flush()
        after = activity(db)
        assert len(after["weeks"]) == 12
        for key in ("grabs", "imports", "upgrades", "failed"):
            assert after["weeks"][-1][key] == before["weeks"][-1][key] + 1
        assert after["sizes"][0]["bytes"] == 10
        assert after["sizes"][-1]["bytes"] == before["sizes"][-1]["bytes"] + 456


def test_ranking_explains_decisive_criterion():
    release = Release("1", "Test", 1, "idx", "usenet", "url")
    a = Decision(release, parse("Test"), quality_rank=2, format_score=1)
    b = Decision(release, parse("Test"), quality_rank=1, format_score=500)
    rows = explain_ranking(rank([b, a]))
    assert "Qualitätsrang" in rows[0]["ranking"]
    b.quality_rank = 2
    assert "Custom Formats" in explain_ranking(rank([a, b]))[0]["ranking"]
    b.reject("gesperrt")
    assert "Einziger" in explain_ranking(rank([a, b], approved_only=False))[0]["ranking"]
