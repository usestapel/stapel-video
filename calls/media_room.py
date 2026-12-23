"""The media room of a finished call: deleted when the call ends.

Ending a call used to leave the room to the media server, and with it whoever
stayed connected. The deletion follows the committed end of the call and its
``call.ended`` frames, in a thread of its own: neither the end nor the request that
caused it waits for the media server. A failure is logged,
``Call.media_closed_at`` stays NULL and the call sweep asks again. Calls that the
sweep itself ends have their rooms deleted by it.

The row says which room is still there, so it outlives both parties' accounts and
goes once the deletion is confirmed (:func:`let_go`).

Deleting disconnects; it revokes no token, and a join re-creates the room. A
reported join into a finished call's room therefore deletes it once more.
Refusing the join beforehand is the media boundary's job
(:mod:`stapel_video.admission`).
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from functools import partial
from threading import BoundedSemaphore, Thread
from time import monotonic

from django.db import connections, transaction
from django.db.models import Q
from django.utils import timezone

from ..providers import VideoProvider, get_video_provider
from .models import PARTY_COLUMNS, TERMINAL_STATES, Call

logger = logging.getLogger(__name__)

#: Failed deletions after which one sweep gives up: the media server is down, and
#: rings are waiting to be expired.
SWEEP_FAILURES = 3
#: Rooms one sweep asks to be deleted at most, and the seconds after which it does
#: not begin with another.
SWEEP_ATTEMPTS = 50
SWEEP_SECONDS = 10
#: How long a room whose deletion failed is left alone: as long again as its call
#: has been over, within these bounds.
RETRY_AFTER = (timedelta(seconds=30), timedelta(minutes=10))

#: Deletions this process runs at once. One more is left to the sweep.
AT_ONCE = 4
_slots = BoundedSemaphore(AT_ONCE)
#: Calls neither party is left in.
_ABANDONED = Q(caller__isnull=True, callee__isnull=True)
_in_sweep: ContextVar = ContextVar("stapel_video_call_sweep", default=False)


def _delete_room_of(provider):
    """The provider's ``delete_room``, or None for one that does not have it."""
    if getattr(type(provider), "delete_room", None) in (None, VideoProvider.delete_room):
        return None
    return provider.delete_room


def let_go(calls) -> None:
    """Both parties are gone from these finished calls: empty the rows, and delete
    them once their media room is. *calls* must not select by what is emptied.

    What stays until then is the room's name, the state and the times. Where the
    provider cannot delete rooms there is nothing to wait for.
    """
    calls.update(
        thread_key="", scope_key="",
        **{name: None for party in PARTY_COLUMNS.items() for name in (party[0], *party[1])},
    )
    try:
        waits = _delete_room_of(get_video_provider()) is not None
    except Exception:  # an unusable provider confirms nothing
        waits = True
    if waits:
        calls.filter(media_closed_at__isnull=False).delete()
        for call in calls.filter(media_closed_at__isnull=True)[:AT_ONCE]:
            close_after_commit(call)
    else:
        calls.delete()


def close_after_commit(call: Call) -> None:
    """Delete this finished call's room once the transaction is committed, without
    making anybody wait for it."""
    if not _in_sweep.get():
        transaction.on_commit(partial(_close_in_background, call), robust=True)


@contextmanager
def left_to_the_sweep():
    """Calls that end in here have their rooms deleted by the sweep, whose
    number of attempts is limited."""
    token = _in_sweep.set(True)
    try:
        yield
    finally:
        _in_sweep.reset(token)


def _close_in_background(call: Call) -> None:
    if not _slots.acquire(blocking=False):
        logger.info("video: the media room %s is left to the call sweep", call.room_name)
        return
    slots = _slots

    def _work():
        try:
            close_media_room(call)
        except Exception:
            logger.exception("video: could not record the deletion of %s", call.room_name)
        finally:
            slots.release()

    try:
        _start(_work)
    except RuntimeError:  # no thread to be had
        slots.release()
        logger.warning("video: the media room %s is left to the call sweep", call.room_name)


def _start(work) -> None:
    def _run():
        try:
            work()
        finally:
            connections.close_all()  # this thread's own

    Thread(target=_run, name="stapel-video-media-room", daemon=True).start()


def close_media_room(call: Call) -> bool:
    """Delete the room of a finished call. Returns whether it is gone.

    Deleting twice is harmless: a room that does not exist counts as deleted. A
    result is recorded only if nobody was reported to have joined since the
    deletion began (:func:`close_if_rejoined`): that room is open again.
    """
    row = Call.objects.filter(pk=call.pk)
    media_retry_at = row.filter(media_closed_at__isnull=True).values_list(
        "media_retry_at", flat=True
    )[:1]
    if not media_retry_at:
        return True  # recorded by somebody else meanwhile
    unchanged = row.filter(
        media_closed_at__isnull=True, media_retry_at=media_retry_at[0]
    )
    provider = get_video_provider()
    delete_room = _delete_room_of(provider)
    if delete_room is None:
        logger.warning(
            "%s cannot delete a media room, so whoever is still connected to a "
            "finished call stays until they leave", type(provider).__name__,
        )
        return False
    try:
        delete_room(call.room_name)
    except Exception:
        logger.warning(
            "video: could not delete the media room %s; the call sweep retries",
            call.room_name, exc_info=True,
        )
        now = timezone.now()
        shortest, longest = RETRY_AFTER
        over_for = now - (call.ended_at or now)
        unchanged.update(
            media_retry_at=now + min(max(over_for, shortest), longest)
        )
        return False
    if unchanged.update(media_closed_at=timezone.now()):
        row.filter(_ABANDONED, media_closed_at__isnull=False).delete()
    return True


def close_if_rejoined(parsed: dict) -> None:
    """Delete a finished call's room again when somebody joined it.

    ``parsed`` is what ``VideoProvider.parse_webhook`` returned. Applies at every
    ``MEDIA_BOUNDARY``: nobody has business in the room of a call that is over.
    ``services.handle_webhook`` calls this for every event; a host that ends
    webhooks in its own view calls it there.
    """
    if parsed.get("event") != "participant_joined":
        return
    room_name = str((parsed.get("room") or {}).get("name") or "")
    call = Call.objects.filter(
        room_name=room_name, state__in=TERMINAL_STATES
    ).first() if room_name else None
    if call is None:
        return
    # Not closed any more, so that the sweep retries if the deletion fails now. The
    # new moment voids the result of a deletion that is still running.
    Call.objects.filter(pk=call.pk).update(
        media_closed_at=None, media_retry_at=timezone.now()
    )
    close_after_commit(call)


def sweep_media_rooms(now) -> int:
    """Delete the rooms that finished calls left behind. Returns how many.

    Looks back as far as a token for the longest call can reach, and at least a
    day; a call neither party is left in waits for as long as it takes. Bounded,
    because the next sweep waits for it: ``SWEEP_ATTEMPTS`` rooms, ``SWEEP_FAILURES``
    failures, ``SWEEP_SECONDS`` seconds. A room that failed is left alone for
    ``RETRY_AFTER``.
    """
    from ..conf import video_settings

    if _delete_room_of(get_video_provider()) is None:
        return 0
    reach = timedelta(seconds=(
        int(video_settings.CALL_MAX_DURATION_SECONDS or 7200)
        + int(video_settings.CALL_TOKEN_TTL_SECONDS or 3600)
    ))
    left_behind = Call.objects.filter(
        Q(started_at__gte=now - max(reach, timedelta(days=1))) | _ABANDONED,
        state__in=TERMINAL_STATES, media_closed_at__isnull=True,
    ).exclude(media_retry_at__gt=now).order_by("?")[:SWEEP_ATTEMPTS]
    deleted = failed = 0
    began = monotonic()
    for call in left_behind:
        if monotonic() - began >= SWEEP_SECONDS:
            break
        if close_media_room(call):
            deleted += 1
            continue
        failed += 1
        if failed == SWEEP_FAILURES:
            break
    return deleted


__all__ = [
    "close_after_commit",
    "close_if_rejoined",
    "close_media_room",
    "left_to_the_sweep",
    "let_go",
    "sweep_media_rooms",
]
