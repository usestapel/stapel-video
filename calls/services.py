"""The call lifecycle — every transition, and nobody else's business.

Thin, testable functions the views call. Three rules hold everywhere in here:

1. **Every terminal transition is a conditional UPDATE** filtered on the state
   it is leaving, and returns whether IT was the one that moved the row. A
   call has several independent witnesses of its end — the person who pressed
   the button, a ``participant_left`` webhook, a ``room_finished`` webhook,
   the reconciler — and they arrive out of order and more than once. First one
   wins outright; the rest are no-ops. A ``save()`` would let the last writer
   restate the duration.
2. **Frames and pushes go out only when the row moved.** They hang off the
   return value of that UPDATE, not off the intent to write, so an
   at-least-once redelivery does not ring anybody twice.
3. **A courtesy never breaks a transition.** The signal, the push and the
   chat line are all wrapped: the call has already ended and the row is the
   truth. The reverse — a hangup that 500s because a chat service is down —
   would be the library deciding that its own bookkeeping outranks the user's
   button.
4. **A repeated request is answered, not refused.** Decline, hangup, an accept
   that names its device and a keyed create return the state the first attempt
   reached, without a second frame, push or thread line.
"""
from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import DateTimeField, Q, Value
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from ..providers import VideoProviderError, get_video_provider
from ..scope import resolve_scope_key
from ..strict import allows
from ..webhook_health import record_grant
from .models import (
    LIVE_STATES,
    Call,
    CallEndReason,
    CallMedia,
    CallState,
    room_name_for,
)
from .realtime import (
    SIGNAL_ACCEPTED,
    SIGNAL_DECLINED,
    SIGNAL_ENDED,
    SIGNAL_INCOMING,
    notify_user,
)

logger = logging.getLogger(__name__)


class CallBusy(Exception):
    """One of the two parties is already on a call."""


class CallKeyReused(Exception):
    """A ``client_call_id`` came back with a request for a different call."""


class CallNotAllowed(Exception):
    """The ``CALL_AUTHORIZER`` refused this pair for this thread."""


class InvalidCallee(Exception):
    """No such person, or the caller rang themselves."""


class CallProviderUnavailable(Exception):
    """The video backend could not give us a room or a grant."""


class InvalidCallState(Exception):
    """The call is not in a state this action can be taken from."""

    def __init__(self, state):
        self.state = state
        super().__init__(f"call is {state}")


class CallHeldElsewhere(InvalidCallState):
    """The call is live, on another ``client_session_id`` of the same person."""


class CallNotAccepted(InvalidCallState):
    """The callee asked to join a call they have not accepted yet."""


# ── Reads ──────────────────────────────────────────────────────────────────


def get_call(call_id, user) -> Call | None:
    """One call, only for its two parties.

    A stranger gets ``None``, which the view turns into 404 — the same answer
    a call that does not exist gets. A 403 would confirm that a guessed id is
    real, and a call id names two people and a conversation.

    Reading a ringing call whose deadline has passed transitions it first, so
    the answer is never a call that is over pretending to still be ringing.
    That is what makes correctness independent of the sweeper running.
    """
    call = Call.objects.filter(pk=call_id).first()
    if call is None or not call.involves(user.pk):
        return None
    return _settle_on_read(call)


def active_call_for(user) -> Call | None:
    """This person's live call, if any — what a client re-reads on reconnect.

    The socket is best-effort, so a dropped ``call.incoming`` would otherwise
    leave a real call that never rang, and a dropped ``call.ended`` a ring
    that never stops. This read is the repair for both, which is why the
    front is required to call it on mount and on every reconnect (SPEC §7.1).
    """
    call = (
        Call.objects.filter(Q(caller=user) | Q(callee=user), state__in=LIVE_STATES)
        .order_by("-started_at")
        .first()
    )
    if call is None:
        return None
    call = _settle_on_read(call)
    return call if call.is_live else None


# ── Create ─────────────────────────────────────────────────────────────────


def create_call(
    caller,
    *,
    callee_id,
    request,
    thread_key: str = "",
    media: str = CallMedia.VIDEO,
    client_session_id: str | None = None,
    client_call_id: str | None = None,
) -> tuple[Call, str, str]:
    """Ring somebody. Returns ``(call, token, url)`` for the CALLER.

    ``client_call_id`` makes the ring idempotent: a client that lost the
    response and repeats the request with the same key gets the call the first
    request placed, and nobody is rung again (:func:`_replay_create`). The key
    is spent only by a call that rang: a first attempt that died halfway is
    completed by the repeat, and one the provider refused is placed anew.

    The callee's token is not minted here and does not travel on the ring —
    it is handed over by :func:`accept_call`, to an authenticated request by
    the person it belongs to. A credential on a broadcast frame is a
    redaction rule somebody has to keep obeying; one that is never broadcast
    cannot be got wrong.

    Order of operations, and it matters: authorize, then gate the pair, then
    write the row, then talk to the provider. The provider call is the slow,
    failable one, and doing it before the row would either hold a transaction
    open across a network call or leave provisioned rooms nothing points at.
    Doing it after means a provider failure has a row to mark ``failed`` —
    which is a call the caller can be told about, rather than a 503 with
    nothing behind it.
    """
    from ..conf import video_settings

    client_call_id = (client_call_id or "").strip() or None
    twin = _create_twin(caller, client_call_id)
    if twin is not None:
        return _replay_create(
            twin, caller, client_session_id, request,
            callee_id=callee_id, thread_key=thread_key, media=media,
        )

    callee = _resolve_callee(caller, callee_id)
    thread_key = str(thread_key or "")

    if not allows(
        "CALL_AUTHORIZER", video_settings.CALL_AUTHORIZER,
        request, caller=caller, callee_id=callee.pk, thread_key=thread_key,
    ):
        raise CallNotAllowed(
            f"user {caller.pk} may not call {callee.pk} on thread {thread_key!r}"
        )

    scope_key = resolve_scope_key(request, default="")

    # The id is allocated HERE, not by the insert's default, because
    # ``room_name`` is unique and derived from it. Inserting with a
    # placeholder name and patching it afterwards would make every concurrent
    # create collide on that placeholder — a unique constraint doing the
    # opposite of its job.
    call_id = uuid.uuid4()
    try:
        _clear_the_way(caller, callee)
        with transaction.atomic():
            _refuse_if_busy(caller.pk, callee.pk)
            call = Call.objects.create(
                id=call_id,
                thread_key=thread_key,
                caller=caller,
                callee=callee,
                room_name=room_name_for(call_id),
                scope_key=scope_key,
                media=media or CallMedia.VIDEO,
                state=CallState.RINGING,
                client_call_id=client_call_id,
                caller_session=_session_key(client_session_id),
            )
    except (CallBusy, IntegrityError) as exc:
        # A concurrent request with the same key placed the call first; or the
        # partial-unique backstop fired on a concurrent create by the same
        # party in the same role, which is the gate's own answer.
        twin = _create_twin(caller, client_call_id)
        if twin is not None:
            return _replay_create(
                twin, caller, client_session_id, request,
                callee_id=callee.pk, thread_key=thread_key, media=media,
            )
        if isinstance(exc, CallBusy):
            raise
        raise CallBusy(str(exc)) from exc

    return _connect_caller(call, caller, client_session_id, request)


def _connect_caller(
    call: Call, caller, client_session_id: str | None, request
) -> tuple[Call, str, str]:
    """Everything between the row and the caller's answer.

    Settle glare, provision the room, mint the caller's grant, ring. All of it
    can run again: until ``rung_at`` is set a repeat of the request takes the
    call through the same steps, so an attempt that died at any of them is
    finished by the next one. A provider failure closes a call nobody was rung
    for and releases its key.

    A call that is already over comes back with an empty token and url.
    """
    unrung = call.state == CallState.RINGING and call.rung_at is None
    token = url = ""
    if call.is_live and (not unrung or _stands_against_glare(call)):
        try:
            if unrung:
                _provision_room(call)
            token, url = _grant(call, caller, client_session_id, request)
        except (VideoProviderError, ImportError, CallProviderUnavailable) as exc:
            if unrung:
                _fail(call, CallEndReason.PROVIDER_ERROR)
            raise CallProviderUnavailable(str(exc)) from exc

    # The provider round trips above are slow enough for the call to have been
    # closed meanwhile, by a party or by a concurrent repeat of this request.
    _reread(call)
    if call.state == CallState.RINGING and call.rung_at is None:
        _ring(call)
    if call.state == CallState.FAILED:
        raise CallProviderUnavailable("a concurrent attempt with this key failed")
    if call.end_reason == CallEndReason.GLARE:
        raise CallBusy("a call placed at the same time stands instead")
    if not call.is_live:
        return call, "", ""
    return call, token, url


def _reread(call: Call) -> None:
    call.refresh_from_db(
        fields=["state", "end_reason", "answered_at", "ended_at", "rung_at"]
    )


def _create_twin(caller, client_call_id: str | None) -> Call | None:
    """The call an earlier request with this key placed, or None."""
    if not client_call_id:
        return None
    return Call.objects.filter(caller=caller, client_call_id=client_call_id).first()


def _replay_create(
    call: Call, caller, client_session_id: str | None, request,
    *, callee_id, thread_key: str, media: str,
) -> tuple[Call, str, str]:
    """Answer a repeated create with the outcome of the first one.

    A live call comes with a fresh token, and is rung if the first attempt
    never got that far. A finished one comes with an empty token and url,
    because there is no room left to enter. A key that comes back asking for
    somebody else, another thread or other media is refused: answering it with
    the first call would connect the caller to a person they did not name.

    Only the client that placed the call knows its key, so a repeat that names
    another session takes the caller's side of a live call over.
    """
    if (
        not _is_callee(call, callee_id)
        or call.thread_key != str(thread_key or "")
        or call.media != (media or CallMedia.VIDEO)
    ):
        raise CallKeyReused(f"this client_call_id belongs to call {call.pk}")
    session = _session_key(client_session_id)
    if session and session != call.caller_session:
        Call.objects.filter(pk=call.pk, state__in=LIVE_STATES).update(
            caller_session=session
        )
    return _connect_caller(_settle_on_read(call), caller, client_session_id, request)


def _is_callee(call: Call, callee_id) -> bool:
    """Compared as keys, so another spelling of the same UUID still matches."""
    from django.core.exceptions import ValidationError

    key = Call._meta.get_field("callee").target_field
    try:
        return key.to_python(callee_id) == call.callee_id
    except ValidationError:
        return False


def _clear_the_way(caller, callee) -> None:
    """Bring both parties' live calls up to date before the busy gate reads them.

    A call whose deadline has passed keeps nobody busy, whether or not a
    sweeper is running. And placing a call is a decision not to wait for an old
    one to come back: the caller's own call is ended early if its reconnect
    window is open and the room is still short of a party. Nothing is given up
    for a call that cannot be placed, so with anything else in the way it stays.
    """
    from .sweeper import settle_departure

    live = [call for call in _settle_live_calls(caller.pk, callee.pk) if call.is_live]
    waiting = [
        call for call in live
        if call.state == CallState.ACCEPTED
        and call.peer_left_at is not None
        and call.involves(caller.pk)
    ]
    if len(waiting) < len(live):
        return
    for call in waiting:
        _safe(settle_departure, call, waited=True)


def _settle_live_calls(*user_ids, exclude=None) -> list:
    """These people's live calls, each with its passed deadlines applied.

    Reads a roster from the provider where a reconnect window has run out, so
    call it outside a transaction.
    """
    pairs = [str(uid) for uid in user_ids if uid is not None]
    live = Call.objects.filter(
        Q(caller_id__in=pairs) | Q(callee_id__in=pairs), state__in=LIVE_STATES
    ).exclude(pk=exclude)
    return [_settle_on_read(call) for call in live]


def _resolve_callee(caller, callee_id):
    """The person being rung — mirrored from the issuer if we have not met them.

    A local miss is NOT a verdict (Д320 class). This service holds a shadow
    ``users`` table filled by the JWT middleware for whoever is holding the
    token, plus the owner's ``user.created`` projection for everybody else —
    and the projection is asynchronous. The first call to a seconds-old
    account therefore answered ``invalid_callee`` and a retry worked, which
    is a race dressed up as a bad request. So a missing row asks the issuer
    before refusing; only an id the issuer does not know either is refused.
    """
    from django.contrib.auth import get_user_model

    if not callee_id:
        raise InvalidCallee("callee_id is required")
    if str(callee_id) == str(caller.pk):
        raise InvalidCallee("a call needs two people")
    malformed = False
    try:
        callee = get_user_model().objects.filter(pk=callee_id).first()
    except Exception:
        # A malformed pk (a non-UUID where the user model wants one) raises
        # from the queryset, and it is the same fact as "no such user" — no
        # issuer can hold an id this table cannot even express, so it is not
        # worth a round trip.
        callee, malformed = None, True
    if callee is None and not malformed:
        from .mirror import mirror_user

        callee = mirror_user(callee_id)
    if callee is None:
        raise InvalidCallee(f"no such user: {callee_id}")
    return callee


def _refuse_if_busy(*user_ids) -> None:
    """The GATE for "one live call per user".

    The two partial unique constraints on the model are a backstop, not this:
    they cannot express the cross-role case (A is the callee of one call and
    the caller of another violates neither), and this query can. Two creates
    that run at the same instant both pass it, because neither row is visible
    to the other yet; :func:`_stands_against_glare` decides between them once
    they are.
    """
    pairs = [str(uid) for uid in user_ids]
    if Call.objects.filter(
        Q(caller_id__in=pairs) | Q(callee_id__in=pairs), state__in=LIVE_STATES
    ).exists():
        raise CallBusy(f"one of {pairs} is already on a call")


# ── Glare: calls that rang at the same time ────────────────────────────────


def _lock_live_calls(call: Call):
    """Every live call either party of *call* is in, itself included, locked.

    Locks are taken in primary-key order by everybody who takes more than one,
    so two requests resolving the same set queue up instead of deadlocking.
    """
    pair = [str(uid) for uid in (call.caller_id, call.callee_id) if uid is not None]
    return (
        Call.objects.select_for_update()
        .filter(Q(caller_id__in=pair) | Q(callee_id__in=pair), state__in=LIVE_STATES)
        .order_by("pk")
    )


def _precedence(call: Call) -> tuple:
    """The glare rule as a sort key; the smallest one stands.

    An answered call beats a ringing one, then the earlier ring, then the
    lower id. Every process computes the same winner from the stored rows.
    """
    return (call.state != CallState.ACCEPTED, call.started_at, str(call.pk))


def _stands_against_glare(call: Call) -> bool:
    """Decide between this new call and any placed at the same instant.

    Runs after the insert has committed, so of two simultaneous creates at
    least the later one to commit sees both rows. The losing call is closed
    with ``glare`` and both its parties get ``call.ended``; its placer is
    answered busy, exactly as if the other call had been there first. Returns
    whether *call* is the one that stands.

    Inside a host's outer transaction (``ATOMIC_REQUESTS``) the rows are not
    visible to each other here; :func:`accept_call` applies the same rule.
    """
    _settle_live_calls(call.caller_id, call.callee_id, exclude=call.pk)
    with transaction.atomic():
        live = list(_lock_live_calls(call))
        own = next((row for row in live if row.pk == call.pk), None)
        if own is None:
            losers, stands = [], False
        elif min(live, key=_precedence) is own:
            losers, stands = [row for row in live if row is not own], True
        else:
            losers, stands = [own], False
        losers = [row for row in losers if _yield_to_glare(row)]
    for row in losers:
        _announce_ended(row)
    return stands


def _yield_to_glare(call: Call) -> bool:
    return _terminate(
        call, CallState.ENDED, CallEndReason.GLARE, from_states=(CallState.RINGING,)
    )


def _provision_room(call: Call) -> None:
    """Ask the provider for a room capped at two.

    The cap is the SECOND lock while the call runs: the grant names one room but
    can be copied, and the media server refuses a third connection. A room that a
    late join re-creates has no cap. A provider that does not implement the method is
    tolerated — media rooms are typically lazy and the grant is still a gate —
    but it is said out loud once, because "the cap is not in force" is not
    something to discover from a screenshot with three faces on it.
    """
    from ..conf import video_settings

    provider = get_video_provider()
    try:
        provider.ensure_call_room(
            call.room_name,
            max_participants=2,
            empty_timeout_seconds=int(
                video_settings.CALL_ROOM_EMPTY_TIMEOUT_SECONDS or 60
            ),
        )
    except NotImplementedError:
        logger.warning(
            "%s cannot provision a call room, so the two-participant cap is "
            "not enforced by the media server; the token grant is the only "
            "gate on this deployment",
            type(provider).__name__,
        )


def _mint(call: Call, user, client_session_id: str | None) -> str:
    """This party's media credential for this call.

    Falls back to ``mint_join_token`` for a provider that predates
    ``mint_call_token`` — with a warning naming what was NOT applied, because
    the fallback silently restores the permissive default grant and the long
    room TTL, and a fallback nobody is told about is a downgrade nobody
    chose.
    """
    from ..conf import video_settings
    from ..services import _avatar, _display_name

    provider = get_video_provider()
    ttl = int(video_settings.CALL_TOKEN_TTL_SECONDS or 3600)
    try:
        return provider.mint_call_token(
            call.room_name,
            user.pk,
            _display_name(user),
            _avatar(user),
            client_session_id,
            scope_key=call.scope_key or None,
            ttl_seconds=ttl,
        )
    except NotImplementedError:
        logger.warning(
            "%s has no mint_call_token; falling back to mint_join_token, so "
            "this grant carries the provider's default permissions and "
            "JOIN_TOKEN_TTL_SECONDS instead of the call's explicit grant and "
            "CALL_TOKEN_TTL_SECONDS",
            type(provider).__name__,
        )
        return provider.mint_join_token(
            call.room_name,
            user.pk,
            _display_name(user),
            _avatar(user),
            client_session_id,
            scope_key=call.scope_key or None,
        )


def _grant(
    call: Call, user, client_session_id: str | None, request
) -> tuple[str, str]:
    """This party's ``(token, url)``, or :class:`CallProviderUnavailable`."""
    try:
        token = _mint(call, user, client_session_id)
    except (VideoProviderError, ImportError) as exc:
        raise CallProviderUnavailable(str(exc)) from exc
    record_grant()
    return token, _client_url(request)


def mint_token_for(
    call: Call, user, client_session_id: str | None = None, request=None
) -> tuple[str, str]:
    """Re-mint a live call's credential for one of its parties.

    Behind ``POST /calls/{id}/token``, and it exists because a media token is
    presented AGAIN on every full reconnect and nothing re-mints it
    automatically. Without this, the token's TTL is a hard ceiling on coming
    back from a tunnel, and the failure looks like a network fault rather
    than an expiry.

    The callee of a ringing call is refused with :class:`CallNotAccepted`:
    a token opens the media room, and accepting is what entitles them to it.
    The caller holds one from the start of the ring and may renew it. For the
    callee of an accepted call this is also the way back in when the response
    to ``accept`` was lost.

    A party who names a different session than the one that placed or answered the
    call is refused with :class:`CallHeldElsewhere`: another device does not take
    the call over. Naming none is allowed, and so is any session when the call or
    ``accept`` named none.
    """
    if not call.is_live:
        raise InvalidCallState(call.state)
    if call.state == CallState.RINGING and str(call.callee_id) == str(user.pk):
        raise CallNotAccepted(call.state)
    is_callee = str(call.callee_id) == str(user.pk)
    bound_to = call.answered_session if is_callee else call.caller_session
    if client_session_id and bound_to and bound_to != _session_key(client_session_id):
        raise CallHeldElsewhere(call.state)
    return _grant(call, user, client_session_id, request)


def _client_url(request=None) -> str:
    """Where the browser connects. Not where WE connect.

    Asked with the REQUEST since 0.11.2: one image serving two brand hosts
    has two browser-facing addresses, and a process-wide constant sent every
    browser to the primary brand's socket — across the cookie, CSP and TLS
    boundary the secondary brand was scoped to. The provider decides which
    address that is; this only carries the question to it.

    A provider that cannot answer returns "" rather than raising: the token
    is still valid and a host may be serving the media URL to its front by
    its own means. ``stapel_video.W007`` is where a deployment finds out it
    is handing browsers an address only this process can reach — at boot,
    rather than from a client that mints a good token and never connects.
    """
    provider = get_video_provider()
    # getattr, not a bare call: a duck-typed out-of-tree provider written
    # against 0.11.0 has only ``client_url``, and a release that started
    # raising AttributeError at it would break calls in order to fix a URL.
    per_request = getattr(provider, "client_url_for", None)
    try:
        if per_request is not None:
            return per_request(request) or ""
        return provider.client_url() or ""
    except NotImplementedError:
        return ""
    except Exception:
        logger.exception("video: the provider could not report its client URL")
        return ""


# ── Transitions ────────────────────────────────────────────────────────────


def accept_call(
    call: Call, user, client_session_id: str | None = None, request=None
) -> tuple[Call, str, str]:
    """The callee picks up. Returns ``(call, token, url)`` for the CALLEE.

    A retry-safe accept needs a ``client_session_id``: repeated with the same
    one it returns the same call with a fresh token and tells nobody again.
    Any other accept of an answered call is refused, including one that names
    no session, because it may be a second device. A client without a session
    that lost the response reads the call and asks :func:`mint_token_for`.

    The grant is minted before the call is answered. If the provider fails the
    call is still ringing, nobody has been told anything, and accepting again
    works.
    """
    if str(call.callee_id) != str(user.pk):
        raise CallNotAllowed("only the callee may accept a call")
    call = _expire_if_overdue(call)
    if call.state == CallState.RINGING:
        token, url = _grant(call, user, client_session_id, request)
        if _answer(call, _session_key(client_session_id)):
            _announce_accepted(call, client_session_id or None)
            return call, token, url
        call.refresh_from_db()
    if (
        call.state == CallState.ACCEPTED
        and client_session_id
        and call.answered_session == _session_key(client_session_id)
    ):
        return call, *_grant(call, user, client_session_id, request)
    raise InvalidCallState(call.state)


def _session_key(client_session_id: str | None) -> str | None:
    """The form a session id is stored in: itself, or a digest when it is
    longer than the column, so that two long ids never pass for one another."""
    if not client_session_id or len(client_session_id) <= 255:
        return client_session_id or None
    return "sha256:" + hashlib.sha256(client_session_id.encode()).hexdigest()


def _answer(call: Call, session: str | None) -> bool:
    """``ringing`` → ``accepted``, if this call is the one that stands.

    Being busy is decided here, under lock: another answered call of either
    party refuses this one, and among simultaneous rings only the winner of
    :func:`_precedence` can be answered. Answering the winner closes the
    others; trying to answer a loser closes that one. Returns whether THIS
    request moved the row.
    """
    _settle_live_calls(call.caller_id, call.callee_id, exclude=call.pk)
    now = timezone.now()
    with transaction.atomic():
        live = list(_lock_live_calls(call))
        own = next((row for row in live if row.pk == call.pk), None)
        if own is None or own.state != CallState.RINGING:
            return False
        rivals = [row for row in live if row is not own]
        if any(row.state == CallState.ACCEPTED for row in rivals):
            raise CallBusy("one of the parties is already on another call")
        stands = min(live, key=_precedence) is own
        losers = [row for row in (rivals if stands else [own]) if _yield_to_glare(row)]
        if stands:
            Call.objects.filter(pk=call.pk).update(
                state=CallState.ACCEPTED, answered_at=now, answered_session=session
            )
    for row in losers:
        _announce_ended(row)
    if not stands:
        raise CallBusy("a call placed at the same time stands instead")
    call.state = CallState.ACCEPTED
    call.answered_at = now
    call.answered_session = session
    return True


def decline_call(call: Call, user, client_session_id: str | None = None) -> Call:
    """The callee refuses. Only from ``ringing``.

    Declining a call that is already over returns it as it stands.
    """
    if str(call.callee_id) != str(user.pk):
        raise CallNotAllowed("only the callee may decline a call")
    call = _expire_if_overdue(call)
    if not _terminate(call, CallState.DECLINED, CallEndReason.DECLINED, from_states=(CallState.RINGING,)):
        if call.is_live:
            raise InvalidCallState(call.state)
        return call
    payload = {"call_id": str(call.id)}
    _safe(notify_user, call.caller_id, SIGNAL_DECLINED, payload)
    _safe(
        notify_user,
        call.callee_id,
        SIGNAL_DECLINED,
        {**payload, "answered_by_session": client_session_id or None},
    )
    _announce_ended(call)
    return call


def hangup_call(call: Call, user) -> Call:
    """Either party ends it, from either live state, at once.

    A caller hanging up while it still rings is an ``ended`` call with a zero
    duration, not a ``missed`` one: somebody was there and stopped waiting,
    which is a different fact from nobody answering, and the thread line says
    so. The callee is told either way: the end frame closes a ringing screen,
    and the ``call.missed`` notification reaches the devices that have none.

    Hanging up a call that is already over returns it as it stands.
    """
    if not call.involves(user.pk):
        raise CallNotAllowed("only a party of this call may hang up")
    call = _expire_if_overdue(call)
    if not _terminate(call, CallState.ENDED, CallEndReason.HANGUP, from_states=LIVE_STATES):
        return call
    _announce_ended(call)
    if call.answered_at is None and str(call.caller_id) == str(user.pk):
        _safe(_notify_missed, call)
    return call


def reconnect_grace_seconds() -> int:
    """``CALL_RECONNECT_GRACE_SECONDS``; 0 is a real answer, not a default."""
    from ..conf import DEFAULTS, video_settings

    value = video_settings.CALL_RECONNECT_GRACE_SECONDS
    if value is None or value == "":
        value = DEFAULTS["CALL_RECONNECT_GRACE_SECONDS"]
    return max(0, int(value))


def _precedes_the_answer(call: Call, at) -> bool:
    """Is a report stamped *at* certainly about the time the call still rang?

    Webhooks are delivered late and out of order. The media server stamps them
    in whole seconds, rounded down, so a report from the second of the answer
    itself may be from after it and is taken as such.
    """
    return bool(
        at and call.answered_at and at + timedelta(seconds=1) <= call.answered_at
    )


def note_departure(room_name: str, *, at=None) -> Call | None:
    """A party's connection dropped: end the call, or give it time to return.

    Returns the answered call it concerned, or None. A ringing call is left
    alone at any setting: only the caller can be in its room, and the ring has
    a deadline of its own. The same goes for a departure from before the
    answer that is only reported after it; ``at`` is the media server's own
    time, and a report without one counts as happening now. With
    ``CALL_RECONNECT_GRACE_SECONDS`` at 0 the departure ends the call here;
    above 0 it opens the reconnect window and the sweeper decides, after
    re-reading who is in the room.

    The window only ever moves forward, so a redelivered or late event cannot
    reopen an earlier one.
    """
    call = Call.objects.filter(room_name=room_name, state=CallState.ACCEPTED).first()
    if call is None or _precedes_the_answer(call, at):
        return None
    if reconnect_grace_seconds() == 0:
        return close_from_room(room_name, at=at, reason=CallEndReason.REMOTE_LEFT)
    now = timezone.now()
    at = min(at or now, now)
    if call.answered_at:
        at = max(at, call.answered_at)
    Call.objects.filter(pk=call.pk, state=CallState.ACCEPTED).filter(
        Q(peer_left_at__isnull=True) | Q(peer_left_at__lt=at)
    ).update(peer_left_at=at, peer_left_reason=CallEndReason.REMOTE_LEFT)
    return call


def note_return(room_name: str) -> None:
    """A connection joined: close the reconnect window if both parties are back.

    Decided by who is in the room, not by the event, which may be the other
    party's own reload.
    """
    call = Call.objects.filter(
        room_name=room_name, state=CallState.ACCEPTED, peer_left_at__isnull=False
    ).first()
    if call is not None:
        from .sweeper import clear_if_returned

        clear_if_returned(call)


def close_from_room(room_name: str, *, at=None, reason: str) -> Call | None:
    """End the call this media room belongs to. The witnesses' one door.

    Called by the ``participant_left`` and ``room_finished`` webhook handlers
    and by the sweeper's duration cap. Idempotent by construction: the
    conditional UPDATE inside :func:`_terminate` means the second witness to
    arrive changes nothing and reports so. A report from before the call was
    answered changes nothing either.

    Looked up by ``room_name``, never by slicing the ``call-`` prefix off:
    the name is written by one function (:func:`~stapel_video.calls.models.room_name_for`)
    and a host that overrides it must not silently stop matching here.
    """
    call = Call.objects.filter(room_name=room_name, state__in=LIVE_STATES).first()
    if call is None or _precedes_the_answer(call, at):
        return None
    if not _terminate(call, CallState.ENDED, reason, from_states=LIVE_STATES, at=at):
        return None
    _announce_ended(call)
    if call.answered_at is None:
        # Nobody answered and the callee did not refuse: they missed it.
        _safe(_notify_missed, call)
    return call


def _close_departed(call: Call, *, at, reason: str) -> bool:
    """End an answered call on what was judged about its reconnect window.

    The window is compared with the row's: a party who came back, or left
    again, after *call* was read makes the judgement void and nothing moves.
    Returns whether it ended the call.
    """
    if not _terminate(
        call, CallState.ENDED, reason, from_states=(CallState.ACCEPTED,), at=at,
        unchanged={"peer_left_at": call.peer_left_at},
    ):
        return False
    _announce_ended(call)
    return True


def expire_call(call: Call) -> bool:
    """Ring timeout: ``ringing`` → ``missed``. Returns whether it moved."""
    if not _terminate(
        call, CallState.MISSED, CallEndReason.RING_TIMEOUT, from_states=(CallState.RINGING,)
    ):
        return False
    _announce_ended(call)
    _safe(_notify_missed, call)
    return True


def _fail(call: Call, reason: str) -> None:
    """Close a call that was not fully rung, and release its key for a retry.

    Both parties are told: an earlier attempt may have sent the frame and then
    failed on the push, and a client may have read the call as ringing.
    """
    if _terminate(
        call, CallState.FAILED, reason, from_states=LIVE_STATES,
        unchanged={"rung_at": None}, also={"client_call_id": None},
    ):
        _announce_ended(call)


def _terminate(
    call: Call, state: str, reason: str, *,
    from_states, at=None, unchanged: dict | None = None, also: dict | None = None,
) -> bool:
    """The one write that ends a call. Returns whether THIS call moved it.

    Conditional on the state being left, so two witnesses racing resolve to
    whichever landed first and the loser is a no-op rather than a second,
    different ``ended_at``. ``unchanged`` adds columns that must still hold the
    value a decision was made on; ``also`` adds columns to the write. The
    in-memory instance is updated only when the database row was, so a caller
    cannot report a transition that did not happen.

    ``ended_at`` is never earlier than ``answered_at``: the instance may
    predate an accept, so the database does the comparison.
    """
    at = Value(at or timezone.now(), output_field=DateTimeField())
    moved = Call.objects.filter(
        pk=call.pk, state__in=tuple(from_states), **(unchanged or {})
    ).update(
        state=state,
        end_reason=reason,
        ended_at=Greatest(at, Coalesce("answered_at", at)),
        **(also or {}),
    )
    if not moved:
        call.refresh_from_db()
        return False
    call.state = state
    call.end_reason = reason
    call.refresh_from_db(fields=["answered_at", "ended_at", *(also or {})])
    return True


def _expire_if_overdue(call: Call) -> Call:
    """Transition a ringing call whose deadline has passed, on READ.

    The sweeper is what makes the transition happen for a client that never
    asks; this is what makes the ANSWER right without one. A deployment whose
    beat schedule is misconfigured then has late thread lines and late
    pushes — not calls that ring forever, and not an accept that succeeds
    four minutes after the caller gave up.
    """
    if call.state != CallState.RINGING or call.started_at is None:
        return call
    if timezone.now() < ring_deadline(call):
        return call
    expire_call(call)
    return call


def _settle_on_read(call: Call) -> Call:
    """Apply whatever deadline has passed, so a read never answers stale.

    The ring timeout, and the reconnect window: a deployment without the
    sweeper would otherwise keep a call whose party left open until its
    maximum duration.
    """
    call = _expire_if_overdue(call)
    if call.state == CallState.ACCEPTED and call.peer_left_at is not None:
        from .sweeper import settle_departure

        if _safe(settle_departure, call):
            call.refresh_from_db()
    return call


# ── Telling people ─────────────────────────────────────────────────────────


def ring_deadline(call: Call):
    """The instant the ring runs out: ``started_at`` + the ring timeout."""
    from ..conf import video_settings

    return call.started_at + timedelta(
        seconds=int(video_settings.CALL_RING_TIMEOUT_SECONDS or 45)
    )


def _announce_accepted(call: Call, session: str | None) -> None:
    """Tell the caller it was answered, and the callee's devices where.

    The callee's inbox reaches every device that is ringing. They compare
    ``answered_by_session`` with their own ``client_session_id``; it stays on
    the callee's own stream, the caller's frame does not carry it.
    """
    payload = {"call_id": str(call.id), "answered_at": call.answered_at.isoformat()}
    _safe(notify_user, call.caller_id, SIGNAL_ACCEPTED, payload)
    _safe(
        notify_user,
        call.callee_id,
        SIGNAL_ACCEPTED,
        {**payload, "answered_by_session": session},
    )


def _ring(call: Call) -> None:
    """Ring the callee and record that it was done.

    The frame leaves first, and no lock is held at any step: presence and the
    bus may be slow, and neither the ring nor an answer waits for them.
    ``rung_at`` is written last, so an attempt that dies at any step leaves it
    NULL and a repeat rings again, as does a push the bus did not take. Two
    attempts may both get here: their frames name the same call, and their
    pushes carry the same ``dedup_key``.
    """
    from ..conf import video_settings

    _safe(
        notify_user,
        call.callee_id,
        SIGNAL_INCOMING,
        {
            "call_id": str(call.id),
            "caller_id": str(call.caller_id or ""),
            "thread_key": call.thread_key,
            "media": call.media,
            "started_at": call.started_at.isoformat(),
            "expires_at": ring_deadline(call).isoformat(),
        },
    )
    rung = True
    if video_settings.CALL_NOTIFY_ON_RING:
        from .notify import push_ring

        rung = _safe(push_ring, call)
    if rung:
        Call.objects.filter(pk=call.pk, rung_at__isnull=True).update(
            rung_at=timezone.now()
        )
    _reread(call)


def _announce_ended(call: Call) -> None:
    """The end frame goes to BOTH parties, and the thread gets its line.

    Both, because a ringing overlay has to close on the callee's screen when
    the caller gives up, and a call panel has to close on the caller's when
    the callee hangs up. One frame type, two recipients, no branching in the
    client. The media room is deleted after both have been sent.
    """
    payload = {
        "call_id": str(call.id),
        "state": call.state,
        "end_reason": call.end_reason,
        "duration_seconds": call.duration_seconds,
    }
    for user_id in filter(None, (call.caller_id, call.callee_id)):
        _safe(notify_user, user_id, SIGNAL_ENDED, payload)

    from .media_room import close_after_commit
    from .thread import post_call_line

    _safe(post_call_line, call)
    close_after_commit(call)


def _notify_missed(call: Call) -> None:
    from .notify import notify_missed

    notify_missed(call)


def _safe(fn, *args, **kwargs):
    """Run a courtesy. A failure here never reaches the caller.

    Every use is a side effect that follows a transition which has already
    committed: a frame, a push, a chat line. The call is over and the row is
    the truth, so the honest failure mode is a log line — not a 500 on a
    hangup because a chat service is restarting.
    """
    try:
        return fn(*args, **kwargs)
    except Exception:
        logger.exception("video: a call-side effect failed (%s)", getattr(fn, "__name__", fn))
        return None


__all__ = [
    "CallBusy",
    "CallKeyReused",
    "CallNotAccepted",
    "CallNotAllowed",
    "CallProviderUnavailable",
    "CallHeldElsewhere",
    "InvalidCallState",
    "InvalidCallee",
    "accept_call",
    "active_call_for",
    "close_from_room",
    "create_call",
    "decline_call",
    "expire_call",
    "get_call",
    "hangup_call",
    "mint_token_for",
    "note_departure",
    "note_return",
    "reconnect_grace_seconds",
    "ring_deadline",
]
