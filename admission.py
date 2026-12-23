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
import time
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

#: Seconds during which this process does not repeat one of its log lines.
#: Anybody can call the endpoint, so nothing it logs may follow their pace.
_LOG_EVERY = 600
_logged: dict = {}


def _log(level: int, about: str, message: str, *args, **kwargs) -> None:
    """Log, unless this process said it *about* the same thing lately."""
    now = time.monotonic()
    if now - _logged.get(about, -_LOG_EVERY) < _LOG_EVERY:
        return
    if len(_logged) >= 1000:
        _logged.clear()
    _logged[about] = now
    logger.log(level, message, *args, **kwargs)


# ── The default resolver ───────────────────────────────────────────────────


def admitted_by_rows(grant: MediaGrant) -> bool | None:
    """The default ``MEDIA_ADMISSION_RESOLVER``: this module's own calls and rooms.

    - A call: while it is live, the caller from the start and the callee once
      they accepted.
    - A room: whoever was admitted, including somebody who left. Leaving is
      stored per person, so one tab closing says nothing about the other, and a
      token exists only for a person who was let in. Waiting and denied people
      are refused.
    - A name that is neither is refused. (The webhook line leaves such a room
      alone, see :func:`enforce_on_join`.)

    None when a token that does not state its user may belong to somebody who has
    no row here (:func:`_all_entitled`).
    """
    entitled = _entitled(grant.room)
    return False if entitled is None else _all_entitled(grant, entitled)


def _entitled(room_name: str) -> dict | None:
    """Everybody this module knows in that room, and whether they may enter.

    None when the name is neither a call's nor a room's.
    """
    in_call = _call_entitled(room_name)
    return _room_entitled(room_name) if in_call is None else in_call


def _call_entitled(room_name: str) -> dict | None:
    from django.utils import timezone

    from .calls.models import LIVE_STATES, Call, CallState
    from .calls.services import ring_deadline

    call = Call.objects.filter(room_name=room_name).first()
    if call is None:
        return None
    ringing = call.state == CallState.RINGING
    live = call.state in LIVE_STATES and not (
        ringing and timezone.now() >= ring_deadline(call)
    )
    entitled = {call.caller_id: live, call.callee_id: live and not ringing}
    entitled.pop(None, None)  # a party whose account is gone
    return entitled


def _room_entitled(room_name: str) -> dict | None:
    from .models import ParticipantStatus, Room, RoomParticipant

    room = Room.objects.filter(
        join_code=room_name, provider_room_ref__in=("", room_name)
    ).first() or Room.objects.filter(provider_room_ref=room_name).first()
    if room is None:
        return None
    may_enter = (ParticipantStatus.ADMITTED, ParticipantStatus.LEFT)
    rows = RoomParticipant.objects.filter(room=room).values_list("user_id", "status")
    return {user_id: status in may_enter for user_id, status in rows}


def _all_entitled(grant: MediaGrant, entitled: dict) -> bool | None:
    """Every known person this grant may belong to is let in, and there is one.

    More than one only for a token that does not state its user, when one id
    begins with another; it is then refused unless both may enter. And if such a
    token may just as well name a longer id that is not known here, the shorter
    one does not vouch for it: no verdict.
    """
    known = {str(user_id): yes for user_id, yes in entitled.items()
             if grant.belongs_to(user_id)}
    if not known or not all(known.values()):
        return False
    if grant.user_id is None and _may_name_somebody_else(grant.identity, known):
        return None
    return True


def _may_name_somebody_else(identity: str, known: dict) -> bool:
    """Could this ``{user_id}_{session}`` belong to an id longer than the known
    ones? Never where a user id cannot contain the separator (numbers, UUIDs)."""
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError

    longest = max(map(len, known))
    key = get_user_model()._meta.pk
    head = identity.rpartition("_")[0]
    while len(head) > longest:
        try:
            if str(key.to_python(head)) == head:
                return True
        except ValidationError:
            pass
        head = head.rpartition("_")[0]
    return False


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
        _log(
            logging.ERROR, "resolver raised",
            "video: MEDIA_ADMISSION_RESOLVER raised for %s; no verdict", grant.room,
            exc_info=True,
        )
        return None
    if answer is True or answer is False:
        return answer
    if answer is not None:
        _log(
            logging.ERROR, "resolver answered",
            "video: MEDIA_ADMISSION_RESOLVER answered %s, not True, False or "
            "None; no verdict", type(answer).__name__,
        )
        discard(answer)
    return None


def verdict_for_request(
    uri: str | None, authorization: str | None, own_authorization: str | None = None
) -> bool | None:
    """The verdict on a connection attempt a proxy describes.

    ``uri`` is the original request target with its query, ``authorization`` the
    original header, ``own_authorization`` the ``Authorization`` of the request
    the proxy itself sent. A token that is missing, ambiguous or not valid is a
    refusal. No verdict where the proxy is configured wrongly: it sent the header
    and no ``uri``, or a header it did not name as the original one, which the
    media server would read before the token judged here.

    Nothing logged here contains the token or the query.
    """
    if uri is None and not authorization:
        return False
    if uri is None:
        _log(
            logging.ERROR, "no uri",
            "video: the media admission request has no X-Original-URI header; "
            "the proxy has to send it"
        )
        return None
    if own_authorization and not authorization:
        _log(
            logging.ERROR, "no authorization",
            "video: the media admission request has an Authorization header and no "
            "X-Original-Authorization; the proxy has to send that one"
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
    except Exception as exc:
        # No traceback: its frames hold the token, and so may the message.
        _log(
            logging.ERROR, "unreadable",
            "video: could not read a media token; no verdict: %s: %s",
            type(exc).__name__, str(exc).replace(token, "[token]"),
        )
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


def _not_ours(room: str) -> bool:
    """Did the default resolver refuse a room only because it does not know it?"""
    from .conf import video_settings

    if video_settings.MEDIA_ADMISSION_RESOLVER is not admitted_by_rows:
        return False
    try:
        if _entitled(room) is not None:
            return False
    except Exception:
        _log(logging.ERROR, "lookup", "video: could not look %s up; nobody is removed",
             room, exc_info=True)
        return True
    _log(
        logging.WARNING, f"unknown {room}",
        "video: somebody joined %s, which is no room or call of stapel_video; they "
        "are left alone. A host with its own rooms sets MEDIA_ADMISSION_RESOLVER", room,
    )
    return True


class RemovalFailed(RuntimeError):
    """A refused participant could not be removed; the event must come again."""


def enforce_on_join(parsed: dict) -> None:
    """Remove the participant of a ``participant_joined`` event if refused.

    ``parsed`` is what ``VideoProvider.parse_webhook`` returned. Does nothing
    unless ``MEDIA_BOUNDARY`` is ``webhook`` or ``proxy``. Only a refusal
    removes, and only a participant the provider reports as ``standard``. With the
    default resolver a room this module does not know is left alone: it may be the
    host's own. A resolver of the host's is taken at its word.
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
    if verdict_for(grant) is not False or _not_ours(room):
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
