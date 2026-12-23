"""The reconciler — what happens to a call nobody reports on.

Five failures, one loop, and each of them is silent without it:

* **A ring nobody answers.** Somebody has to decide the 45 seconds are up.
  Reading a ringing call already transitions it (``services._expire_if_overdue``),
  so the ANSWER is right without this — but nothing rings the caller's «missed»
  push or writes the thread line if neither party ever asks again, which is
  precisely the case where they both walked away.
* **A call whose end was never reported.** Webhook delivery is at-least-once,
  which is a promise about duplicates and not about losses. A dropped
  ``participant_left`` with no ``room_finished`` behind it leaves a call
  ``accepted`` forever: metered, blocking both parties from calling anybody
  else, and showing an in-call panel that will not close.
* **A party who left and did not come back.** With a
  ``CALL_RECONNECT_GRACE_SECONDS`` above 0 a ``participant_left`` opens the
  call's reconnect window instead of ending it, because a page reload sends
  the same event. This loop closes the window: both parties there again clears
  it, still short once it has passed ends the call as of the departure.
* **A call nobody hangs up.** Two phones face down on two tables. The media
  server's own empty timeout never fires, because the room is not empty.
* **A finished call whose media room is still there.** Deleting it failed when
  the call ended (:mod:`stapel_video.calls.media_room`).

It also logs when the media server's webhooks have stopped arriving
(:mod:`stapel_video.webhook_health`).

The reconcile arm reads the provider's live roster — the same
``list_participants`` the presence sweeper uses, and on the same seam, so a
provider that cannot be polled says so once rather than having every repair
loop discover it separately.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone

from ..providers import VideoProviderError, get_video_provider
from ..providers.base import is_person
from ..webhook_health import log_silence
from .media_room import left_to_the_sweep, sweep_media_rooms
from .models import Call, CallEndReason, CallState
from .services import (
    _close_departed,
    close_from_room,
    expire_call,
    reconnect_grace_seconds,
)

logger = logging.getLogger(__name__)


@left_to_the_sweep()
def sweep_calls(*, now=None) -> dict:
    """One pass. Returns ``{"expired", "reconciled", "capped", "checked",
    "rooms_deleted"}``.

    Counters, not a boolean, because this is the loop an operator reads to
    tell "nothing needed doing" from "nothing is running": a sweeper that has
    reconciled nothing in a week is either a healthy webhook path or a dead
    beat entry, and only the ``checked`` count distinguishes them.

    The rooms of the calls it ends are deleted last, with those left from
    before, so a media server that is down delays no ring.
    """
    now = now or timezone.now()
    from ..conf import video_settings

    ring_timeout = int(video_settings.CALL_RING_TIMEOUT_SECONDS or 45)
    max_duration = int(video_settings.CALL_MAX_DURATION_SECONDS or 7200)

    expired = 0
    for call in Call.objects.filter(
        state=CallState.RINGING, started_at__lte=now - timedelta(seconds=ring_timeout)
    ).iterator():
        if expire_call(call):
            expired += 1

    capped = 0
    accepted = list(
        Call.objects.filter(state=CallState.ACCEPTED).order_by("started_at")
    )
    for call in accepted:
        anchor = call.answered_at or call.started_at
        if anchor and anchor <= now - timedelta(seconds=max_duration):
            if close_from_room(
                call.room_name, at=now, reason=CallEndReason.MAX_DURATION
            ):
                capped += 1

    # Only calls that have had TIME to connect are reconcilable. An accepted
    # call is a promise about two browsers that have not dialled yet: the
    # token was handed over milliseconds ago, the media room is still empty,
    # and a roster read at that moment says "fewer than two" about a call that
    # is starting perfectly normally. Without this window the sweeper would
    # kill every call within one interval of it being answered — a defect that
    # would present as "calls hang up by themselves", with a healthy webhook
    # path and a green everything.
    grace = timedelta(seconds=int(video_settings.CALL_CONNECT_GRACE_SECONDS or 30))
    reconciled, checked = _reconcile(
        [
            call
            for call in accepted
            if call.state == CallState.ACCEPTED
            and call.answered_at
            and call.answered_at <= now - grace
        ],
        now,
    )

    result = {
        "expired": expired,
        "capped": capped,
        "reconciled": reconciled,
        "checked": checked,
        "rooms_deleted": sweep_media_rooms(now),
    }
    log_silence()
    if expired or capped or reconciled or result["rooms_deleted"]:
        logger.info("video call sweep: %s", result)
    return result


def _reconcile(calls: list, now, *, grace: int | None = None) -> tuple[int, int]:
    """Close accepted calls the media server says are not happening.

    Returns ``(closed, rosters read)``. See :func:`_judge` for the rule;
    ``grace`` replaces ``CALL_RECONNECT_GRACE_SECONDS`` in it.

    A provider that cannot be polled is reported ONCE per pass, not per call:
    the sweeper's job is repair, and a log line per open call per interval is
    how an operator learns to filter out the message that mattered.
    """
    if not calls:
        return 0, 0
    if grace is None:
        grace = reconnect_grace_seconds()
    provider = get_video_provider()
    reconciled = 0
    checked = 0
    pollable = True
    for call in calls:
        # The pass may be minutes long: judge the row as it is now, and read it
        # before the roster so that a departure is never newer than the roster.
        call = Call.objects.filter(pk=call.pk, state=CallState.ACCEPTED).first()
        if call is None:
            continue
        if pollable:
            try:
                live = _people(provider, call)
            except NotImplementedError:
                logger.warning(
                    "%s cannot list participants, so an accepted call can only "
                    "be closed by a webhook or a hangup on this deployment",
                    type(provider).__name__,
                )
                pollable = False
            except VideoProviderError:
                # One unreachable room must not strand the rest of the pass:
                # the next interval asks again, and the cost of waiting is one
                # more sweep of over-count rather than a dropped repair loop.
                logger.warning(
                    "video call sweep: could not read the roster of %s",
                    call.room_name,
                    exc_info=True,
                )
                continue
            else:
                checked += 1
        if not pollable:
            if call.peer_left_at is None:
                continue
            live = _parties_by_presence(call)
        if _judge(call, live, now, grace):
            reconciled += 1
    return reconciled, checked


def _people(provider, call: Call) -> int | None:
    """Different people in the call's room; None when there is no room.

    People, not connections: somebody connected from two devices, or with a
    recorder, is still on their own.
    """
    live = provider.list_participants(call.room_name)
    if live is None:
        return None
    return len({p.get("user_id") or p.get("identity") for p in live if is_person(p)})


def _parties_by_presence(call: Call) -> int:
    """People in the room by the presence meter's open spans (read only).

    The stand-in for a roster on a provider that has none: a departure closes
    a span and a return opens a new one.
    """
    from ..models import ParticipantSpan

    return (
        ParticipantSpan.objects.filter(
            room_key=call.room_name, left_at__isnull=True
        )
        .values("user_id")
        .distinct()
        .count()
    )


def _judge(call: Call, live: int | None, now, grace: int) -> bool:
    """One roster against one call. Returns whether it ended the call.

    * Two people: the call is happening; an open window is cleared.
    * Fewer than two, with a window open: over once the grace has passed.
      Fewer than two, not zero: a 1:1 call with one person left in it is over,
      and waiting for the last one to disconnect would meter somebody sitting
      alone in a room.
    * No room at all and nobody reported leaving: over now. The media server
      keeps an empty room for its own timeout, so that wait has happened.
    * One party missing and nobody reported it: over now without a grace; with
      one, the window opens here.

    Every write is conditional on the window *call* was read with, so an event
    that landed since then voids the judgement and the next pass makes a new one.
    """
    if live is not None and live >= 2:
        _clear_window(call)
        return False
    if call.peer_left_at is None:
        if live is None or grace == 0:
            return _close_departed(call, at=now, reason=CallEndReason.RECONCILED)
        Call.objects.filter(pk=call.pk, peer_left_at__isnull=True).update(
            peer_left_at=now, peer_left_reason=CallEndReason.RECONCILED
        )
        return False
    if call.peer_left_at > now - timedelta(seconds=grace):
        return False
    return _close_departed(
        call,
        at=call.peer_left_at,
        reason=call.peer_left_reason or CallEndReason.RECONCILED,
    )


def _clear_window(call: Call) -> None:
    if call.peer_left_at is not None:
        Call.objects.filter(pk=call.pk, peer_left_at=call.peer_left_at).update(
            peer_left_at=None, peer_left_reason=None
        )


def clear_if_returned(call: Call) -> None:
    """Close the reconnect window of a call both parties are in again.

    Only ever clears. A roster that is still short, or cannot be read, leaves
    the window to run its course.
    """
    try:
        live = _people(get_video_provider(), call)
    except NotImplementedError:
        live = _parties_by_presence(call)
    except VideoProviderError:
        return
    if live is not None and live >= 2:
        _clear_window(call)


def settle_departure(call: Call, *, now=None, waited: bool = False) -> bool:
    """Close one call whose reconnect window is over. Returns whether it did.

    The same decision the sweep makes, for a reader that got there first. Asks
    the provider only once the window (and the connect grace) has passed, so
    an ordinary read costs no round trip. ``waited`` takes the window as
    passed, for a party who is no longer waiting; the roster still decides.
    """
    from ..conf import video_settings

    now = now or timezone.now()
    if call.state != CallState.ACCEPTED or call.peer_left_at is None:
        return False
    if waited:
        closed, _checked = _reconcile([call], now, grace=0)
        return bool(closed)
    connect = timedelta(seconds=int(video_settings.CALL_CONNECT_GRACE_SECONDS or 30))
    if call.answered_at and call.answered_at > now - connect:
        return False
    if call.peer_left_at > now - timedelta(seconds=reconnect_grace_seconds()):
        return False
    closed, _checked = _reconcile([call], now)
    return bool(closed)


__all__ = ["clear_if_returned", "settle_departure", "sweep_calls"]
