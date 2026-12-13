from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import config
from app.db import SessionLocal, get_db
from app.main import app
from app.models import Episode, MediaFile, Movie, QualityProfile, Series, utcnow


@pytest.fixture
def library():
    with SessionLocal() as db:
        profile = db.query(QualityProfile).first()
        common = dict(quality_profile_id=profile.id, root_folder="/demo", path="/demo/demo")
        app.dependency_overrides[get_db] = lambda: db
        try:
            yield db, TestClient(app, headers={"X-Api-Key": config.API_KEY}), common
        finally:
            app.dependency_overrides.pop(get_db)
            db.rollback()


def test_directory_and_details(library):
    db, client, common = library
    movies = [Movie(title=f"WindowDemo {i:04}", year=2000 + i % 20, overview="x" * 800, **common)
              for i in range(1000)]
    movies[0].alt_titles = ["Übergröße 100%_"]
    movies[1].original_title = "Äpfel"
    movies[2].monitored = False
    db.add_all(movies)
    db.flush()
    path = "/api/v1/library/movies"
    directory = client.get(path, params={"search": "WindowDemo"}).json()
    assert len(directory) == 1000
    assert set(directory[0]) == {"id", "title", "year"}
    assert client.get(path, params={"search": "ÜBERGRÖSSE 100%_"}).json() == directory[:1]
    assert client.get(path, params={"search": "äpfel"}).json() == directory[1:2]
    missing = client.get(path, params={"search": "WindowDemo", "filter": "missing"}).json()
    assert len(missing) == 999 and directory[2] not in missing
    recent = client.get(path, params={"search": "WindowDemo", "sort": "year", "limit": 8}).json()
    assert len(recent) == 8 and all(m["year"] == 2019 and "images" in m for m in recent)
    ids = [m.id for m in reversed(movies[:48])]
    details = client.post(path + "/details", json=ids).json()
    assert [row["id"] for row in details] == ids
    assert client.post(path + "/details", json=list(range(101))).status_code == 422
    assert client.get(path, params={"filter": "invalid"}).status_code == 422


def test_series_directory_respects_air_dates_and_specials(library):
    db, client, common = library
    shows = [Series(title=f"WindowSeries {i}", **common) for i in range(4)]
    db.add_all(shows)
    db.flush()
    file = MediaFile(media_type="episode", series_id=shows[0].id, path="demo.mkv", size=123)
    db.add(file)
    db.flush()
    for i, show in enumerate(shows):
        db.add(Episode(series_id=show.id, season=0 if i == 3 else 1, number=1, monitored=True,
                       air_date_utc=utcnow() + timedelta(days=1 if i == 2 else -1),
                       file_id=file.id if i == 0 else None))
    db.flush()
    path = "/api/v1/library/series"
    for mode, expected in [("have", shows[0]), ("missing", shows[1])]:
        rows = client.get(path, params={"search": "WindowSeries", "filter": mode}).json()
        assert [row["id"] for row in rows] == [expected.id]
    data = client.post(path + "/details", json=[shows[0].id]).json()
    assert data[0]["stats"]["size_on_disk"] == 123
