"""Series in episode order: grab S01E01 → end first, and import nothing ahead of an earlier episode.

Selection stays quality-driven (best release per episode); only the order in which the chosen releases go to
the download client and the order in which finished downloads are imported follow the episode numbering.
Specials (season 0) are left out of the ordering: they air between seasons and would block everything else.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Callable, Iterable, Optional

from sqlalchemy.orm import Session

from ..core import decision as dec
from ..models import Episode, QueueItem, utcnow

LAST = (10**6, 10**6)  # specials only / unknown episodes sort behind everything else

# queue states of a download that may still deliver its episodes
PENDING_STATES = ("submitting", "grabbed", "queued", "downloading", "paused", "warning", "completed", "importing")


def _numbers(db: Session, ids: Iterable[int]) -> dict[int, tuple[int, int]]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    rows = db.query(Episode.id, Episode.season, Episode.number).filter(Episode.id.in_(ids)).all()
    return {r.id: (r.season, r.number) for r in rows}


def _first(nums: dict[int, tuple[int, int]], ids: Iterable[int]) -> tuple[int, int]:
    keys = [nums[i] for i in ids if i in nums and nums[i][0] > 0]
    return min(keys) if keys else LAST


def order_decisions(db: Session, decisions: list[dec.Decision]) -> list[dec.Decision]:
    """Sort chosen releases by series, then by their first (non-special) episode."""
    nums = _numbers(db, (i for d in decisions for i in (d.episode_ids or [])))
    return sorted(decisions, key=lambda d: (d.series_id or 0, _first(nums, d.episode_ids or [])))


def grab_in_order(db: Session, ranked: list[dec.Decision], skip: Callable[[dec.Decision, set[int]], bool],
                  take: Callable[[dec.Decision], Optional[bool]]) -> None:
    """Pick releases best-first, then hand them over in episode order.

    ``skip(d, claimed)`` says whether ``d`` is not needed given the episodes already claimed; ``take(d)``
    grabs (or holds) it and returns ``None`` when that failed. Episodes of a failed release are picked again
    from the remaining candidates in another round, so a broken grab still falls back to the next best one.
    """
    tried: set[int] = set()
    claimed: set[int] = set()
    while True:
        picks: list[dec.Decision] = []
        planned = set(claimed)
        for d in ranked:
            if id(d) in tried or skip(d, planned):
                continue
            picks.append(d)
            planned |= set(d.episode_ids or [])
        if not picks:
            return
        failed = False
        for d in order_decisions(db, picks):
            tried.add(id(d))
            if take(d) is None:
                failed = True
            else:
                claimed |= set(d.episode_ids or [])
        if not failed:
            return


def import_blocker(db: Session, q: QueueItem) -> Optional[QueueItem]:
    """An unfinished download of the same series that still brings a missing episode before ``q``'s first one."""
    if q.media_type != "series" or not q.series_id or not q.episode_ids:
        return None
    db.flush()  # statuses set earlier in the same pass (e.g. "imported") have to count already
    others = db.query(QueueItem).filter(QueueItem.series_id == q.series_id, QueueItem.id != q.id,
                                        QueueItem.status.in_(PENDING_STATES)).all()
    if not others:
        return None
    nums = _numbers(db, list(q.episode_ids) + [i for o in others for i in (o.episode_ids or [])])
    first = _first(nums, q.episode_ids)
    if first == LAST:
        return None
    missing = {e.id for e in db.query(Episode.id).filter(Episode.series_id == q.series_id,
                                                          Episode.file_id.is_(None)).all()}
    blockers = []
    for o in others:
        earlier = [i for i in (o.episode_ids or []) if i in missing and i in nums and 0 < nums[i][0]
                   and nums[i] < first]
        if earlier:
            blockers.append((_first(nums, earlier), o.id, o))
    return min(blockers)[2] if blockers else None


def hold_import(db: Session, q: QueueItem, cfg: dict) -> bool:
    """True while ``q`` has to wait for an earlier episode (up to the configured maximum wait)."""
    if not cfg.get("ordered_import", True):
        return False
    blocker = import_blocker(db, q)
    if blocker is None:
        q.held_since = None
        return False
    now = utcnow()
    if q.held_since is None:
        q.held_since = now
    max_wait = float(cfg.get("ordered_import_max_wait_hours") or 0)
    if max_wait > 0 and now - q.held_since >= timedelta(hours=max_wait):
        return False
    q.status = "completed"
    q.messages = [f"Wartet auf frühere Folgen: {blocker.title}"]
    return True


def queue_order_key(db: Session, items: list[QueueItem]):
    """Key that checks earlier episodes of a series first, so one pass imports in order."""
    nums = _numbers(db, (i for q in items for i in (q.episode_ids or [])))
    return lambda q: (q.series_id or 0, _first(nums, q.episode_ids or []), q.id)
