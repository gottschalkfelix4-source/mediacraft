"""Series are grabbed and imported from S01E01 on: a later season never becomes available first."""
from datetime import timedelta

from app.core import decision as dec
from app.core.parser import parse
from app.db import session_scope
from app.indexers.newznab import Release
from app.models import Episode, QualityProfile, QueueItem, Series, utcnow
from app.services import ordering


def _series(db, root, title):
    pid = db.query(QualityProfile).first().id
    se = Series(title=title, year=2020, quality_profile_id=pid, root_folder=str(root), path=str(root / title))
    for season in (0, 1, 2):
        for n in (1, 2):
            se.episodes.append(Episode(season=season, number=n, title=f"S{season}E{n}", monitored=True))
    db.add(se)
    db.flush()
    return se


def _ep(se, season, number):
    return next(e.id for e in se.episodes if e.season == season and e.number == number)


def _decision(se, title, eps):
    r = Release(guid=title, title=title, indexer_id=1, indexer="x", protocol="usenet", download_url="http://x")
    return dec.Decision(release=r, parsed=parse(title), episode_ids=eps, series_id=se.id)


def _queue(db, se, title, eps, status):
    q = QueueItem(download_client_id=1, download_id=title, protocol="usenet", title=title, media_type="series",
                  series_id=se.id, episode_ids=eps, status=status)
    db.add(q)
    db.flush()
    return q


def test_grabs_go_out_in_episode_order(tmp_root):
    with session_scope() as db:
        se = _series(db, tmp_root, "Ordershow")
        s2 = _decision(se, "Ordershow.S02.1080p", [_ep(se, 2, 1), _ep(se, 2, 2)])
        s1e2 = _decision(se, "Ordershow.S01E02.1080p", [_ep(se, 1, 2)])
        s1e1 = _decision(se, "Ordershow.S01E01.1080p", [_ep(se, 1, 1)])
        special = _decision(se, "Ordershow.S00E01.1080p", [_ep(se, 0, 1)])
        sent = []
        ordering.grab_in_order(db, [s2, special, s1e2, s1e1], lambda d, claimed: bool(set(d.episode_ids) & claimed),
                               lambda d: sent.append(d.release.title) or True)
        assert sent == ["Ordershow.S01E01.1080p", "Ordershow.S01E02.1080p", "Ordershow.S02.1080p",
                        "Ordershow.S00E01.1080p"]
        db.rollback()


def test_failed_grab_falls_back_to_next_best(tmp_root):
    with session_scope() as db:
        se = _series(db, tmp_root, "Fallbackshow")
        best = _decision(se, "Fallbackshow.S01E01.2160p", [_ep(se, 1, 1)])
        second = _decision(se, "Fallbackshow.S01E01.720p", [_ep(se, 1, 1)])
        sent = []

        def take(d):
            sent.append(d.release.title)
            return None if d is best else True

        ordering.grab_in_order(db, [best, second], lambda d, claimed: bool(set(d.episode_ids) & claimed), take)
        assert sent == ["Fallbackshow.S01E01.2160p", "Fallbackshow.S01E01.720p"]
        db.rollback()


def test_later_season_waits_for_earlier_download(tmp_root):
    with session_scope() as db:
        se = _series(db, tmp_root, "Waitshow")
        cfg = {"ordered_import": True, "ordered_import_max_wait_hours": 24}
        s1 = _queue(db, se, "Waitshow.S01", [_ep(se, 1, 1), _ep(se, 1, 2)], "downloading")
        s2 = _queue(db, se, "Waitshow.S02", [_ep(se, 2, 1), _ep(se, 2, 2)], "downloading")
        assert ordering.hold_import(db, s2, cfg)
        assert s2.held_since is not None and "Waitshow.S01" in s2.messages[0]
        assert not ordering.hold_import(db, s1, cfg)  # the earlier one is never held back

        # specials and other downloads that only bring later episodes don't block
        sp = _queue(db, se, "Waitshow.S00E01", [_ep(se, 0, 1)], "downloading")
        assert not ordering.hold_import(db, sp, cfg)

        # waited too long → import anyway
        s2.held_since = utcnow() - timedelta(hours=25)
        assert not ordering.hold_import(db, s2, cfg)

        # disabled → no waiting at all
        s2.held_since = None
        assert not ordering.hold_import(db, s2, {"ordered_import": False})

        # once season 1 is through, season 2 goes ahead
        s1.status = "imported"
        assert not ordering.hold_import(db, s2, cfg)
        assert s2.held_since is None
        db.rollback()


def test_upgrade_of_existing_episode_does_not_block(tmp_root):
    with session_scope() as db:
        se = _series(db, tmp_root, "Upgradeshow")
        from app.models import MediaFile

        f = MediaFile(media_type="episode", series_id=se.id, path=str(tmp_root / "Upgradeshow" / "e1.mkv"), size=1)
        db.add(f)
        db.flush()
        next(e for e in se.episodes if e.season == 1 and e.number == 1).file_id = f.id
        db.flush()
        _queue(db, se, "Upgradeshow.S01E01.2160p", [_ep(se, 1, 1)], "downloading")
        s1e2 = _queue(db, se, "Upgradeshow.S01E02", [_ep(se, 1, 2)], "completed")
        assert not ordering.hold_import(db, s1e2, {"ordered_import": True})
        db.rollback()


def test_queue_is_checked_earliest_first(tmp_root):
    with session_scope() as db:
        se = _series(db, tmp_root, "Sortshow")
        later = _queue(db, se, "Sortshow.S02E01", [_ep(se, 2, 1)], "downloading")
        earlier = _queue(db, se, "Sortshow.S01E02", [_ep(se, 1, 2)], "downloading")
        items = [later, earlier]
        items.sort(key=ordering.queue_order_key(db, items))
        assert items == [earlier, later]
        db.rollback()
