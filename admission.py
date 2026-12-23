"""May this person open a media connection right now?

A media token stays good at the media server until it expires. Removing a
participant or deleting the room disconnects them and revokes nothing: the same
token is accepted again, and re-creates the room. So the decision has to be made
on every connection, from the rows, and this module makes it. It is asked from
two places, declared by the ``MEDIA_BOUNDARY`` axis:

- ``proxy``: the reverse proxy in front of the media server's signalling port
  asks :class:`~stapel_video.views.MediaAdmissionView` before it lets a
  connection through. This is a boundary, provided the port cannot be reached
  around the proxy.
- ``webhook``: a refused participant is removed once the media server reports
  the join (:func:`enforce_on_join`). A client that keeps rejoining gets moments
  of media each time. Also runs under ``proxy``, for a join that was let through
  just before the refusal was stored.

There are three verdicts. ``None``, "could not find out", is never turned into
one of the others: the proxy is answered 503, since a web client gives up on a
403, and the webhook line removes nobody.
"""
from __future__ import annotations

import logging
from urllib.parse import parse_qsl

from .providers import InvalidMediaToken, MediaGrant, get_video_provider
from .strict import discard

logger = logging.getLogger(__name__)

#: The values of ``STAPEL_VIDEO["MEDIA_BOUNDARY"]``.
MEDIA_BOUNDARIES = ("", "proxy", "webhook", "accepted_none")

#: The ``kind`` of a person's own connection. Every other kind (egress, ingress,
#: sip, agent) is a participant the media server or the host's backend put
#: there: it has no row, and nothing here judges it.
STANDARD = "standard"


# ── The default resolver ───────────────────────────────────────────────────


def admitted_by_rows(grant: MediaGrant) -> bool:
    """The default ``MEDIA_ADMISSION_RESOLVER``: this module's own calls and rooms.

    - A call: while it is live, the caller from the start and the callee once
      they accepted.
    - A room: whoever was admitted, including somebody who left. Leaving is
      stored per person, so one tab closing says nothing about the other, and a
      token exists only for a person who was let in. Waiting and denied people
      are refused.
    - A name that is neither is refused.
    """
    verdict = _call_verdict(grant)
    return _room_verdict(grant) if verdict is None else verdict


def _call_verdict(grant: MediaGrant) -> bool | None:
    """None when the room is not a call's."""
    from django.utils import timezone

    from .calls.models import LIVE_STATES, Call, CallState
    from .calls.services import ring_deadline

    call = Call.objects.filter(room_name=grant.room).first()
    if call is None:
        return None
    if call.state not in LIVE_STATES:
        return False
    ringing = call.state == CallState.RINGING
    if ringing and timezone.now() >= ring_deadline(call):
        return False
    entitled = {call.caller_id: True, call.callee_id: not ringing}
    return _all_entitled(grant, entitled)


def _room_verdict(grant: MediaGrant) -> bool:
    from .models import ParticipantStatus, Room, RoomParticipant

    room = Room.objects.filter(
        join_code=grant.room, provider_room_ref__in=("", grant.room)
    ).first() or Room.objects.filter(provider_room_ref=grant.room).first()
    if room is None:
        return False
    may_enter = (ParticipantStatus.ADMITTED, ParticipantStatus.LEFT)
    rows = RoomParticipant.objects.filter(room=room).values_list("user_id", "status")
    return _all_entitled(grant, {user_id: status in may_enter for user_id, status in rows})


def _all_entitled(grant: MediaGrant, entitled: dict) -> bool:
    """Every known person this grant may belong to is let in, and there is one.

    More than one only for a token that does not state its user, when one id
    begins with another; it is then refused unless both may enter.
    """
    verdicts = [yes for user_id, yes in entitled.items() if grant.belongs_to(user_id)]
    return bool(verdicts) and all(verdicts)


# ── Asking ─────────────────────────────────────────────────────────────────


def verdict_for(grant: MediaGrant) -> bool | None:
    """True, False, or None for "no verdict". Never raises.

    Only a literal ``True`` allows and only a literal ``False`` refuses. Any
    other answer of the resolver, and any exception, is no verdict.
    """
    from .conf import video_settings

    if grant.kind not in (STANDARD, None):
        return True
    try:
        answer = video_settings.MEDIA_ADMISSION_RESOLVER(grant)
    except Exception:
        logger.exception("video: MEDIA_ADMISSION_RESOLVER raised; no verdict")
        return None
    if answer is True or answer is False:
        return answer
    if answer is not None:
        logger.error(
            "video: MEDIA_ADMISSION_RESOLVER answered %s, not True, False or "
            "None; no verdict", type(answer).__name__,
        )
        discard(answer)
    return None


def verdict_for_request(uri: str | None, authorization: str | None) -> bool | None:
    """The verdict on a connection attempt a proxy describes.

    ``uri`` is the original request target with its query, ``authorization`` the
    original header. A token that is missing, ambiguous or not valid is a
    refusal. A missing ``uri`` is a broken proxy configuration, hence no verdict.
    """
    if uri is None:
        logger.error(
            "video: the media admission request has no X-Original-URI header; "
            "the proxy has to send it"
        )
        return None
    token = _token_from(uri, authorization or "")
    if token is None:
        return False
    try:
        grant = get_video_provider().read_token(token)
    except InvalidMediaToken as exc:
        logger.info("video: refused a media token: %s", exc)
        return False
    except Exception:
        logger.exception("video: could not read a media token; no verdict")
        return None
    return verdict_for(grant)


def _token_from(uri: str, authorization: str) -> str | None:
    """The one token this request carries, or None.

    The media server reads the header first and the query second. Whatever it
    could read differently from this function is refused: a repeated parameter,
    another spelling of its name, a header that is not one bearer token, or a
    header and a query that disagree.
    """
    found = set()
    if authorization.strip():
        scheme, _, value = authorization.strip().partition(" ")
        value = value.strip()
        if scheme.lower() != "bearer" or not value or " " in value:
            return None
        found.add(value)
    query = [
        (name, value)
        for name, value in parse_qsl(uri.partition("?")[2], keep_blank_values=True)
        if name.lower() == "access_token"
    ]
    if len(query) > 1 or any(name != "access_token" for name, _ in query):
        return None
    found.update(value for _, value in query)
    if len(found) != 1:
        return None
    return found.pop() or None


# ── The webhook line ───────────────────────────────────────────────────────


class RemovalFailed(RuntimeError):
    """A refused participant could not be removed; the event must come again."""


def enforce_on_join(parsed: dict) -> None:
    """Remove the participant of a ``participant_joined`` event if refused.

    ``parsed`` is what ``VideoProvider.parse_webhook`` returned. Does nothing
    unless ``MEDIA_BOUNDARY`` is ``webhook`` or ``proxy``. Only a refusal
    removes, and only a participant the provider reports as ``standard``.
    ``services.handle_webhook`` calls this for every event, whichever handlers
    are configured; a host that ends webhooks in its own view calls it there.

    Raises:
        RemovalFailed: the provider did not carry the removal out. Answered as a
            500, it makes the media server deliver the event again.
    """
    from .conf import video_settings

    boundary = video_settings.MEDIA_BOUNDARY
    if boundary not in ("proxy", "webhook"):
        return
    if parsed.get("event") != "participant_joined":
        return
    room = str((parsed.get("room") or {}).get("name") or "")
    participant = parsed.get("participant") or {}
    if not room or participant.get("kind") != STANDARD:
        return
    grant = MediaGrant(
        room=room,
        identity=participant["identity"],
        user_id=participant.get("stated_user_id"),
    )
    if verdict_for(grant) is not False:
        return
    if boundary == "proxy":
        logger.error(
            "video: a refused participant joined %s past the proxy check. Once "
            "is a race with the refusal; repeatedly, the media server's "
            "signalling port can be reached around the proxy", room,
        )
    try:
        # An identity matches its own connection, for a token with no user id.
        get_video_provider().remove_participant(room, grant.user_id or grant.identity)
    except Exception as exc:
        raise RemovalFailed(f"could not remove a refused participant: {exc}") from exc


__all__ = [
    "MEDIA_BOUNDARIES",
    "RemovalFailed",
    "admitted_by_rows",
    "enforce_on_join",
    "verdict_for",
    "verdict_for_request",
]
