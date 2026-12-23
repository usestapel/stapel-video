"""Do the media server's webhooks reach this deployment?

Presence, the end of a dropped call and the ``webhook`` media boundary all rest
on them, and when they stop nothing fails: the media server posts to an address
nobody reads, and calls go on. So the arrival itself is recorded, and a media
token that no webhook followed is a symptom, because connecting with one makes
the media server report within seconds.

The record is one row (:class:`~stapel_video.models.WebhookHealth`), not a cache
entry: every worker has to see it, and a per-process cache is a common default.
An accepted webhook costs one read by primary key, and a write only when it
answers a waiting grant or the row is a few seconds old. Anybody can post a
rejected one, so those are counted in memory and written at most once in ten seconds
and process: the first at once, those that follow when the ten seconds are over. What
a process had not written when it stopped is missing. Everything is written after the surrounding transaction commits,
and a failure is logged and never reaches the webhook or the join. A webhook
whose handler rolled its transaction back is therefore not counted as accepted.

A host that ends webhooks in its own view, or mints tokens from the provider
directly, calls :func:`record_accepted`, :func:`record_rejected` and
:func:`record_grant` itself.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from threading import Lock, Timer
from time import monotonic

from django.db import connections, transaction
from django.db.models import F
from django.utils import timezone

logger = logging.getLogger(__name__)

#: How stale a timestamp may get before the next event rewrites it.
_REFRESH = timedelta(seconds=5)

#: Seconds between two writes of this process about rejected webhooks.
_REJECTED_EVERY = 10
_rejected_lock = Lock()
#: Rejected and not written yet, when this process last tried to write, and whether
#: the next write is scheduled.
_rejected, _rejected_tried, _flush_due = 0, None, False

#: When this process last logged a silence (:func:`log_silence`).
_last_logged = None


@dataclass(frozen=True)
class Silence:
    """Webhooks that should have come and did not.

    Attributes:
        level: ``error`` where ``MEDIA_BOUNDARY`` is ``webhook``, else ``warning``.
        message: What is wrong, in one sentence an operator can act on.
    """

    level: str
    message: str


# ── Recording ──────────────────────────────────────────────────────────────


def _row():
    from .models import WebhookHealth

    return WebhookHealth.objects.get_or_create(pk=WebhookHealth.ROW)[0]


def _write(**values) -> None:
    from .models import WebhookHealth

    WebhookHealth.objects.filter(pk=WebhookHealth.ROW).update(**values)


def _after_commit(record) -> None:
    def _quietly():
        try:
            record()
        except Exception:
            logger.warning("video: webhook bookkeeping failed", exc_info=True)

    transaction.on_commit(_quietly)


def _stale(moment, now) -> bool:
    return moment is None or moment <= now - _REFRESH


def record_accepted() -> None:
    """A webhook arrived and its signature was good."""
    def _record():
        now, row = timezone.now(), _row()
        if row.waiting_since is not None or _stale(row.last_accepted_at, now):
            _write(last_accepted_at=now, waiting_since=None)

    _after_commit(_record)


def record_rejected() -> None:
    """A webhook arrived and was refused: a bad signature or a malformed body."""
    def _record():
        global _rejected, _flush_due

        with _rejected_lock:
            _rejected += 1
            since = _rejected_tried
            wait = 0 if since is None else since + _REJECTED_EVERY - monotonic()
            if wait > 0:
                if _flush_due:
                    return
                _flush_due = True
        if wait <= 0:
            _write_rejected()
            return
        try:
            _later(wait, _flush)
        except RuntimeError:  # no thread to be had; the next rejection writes
            _flush_due = False

    _after_commit(_record)


def _write_rejected() -> None:
    global _rejected, _rejected_tried

    with _rejected_lock:
        count, _rejected, _rejected_tried = _rejected, 0, monotonic()
    if not count:
        return
    try:
        _row()
        _write(
            last_rejected_at=timezone.now(),
            rejected_count=F("rejected_count") + count,
        )
    except Exception:
        with _rejected_lock:
            _rejected += count
        raise


def _flush() -> None:
    """Write what was rejected since the last write, when its time has come."""
    global _flush_due

    _flush_due = False
    try:
        _write_rejected()
    except Exception:
        logger.warning("video: webhook bookkeeping failed", exc_info=True)


def _later(seconds: float, work) -> None:
    def _run():
        try:
            work()
        finally:
            connections.close_all()  # this thread's own

    timer = Timer(seconds, _run)
    timer.daemon = True
    timer.start()


def _forget_rejections() -> None:
    global _rejected, _rejected_tried, _flush_due

    _rejected, _rejected_tried, _flush_due = 0, None, False


def record_grant() -> None:
    """A media token was handed out: a webhook is due once it is used."""
    def _record():
        now, row = timezone.now(), _row()
        if row.waiting_since is None:
            _write(last_grant_at=now, waiting_since=now)
        elif _stale(row.last_grant_at, now):
            _write(last_grant_at=now)

    _after_commit(_record)


# ── Judging ────────────────────────────────────────────────────────────────


def silence() -> Silence | None:
    """What is wrong with the webhook path, or None.

    Wrong is: a media token was handed out ``WEBHOOK_SILENCE_MINUTES`` ago, no
    webhook has been accepted since, and tokens handed out are still valid, so
    people may be connected. A long call in which nothing happens is not silence:
    its joins were reported. A token nobody ever used looks the same as a lost
    webhook until it expires.
    """
    from .conf import DEFAULTS, video_settings

    minutes = video_settings.WEBHOOK_SILENCE_MINUTES
    if minutes in (None, ""):
        minutes = DEFAULTS["WEBHOOK_SILENCE_MINUTES"]
    minutes = float(minutes)
    row = _row()
    if minutes <= 0 or row.waiting_since is None:
        return None
    now = timezone.now()
    lifetime = max(
        int(video_settings.JOIN_TOKEN_TTL_SECONDS or 3600),
        int(video_settings.CALL_TOKEN_TTL_SECONDS or 3600),
    )
    waited = now - row.waiting_since
    if waited < timedelta(minutes=minutes):
        return None
    if row.last_grant_at is None or row.last_grant_at < now - timedelta(seconds=lifetime):
        return None

    message = (
        f"no webhook from the media server was accepted for "
        f"{int(waited.total_seconds() // 60)} min while media tokens were being "
        f"handed out (last accepted: {_when(row.last_accepted_at)})."
    )
    if row.last_rejected_at and row.last_rejected_at >= row.waiting_since:
        message += (
            " Requests to the webhook address were rejected: either the media "
            "server signs with a different key than LIVEKIT_API_KEY / "
            "LIVEKIT_API_SECRET, or they are not from the media server and its own "
            "do not arrive."
        )
    else:
        message += (
            " No rejected one is on record since then, so probably nothing arrives: "
            "check the webhook address in the media server's configuration."
        )
    if video_settings.MEDIA_BOUNDARY == "webhook":
        return Silence("error", message + (
            " MEDIA_BOUNDARY is 'webhook', so removed participants are not kept out."
        ))
    return Silence("warning", message)


def _when(moment) -> str:
    return moment.isoformat(timespec="seconds") if moment else "never"


def probe() -> bool | None:
    """The health endpoint's ``video_webhooks`` check: False while silent.

    None when it cannot tell. Not critical: the process serves everything else.
    """
    try:
        return silence() is None
    except Exception:
        logger.warning("video: could not judge the webhook path", exc_info=True)
        return None


def log_silence() -> None:
    """Log a silence at its level, at most once per ten minutes and process."""
    global _last_logged

    now = timezone.now()
    if _last_logged and now - _last_logged < timedelta(minutes=10):
        return
    try:
        problem = silence()
    except Exception:
        logger.warning("video: could not judge the webhook path", exc_info=True)
        return
    if problem is not None:
        _last_logged = now
        logger.log(
            logging.ERROR if problem.level == "error" else logging.WARNING,
            "video: %s", problem.message,
        )


__all__ = [
    "Silence",
    "log_silence",
    "probe",
    "record_accepted",
    "record_grant",
    "record_rejected",
    "silence",
]
