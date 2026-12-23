"""Service layer for stapel-video — the room lifecycle + admission logic.

Thin, testable functions the views call. The video backend is reached only
through the ``VideoProvider`` seam; the scope/membership decision only through
the ``SCOPE_PROVIDER`` seam. Recording is a *seam*: ``start_egress`` /
``stop_egress`` proxy the provider and the webhook path emits
``video.egress_ended`` — this module ships no recording pipeline and imports no
stapel-recordings model (integration is by comm event only).
"""
from __future__ import annotations

import logging
import re
import unicodedata
import uuid as _uuid

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from .models import (
    AccessLevel,
    ParticipantRole,
    ParticipantStatus,
    Room,
    RoomParticipant,
    generate_join_code,
)
from .providers import get_video_provider
from .realtime import (
    SIGNAL_ADMITTED,
    SIGNAL_DENIED,
    SIGNAL_WAITING,
    notify_lobby,
)
from .scope import is_scope_member
from .webhook_health import record_accepted, record_grant, record_rejected

logger = logging.getLogger(__name__)


class JoinInterrupted(RuntimeError):
    """The person's row went away while they joined: the account was merged into
    another one or erased. Nothing was granted; joining again settles it."""


class RemovalNotStored(RuntimeError):
    """The person's row went away while they were removed, and no refusal is stored.

    Their connections were cut. Read the participants again and repeat the removal
    with the id they are listed under now.
    """


#: What gives somebody away wherever it stands in a name: ``x@y``, a UUID with or
#: without its dashes.
_GIVES_AWAY = re.compile(
    r"\S@\S"
    r"|[0-9a-f]{8}-?(?:[0-9a-f]{4}-?){3}[0-9a-f]{12}",
    re.IGNORECASE,
)

#: A whole name that is a phone number: seven digits or more with nothing but phone
#: punctuation around and between them, with or without ``tel:``.
_PHONE_NUMBER = re.compile(
    r"(?:tel:)?[\s().+/\u2010-\u2015\u2212-]*(?:\d[\s().+/\u2010-\u2015\u2212-]*){7,}",
    re.IGNORECASE,
)


def presentable_name(name, user_id) -> str:
    """*name* if it can be shown to others, or "".

    A name goes into media tokens, lobby frames and pushes. It is none when it
    contains an e-mail address or a UUID, is the person's id, or as a whole is a
    phone number. Digits beside letters are part of a name: "Unit 20251234
    Support" and "Anna 89161234567" are kept as they are.
    """
    name = str(name or "").strip()
    plain = unicodedata.normalize("NFKC", name)
    # A copied number often comes wrapped in invisible direction marks.
    visible = "".join(c for c in plain if unicodedata.category(c) != "Cf")
    if (
        _GIVES_AWAY.search(plain)
        or _PHONE_NUMBER.fullmatch(visible)
        or plain.casefold() == str(user_id).casefold()
    ):
        return ""
    return name


def _display_name(user) -> str:
    """What to call this person in front of others, or "" if they gave no name.

    ``get_full_name()`` of the host's user model is the seam; what it answers goes
    through :func:`presentable_name`.
    """
    getter = getattr(user, "get_full_name", None)
    return presentable_name(
        getter() if callable(getter) else "", getattr(user, "pk", "")
    )


def _avatar(user) -> str:
    """The picture that travels with the name into the call, if the host's
    user model has one.

    Duck-typed on purpose: this library does not own the user model and will
    not grow an opinion about where a picture lives. It reads the two shapes
    the fleet actually uses (``avatar_url``, and an ``avatar`` file/URL field)
    and otherwise sends "", which the provider still writes as an explicit
    empty JSON field so a client never has to branch on absence."""
    for attr in ("avatar_url", "avatar"):
        try:
            value = getattr(user, attr, None)
            if callable(value):
                value = value()
            if not value:
                continue
            url = getattr(value, "url", None)
            return str(url or value)
        except Exception:
            continue
    return ""


# ── Create ─────────────────────────────────────────────────────────────────


def create_room(
    user,
    *,
    scope_key: str = "",
    access_level: str | None = None,
    admit_required: bool | None = None,
) -> Room:
    """Create a room, provision its provider room, and auto-admit the creator
    as host. ``access_level`` / ``admit_required`` fall back to the configured
    axis defaults when None."""
    from .conf import video_settings

    if access_level is None:
        access_level = video_settings.DEFAULT_ACCESS_LEVEL
    if admit_required is None:
        admit_required = video_settings.DEFAULT_ADMIT_REQUIRED

    provider = get_video_provider()
    with transaction.atomic():
        room = _create_room_row(
            user, scope_key=scope_key, access_level=access_level,
            admit_required=admit_required,
        )
        room.provider_room_ref = provider.create_room(
            room.join_code, scope_key=scope_key
        )
        room.save(update_fields=["provider_room_ref", "updated_at"])
        RoomParticipant.objects.create(
            room=room,
            user=user,
            status=ParticipantStatus.ADMITTED,
            role=ParticipantRole.HOST,
        )
    return room


def _create_room_row(user, *, scope_key, access_level, admit_required) -> Room:
    """Insert the Room, retrying join_code collisions (unique constraint)."""
    for _ in range(5):
        try:
            with transaction.atomic():
                return Room.objects.create(
                    join_code=generate_join_code(),
                    scope_key=scope_key,
                    access_level=access_level,
                    admit_required=admit_required,
                    created_by=user,
                )
        except IntegrityError:
            continue
    raise IntegrityError("could not allocate a unique join_code after 5 tries")


# ── Lookup ─────────────────────────────────────────────────────────────────


def get_room(join_code: str) -> Room | None:
    return Room.objects.filter(join_code=join_code).first()


def participants_queryset(room: Room):
    """Base queryset for the (anchor-paginated) participants listing.

    Without the refusals stored for people who had no row (:func:`remove_participant`).
    """
    return room.participants.select_related("user").exclude(
        status=ParticipantStatus.DENIED, left_at__lte=F("joined_at")
    )


# ── Join / admission ───────────────────────────────────────────────────────


def _mint_token(room: Room, user, client_session_id: str | None = None) -> str:
    """Mint the media token for this room, carrying the room's own scope.

    ``scope_key`` rides the grant because the grant is the only moment both
    facts are in the same process: the room knows its partition, and the
    provider is what will still be holding it when a webhook reports the stay
    an hour later. ``Room.scope_key`` is `""` for an unpartitioned host, which
    the presence writer stores as NULL rather than as a tenant named "".
    """
    token = get_video_provider().mint_join_token(
        room.provider_room_ref or room.join_code,
        user.pk,
        _display_name(user),
        _avatar(user),
        client_session_id,
        scope_key=room.scope_key or None,
    )
    record_grant()
    return token


def _should_auto_admit(room: Room, user, request) -> bool:
    if room.created_by_id == user.pk:
        return True
    if room.access_level == AccessLevel.PUBLIC:
        return True
    # A host who dropped the lobby mid-call (admit_required off) lets anyone in.
    if not room.admit_required:
        return True
    return room.access_level == AccessLevel.SCOPE_TRUSTED and is_scope_member(
        request, room.scope_key
    )


def join_room(
    user, room: Room, request, client_session_id: str | None = None
) -> dict:
    """Resolve a join against the room's access level.

    Returns ``{"status": ..., "room": room, "participant": p, "token": str?}``
    where status is ``admitted`` (token present), ``waiting`` or ``denied``.

    ``client_session_id`` is forwarded untouched to the provider — it is the
    caller's own id per tab and device, and a token minted without it re-ghosts
    on the next reload (see ``VideoProvider.mint_join_token``).

    Raises :class:`JoinInterrupted` when the person's row, their account or the
    room goes away meanwhile.
    """
    existing = RoomParticipant.objects.filter(room=room, user=user).first()
    if existing is not None:
        return _rejoin(room, existing, user, request, client_session_id)

    # The decision comes BEFORE the row. `consumers.py` admits anyone holding
    # a RoomParticipant row, so a row written ahead of the verdict IS the
    # verdict — it handed the lobby socket to a joiner the room was about to
    # refuse, and to one whose admission lookup had not answered yet. A
    # refusal that raises (503) now leaves nothing behind at all.
    admit = _should_auto_admit(room, user, request)
    try:
        participant, created = RoomParticipant.objects.get_or_create(
            room=room,
            user=user,
            defaults={
                "status": (
                    ParticipantStatus.ADMITTED if admit else ParticipantStatus.WAITING
                ),
                "role": (
                    ParticipantRole.HOST
                    if room.created_by_id == user.pk
                    else ParticipantRole.GUEST
                ),
            },
        )
    except IntegrityError as exc:  # no such account or room any more
        raise JoinInterrupted("the account or the room is gone") from exc
    if not created:
        # Raced with a concurrent join; the row that won decides.
        return _rejoin(room, participant, user, request, client_session_id)
    if admit:
        return _admitted(room, participant, user, client_session_id)
    return _wait(room, participant, user)


def _rejoin(
    room: Room,
    participant: RoomParticipant,
    user,
    request,
    client_session_id: str | None = None,
) -> dict:
    """A join by someone this room already holds a row for.

    Somebody who left is asked in again by the room's rules, unless another of
    their connections is still in the call (:func:`_still_connected`). Every
    change is conditional on the status it was decided on, so a removal that
    lands meanwhile stands.

    Somebody who left and has to knock keeps ``left_at``: they were let in before,
    and a connection of theirs that is only interrupted may come back
    (:mod:`stapel_video.admission`).
    """
    # DENIED is sticky for this room: honour the host's rejection.
    if participant.status == ParticipantStatus.DENIED:
        return {"status": "denied", "room": room, "participant": participant}
    if participant.status == ParticipantStatus.ADMITTED:
        return _admitted(room, participant, user, client_session_id)
    # Left, or still waiting — and the answer may have changed since (a host
    # dropped the lobby, the joiner joined the scope), so ask again.
    admit = _should_auto_admit(room, user, request) or (
        participant.status == ParticipantStatus.LEFT and _still_connected(room, user)
    )
    left_at = participant.left_at
    if participant.status == ParticipantStatus.LEFT:
        left_at = left_at or timezone.now()
    if not _move(
        participant, ParticipantStatus.ADMITTED if admit else ParticipantStatus.WAITING,
        left_at=None if admit else left_at,
    ):
        current = RoomParticipant.objects.filter(pk=participant.pk, user=user).first()
        if current is None:
            raise JoinInterrupted("the participant row is gone or somebody else's")
        return _rejoin(room, current, user, request, client_session_id)
    if admit:
        return _admitted(room, participant, user, client_session_id)
    return _wait(room, participant, user)


def _move(participant: RoomParticipant, status: str, **also) -> bool:
    """Change the status, if the row still has the one *participant* was read
    with and is still theirs (``user.merged`` moves rows). Returns whether it did."""
    moved = RoomParticipant.objects.filter(
        pk=participant.pk, user_id=participant.user_id, status=participant.status
    ).update(status=status, **also)
    if moved:
        for name, value in {"status": status, **also}.items():
            setattr(participant, name, value)
    return bool(moved)


def _still_connected(room: Room, user) -> bool:
    """Is any connection of this person in the media room right now?

    The row is one per person, so a page left in one browser marks somebody as
    gone whose other browser is still in the call. The media server knows; where
    it cannot be asked, the presence meter's open spans answer.
    """
    from .providers import MediaGrant, VideoProviderError
    from .providers.base import is_person

    room_ref = room.provider_room_ref or room.join_code
    try:
        roster = get_video_provider().list_participants(room_ref) or []
    except (NotImplementedError, ImportError, VideoProviderError):
        return _in_the_room_by_presence(room, user.pk)
    return any(
        is_person(row) and MediaGrant(
            room=room_ref, identity=row["identity"], user_id=row.get("stated_user_id")
        ).belongs_to(user.pk)
        for row in roster
    )


def _in_the_room_by_presence(room: Room, user_id) -> bool:
    """Has this person an open span in the room? Asks the database only."""
    from .models import ParticipantSpan

    return ParticipantSpan.objects.filter(
        room_key=room.provider_room_ref or room.join_code, user_id=str(user_id),
        left_at__isnull=True,
    ).exists()


def _wait(room: Room, participant: RoomParticipant, user) -> dict:
    """Park in the lobby and let the host clients see the arrival."""
    notify_lobby(
        room.join_code,
        SIGNAL_WAITING,
        {
            "participant_id": str(participant.id),
            "user_id": str(user.pk),
            "user_name": _display_name(user),
        },
    )
    return {"status": "waiting", "room": room, "participant": participant}


def _admitted(
    room: Room,
    participant: RoomParticipant,
    user,
    client_session_id: str | None = None,
) -> dict:
    return {
        "status": "admitted",
        "room": room,
        "participant": participant,
        "token": _mint_token(room, user, client_session_id),
    }


def admit_participant(room: Room, participant_id) -> RoomParticipant | None:
    """Admit a waiting participant (host-only — checked in the view). Mints a
    token and pushes ``lobby.admitted`` to the group. Returns the participant,
    or None if no waiting participant matches."""
    participant = _waiting(room, participant_id)
    if participant is None or not _move(
        participant, ParticipantStatus.ADMITTED, left_at=None
    ):
        return None
    token = _mint_token(room, participant.user)
    notify_lobby(
        room.join_code,
        SIGNAL_ADMITTED,
        {
            "participant_id": str(participant.id),
            "user_id": str(participant.user_id),
            # Reaches the admitted guest's own socket only — the consumer
            # strips it for every other member of the room.
            "token": token,
        },
    )
    participant.admit_token = token  # transient, for the view response
    return participant


def deny_participant(room: Room, participant_id) -> RoomParticipant | None:
    """Turn down a waiting participant (host-only). Pushes ``lobby.denied``.

    The person is ``denied``, and the media token they may still hold is refused,
    until :func:`clear_denials`. Except for somebody let in before who has another device
    in the room by the presence meter: that admission is not what was turned down, so
    they go back to ``left``. :func:`remove_participant` takes that one away too.
    """
    participant = _waiting(room, participant_id)
    if participant is None:
        return None
    elsewhere = participant.left_at is not None and _in_the_room_by_presence(
        room, participant.user_id
    )
    if not _move(
        participant, ParticipantStatus.LEFT if elsewhere else ParticipantStatus.DENIED
    ):
        return None
    _tell_denied(room, participant)
    return participant


def _tell_denied(room: Room, participant: RoomParticipant) -> None:
    notify_lobby(
        room.join_code,
        SIGNAL_DENIED,
        {
            "participant_id": str(participant.id),
            "user_id": str(participant.user_id),
        },
    )


def remove_participant(room: Room, user_id) -> RoomParticipant | None:
    """Remove a person from a room: refuse them from now on, then disconnect them.

    The caller has decided that whoever asks may do this. The refusal is stored
    first (``DENIED``, which a join does not undo) and the disconnect of all their
    connections follows the commit, so a client that reconnects at once is already
    refused by the media boundary. Without one (``MEDIA_BOUNDARY``) the token they
    hold still opens the room until it expires.

    Somebody who has no row gets one that refuses them: they may be in the room with
    a token the host minted. If their account is merged into another one meanwhile,
    the refusal lands on the row of the surviving account, and both are disconnected.
    An account that was absorbed *before* the call is not followed.

    Returns the row of the person who held a place in this room and is now out; its
    ``user_id`` is another than *user_id* after such a merge. None: this id held no
    place here. The refusal is stored (unless there is no such user) and the id is
    disconnected, but that says nothing about a person: a merge may have moved them to
    another account. Read the participants again and remove whoever is there.

    A provider failure is raised, after the refusal was stored. Calling again is
    safe and repeats the disconnect. Undone by :func:`clear_denials`.

    Raises:
        RemovalNotStored: the row went away meanwhile and no refusal is stored. The
            connections of *user_id* are cut.
    """
    room_ref = room.provider_room_ref or room.join_code
    try:
        participant = _refuse(room, user_id)
    except RemovalNotStored:
        # Now, not after a commit: this error may roll the caller's transaction back.
        try:
            get_video_provider().remove_participant(room_ref, user_id)
        except Exception:
            logger.exception("video: could not disconnect somebody from %s", room_ref)
        raise
    identities = [user_id]
    if participant is not None and str(participant.user_id) != str(user_id):
        identities.append(participant.user_id)
    transaction.on_commit(lambda: _disconnect(room_ref, identities))
    if participant is None or _never_joined(participant):
        return None
    return participant


def _never_joined(participant: RoomParticipant) -> bool:
    """Is this row only a refusal, stored for somebody who had none
    (:func:`_refuse`)? :func:`participants_queryset` leaves the same rows out."""
    return (
        participant.status == ParticipantStatus.DENIED
        and participant.left_at is not None
        and participant.left_at <= participant.joined_at
    )


#: How often a removal looks for a row that keeps going away.
_REFUSAL_TRIES = 5


def _refuse(room: Room, user_id) -> RoomParticipant | None:
    """Store ``DENIED`` for this person and return the row that says so; None for
    nobody. The update waits for a merge that holds the row, and finds it afterwards
    under the surviving account (``actions.handle_user_merged`` keeps the guest's row)."""
    for attempt in range(_REFUSAL_TRIES):
        if not get_user_model().objects.filter(pk=user_id).exists():
            if attempt:
                break
            return None
        try:
            participant, _ = RoomParticipant.objects.get_or_create(
                room=room, user_id=user_id,
                # Gone before ``joined_at``, which the insert sets: never in the room.
                defaults={"status": ParticipantStatus.DENIED, "left_at": timezone.now()},
            )
        except IntegrityError:  # the account went between the two statements
            continue
        was_waiting = participant.status == ParticipantStatus.WAITING
        with transaction.atomic():
            # Whatever the row says by now: a removal wins over a join.
            if not RoomParticipant.objects.filter(pk=participant.pk).update(
                status=ParticipantStatus.DENIED
            ):
                continue
            participant = RoomParticipant.objects.get(pk=participant.pk)
        if was_waiting:
            _tell_denied(room, participant)
        return participant
    raise RemovalNotStored(f"the participant row went away in {room.join_code}")


def _disconnect(room_ref: str, identities) -> None:
    """Cut the connections of every one of these users, then raise what failed."""
    failure = None
    for user_id in identities:
        try:
            get_video_provider().remove_participant(room_ref, user_id)
        except Exception as exc:
            failure = failure or exc
    if failure is not None:
        raise failure


def clear_denials(participants) -> int:
    """Take back the refusals in this ``RoomParticipant`` queryset.

    For a mistake: the person counts as somebody who left, so the room's own rules
    decide their next join. Returns how many rows changed.
    """
    return participants.filter(status=ParticipantStatus.DENIED).update(
        status=ParticipantStatus.LEFT, left_at=timezone.now()
    )


def _waiting(room: Room, participant_id) -> RoomParticipant | None:
    try:
        pid = participant_id if isinstance(participant_id, _uuid.UUID) else _uuid.UUID(
            str(participant_id)
        )
    except (ValueError, TypeError, AttributeError):
        return None
    return (
        RoomParticipant.objects.select_related("user")
        .filter(room=room, id=pid, status=ParticipantStatus.WAITING)
        .first()
    )


# ── Recording egress (seam) ─────────────────────────────────────────────────


def start_egress(room: Room, storage_key: str) -> str:
    """Proxy the provider's recording start. Returns the provider egress id.
    The host owns the storage_key (e.g. a stapel-recordings upload session)."""
    return get_video_provider().start_room_egress(
        room.provider_room_ref or room.join_code, storage_key
    )


def stop_egress(egress_id: str) -> None:
    get_video_provider().stop_room_egress(egress_id)


def handle_webhook(body: bytes, auth_header: str) -> dict:
    """Verify + decode a provider webhook and run the handler for its event type.

    Returns the normalized provider dict. Raises VideoProviderError on a bad
    signature — the view maps that to a 400.

    Dispatch is a merge registry (``stapel_video.webhooks``), not the
    ``if egress_ended`` this used to be. That branch was the reason
    ``participant_joined`` / ``participant_left`` / ``room_finished`` arrived
    at the URL, passed the signature check and were dropped: the only way to
    react to a second event was to fork the ingress or terminate the webhook
    in product code and re-implement verification there.

    An event nothing handles is a 200 with no work — most of what a media
    server sends (track_published, room_started, …) is not addressed to us,
    and answering 4xx would make the provider retry a delivery that was
    perfectly correct.

    A join into a finished call and the media boundary are dealt with after the
    handler and whatever it did (:func:`stapel_video.calls.media_room.close_if_rejoined`,
    :func:`stapel_video.admission.enforce_on_join`). An error of the handler is the
    one raised; ``RemovalFailed`` is raised only when the handler succeeded, so a
    caller that answers it instead of raising keeps what the handler wrote.
    """
    from .admission import RemovalFailed, enforce_on_join
    from .calls.media_room import close_if_rejoined
    from .providers import VideoProviderError
    from .webhooks import get_webhook_handler

    try:
        parsed = get_video_provider().parse_webhook(body, auth_header)
    except VideoProviderError:
        record_rejected()
        raise
    record_accepted()
    handler = get_webhook_handler(parsed.get("event") or "")
    try:
        if handler is not None:
            handler(parsed)
    except Exception:
        close_if_rejoined(parsed)
        try:
            enforce_on_join(parsed)
        except RemovalFailed:
            logger.exception("video: a refused participant was not removed")
        raise
    close_if_rejoined(parsed)
    enforce_on_join(parsed)
    return parsed
