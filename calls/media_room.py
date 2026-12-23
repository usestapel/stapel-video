"""The media room of a finished call: deleted when the call ends.

Ending a call used to leave the room to the media server, and with it whoever
stayed connected. The deletion follows the committed end of the call and its
``call.ended`` frames and is never a condition of them: a failure is logged,
``Call.media_closed_at`` stays NULL and the call sweep asks again.

Deleting disconnects; it revokes no token, and a join re-creates the room. A
reported join into a finished call's room therefore deletes it once more.
Refusing the join beforehand is the media boundary's job
(:mod:`stapel_video.admission`).
"""
from __future__ import annotations

import logging
from datetime import timedelta
from functools import partial

from django.db import transaction
from django.utils import timezone

from ..providers import VideoProvider, get_video_provider
from .models import TERMINAL_STATES, Call

logger = logging.getLogger(__name__)

#: Failed deletions after which one sweep gives up: the media server is down, and
#: rings are waiting to be expired.
SWEEP_FAILURES = 3
#: Rooms one sweep deletes at most.
SWEEP_BATCH = 100


def _delete_room_of(provider):
    """The provider's ``delete_room``, or None for one that does not have it."""
    if getattr(type(provider), "delete_room", None) in (None, VideoProvider.delete_room):
        return None
    return provider.delete_room


def close_after_commit(call: Call) -> None:
    """Delete this finished call's room once the transaction is committed."""
    transaction.on_commit(partial(close_media_room, call), robust=True)


def close_media_room(call: Call) -> bool:
    """Delete the room of a finished call. Returns whether it is gone.

    Deleting twice is harmless: a room that does not exist counts as deleted.
    """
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
        return False
    Call.objects.filter(pk=call.pk, media_closed_at__isnull=True).update(
        media_closed_at=timezone.now()
    )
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
    # NULL again, so that the sweep retries if the deletion fails now.
    Call.objects.filter(pk=call.pk).update(media_closed_at=None)
    close_after_commit(call)


def sweep_media_rooms(now) -> int:
    """Delete the rooms that finished calls left behind. Returns how many.

    Looks back as far as a token for the longest call can reach, and at least a
    day. In random order, so that rooms which keep failing do not hide the rest.
    """
    from ..conf import video_settings

    if _delete_room_of(get_video_provider()) is None:
        return 0
    reach = timedelta(seconds=(
        int(video_settings.CALL_MAX_DURATION_SECONDS or 7200)
        + int(video_settings.CALL_TOKEN_TTL_SECONDS or 3600)
    ))
    left_behind = Call.objects.filter(
        state__in=TERMINAL_STATES, media_closed_at__isnull=True,
        started_at__gte=now - max(reach, timedelta(days=1)),
    ).order_by("?")[:SWEEP_BATCH]
    deleted = failed = 0
    for call in left_behind:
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
    "sweep_media_rooms",
]
