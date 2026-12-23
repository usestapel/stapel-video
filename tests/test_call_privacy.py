"""A call belongs to two people: what one of them takes away, and what stays."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from django.urls import reverse
from django.utils import timezone as dj_timezone

from stapel_video.actions import handle_user_merged
from stapel_video.calls.models import Call, CallState
from stapel_video.erasure import erase_subject
from stapel_video.gdpr import VideoGDPRProvider
from stapel_video.models import ParticipantSpan, ParticipantStatus, Room, RoomParticipant
from stapel_video.presence import (
    handle_participant_joined,
    handle_participant_left,
    open_span,
    sweep_open_spans,
)
from stapel_video.tests.fakeprovider import FakeProvider

pytestmark = pytest.mark.django_db

T0 = datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _quiet(settings):
    settings.STAPEL_VIDEO = {**settings.STAPEL_VIDEO, "CALL_THREAD_MESSAGE_FUNCTION": ""}


@pytest.fixture
def third(django_user_model):
    return django_user_model.objects.create_user(username="carol", password="x")


@pytest.fixture
def frames(monkeypatch):
    sent = []
    monkeypatch.setattr(
        "stapel_video.calls.services.notify_user",
        lambda user_id, type, payload: sent.append((str(user_id), type)),
    )
    return sent


def _call(caller, callee, state=CallState.ENDED, **extra):
    now = dj_timezone.now()
    call = Call.objects.create(**{
        "caller": caller, "callee": callee, "state": state,
        "room_name": f"call-{Call.objects.count()}", "thread_key": "conv-1",
        "client_call_id": "key", "caller_session": "tab-a", "answered_session": "tab-b",
        "answered_at": now - timedelta(seconds=90),
        "ended_at": now if state == CallState.ENDED else None, **extra,
    })
    call.refresh_from_db()
    return call


def _kept(call):
    call.refresh_from_db()
    return (call.thread_key, call.room_name, call.started_at, call.answered_at,
            call.ended_at, call.state, call.end_reason, call.media)


# ── Erasure ────────────────────────────────────────────────────────────────


def test_erasing_the_caller_leaves_the_callee_the_call(user, other_user):
    call = _call(user, other_user)
    before = _kept(call)
    assert erase_subject("account", str(user.pk))["calls"] == 1
    assert _kept(call) == before
    assert (call.caller_id, call.caller_session, call.client_call_id) == (None,) * 3
    assert (call.callee_id, call.answered_session) == (other_user.pk, "tab-b")


def test_erasing_the_callee_leaves_the_caller_the_call(user, other_user):
    call = _call(user, other_user)
    before = _kept(call)
    erase_subject("account", str(other_user.pk))
    assert _kept(call) == before
    assert (call.callee_id, call.answered_session) == (None, None)
    assert (call.caller_id, call.caller_session, call.client_call_id) == (
        user.pk, "tab-a", "key"
    )


def test_a_call_both_have_left_is_deleted(
    user, other_user, third, django_capture_on_commit_callbacks
):
    _call(user, other_user)
    others = _call(other_user, third, client_call_id=None)
    with django_capture_on_commit_callbacks(execute=True):
        erase_subject("account", user.pk)
        assert erase_subject("account", other_user.pk)["calls"] == 2
    assert [c.pk for c in Call.objects.all()] == [others.pk]


def test_erasing_twice_changes_nothing_more(user, other_user):
    call = _call(user, other_user)
    erase_subject("account", user.pk)
    before = _kept(call)
    assert erase_subject("account", user.pk)["calls"] == 0
    assert _kept(call) == before and call.callee_id == other_user.pk


@pytest.mark.parametrize("state", [CallState.RINGING, CallState.ACCEPTED])
def test_a_live_call_is_ended_first(
    user, other_user, state, frames, django_capture_on_commit_callbacks
):
    call = _call(user, other_user, state)
    with django_capture_on_commit_callbacks(execute=True):
        erase_subject("account", user.pk)
    call.refresh_from_db()
    assert (call.state, call.caller_id) == (CallState.ENDED, None)
    assert (str(other_user.pk), "call.ended") in frames
    assert FakeProvider.deletions == [call.room_name]
    assert call.media_closed_at is not None


def test_deleting_the_account_row_forgets_the_same(user, other_user):
    """A host that deletes the user before any erasure arrives."""
    made, received = _call(user, other_user), _call(other_user, user)
    user.delete()
    made.refresh_from_db()
    received.refresh_from_db()
    assert (made.caller_id, made.caller_session, made.client_call_id) == (None,) * 3
    assert made.answered_session == "tab-b"
    assert (received.callee_id, received.answered_session) == (None, None)
    assert (received.caller_session, received.client_call_id) == ("tab-a", "key")


def test_the_anonymizing_path_covers_calls(user, other_user):
    call = _call(user, other_user)
    VideoGDPRProvider().anonymize(user.pk)
    call.refresh_from_db()
    assert call.caller_id is None and call.caller_session is None


# ── What the other party still sees ────────────────────────────────────────


def test_the_api_still_serves_the_call_to_the_other_party(api_client, user, other_user):
    call = _call(user, other_user)
    erase_subject("account", user.pk)
    api_client.force_authenticate(user=other_user)
    resp = api_client.get(reverse("video-call-detail", args=[call.pk]))
    assert resp.status_code == 200
    assert (resp.data["caller_id"], resp.data["callee_id"]) == ("", str(other_user.pk))
    hangup = api_client.post(reverse("video-call-hangup", args=[call.pk]), {}, format="json")
    assert hangup.status_code == 200


def test_a_live_call_with_a_party_gone_can_still_end(
    api_client, user, other_user, frames, notifications_off
):
    """Whatever took the reference away."""
    call = _call(user, other_user, CallState.RINGING, answered_at=None)
    Call.objects.update(caller=None)
    api_client.force_authenticate(user=other_user)
    assert api_client.get(reverse("video-call-active")).data["call"]["caller_id"] == ""
    Call.objects.update(started_at=T0)
    assert api_client.get(reverse("video-call-active")).data["call"] is None
    call.refresh_from_db()
    assert call.state == CallState.MISSED
    assert {to for to, _type in frames} == {str(other_user.pk)}
    assert notifications_off == [("call.missed", str(other_user.pk), "", "")]


@pytest.fixture
def notifications_off(monkeypatch):
    sent = []

    def _request(type, *, user_id, variables, **options):
        sent.append((type, user_id, variables["caller_id"], variables["caller_name"]))
        return True

    monkeypatch.setattr("stapel_core.notifications.request_notification", _request)
    return sent


def test_nobody_rings_or_misses_a_deleted_account(user, other_user, frames, notifications_off):
    from stapel_video.calls.services import expire_call

    call = _call(user, other_user, CallState.RINGING, answered_at=None)
    Call.objects.update(callee=None)
    call.refresh_from_db()
    assert expire_call(call)
    assert notifications_off == []
    assert [to for to, _type in frames] == [str(user.pk)]


def test_a_gone_party_opens_no_door(user, other_user):
    from stapel_video.admission import admitted_by_rows
    from stapel_video.providers.base import MediaGrant

    call = _call(user, other_user, CallState.ACCEPTED)
    user.delete()
    for identity, stated in (("None_x", None), ("None_x", "None"), (f"{user.pk}_x", None)):
        assert admitted_by_rows(MediaGrant(call.room_name, identity, stated)) is False


# ── Export ─────────────────────────────────────────────────────────────────


def test_each_party_exports_their_own_side(user, other_user):
    _call(user, other_user)
    (made,) = VideoGDPRProvider().export(user.pk)["calls"]
    (received,) = VideoGDPRProvider().export(other_user.pk)["calls"]
    assert (made["role"], made["other_party"]) == ("caller", str(other_user.pk))
    assert (made["client_call_id"], made["client_session_id"]) == ("key", "tab-a")
    assert (received["role"], received["other_party"]) == ("callee", str(user.pk))
    assert received["client_session_id"] == "tab-b"
    assert "client_call_id" not in received
    assert "tab-a" not in str(received) and "tab-b" not in str(made)
    assert made["duration_seconds"] == received["duration_seconds"] == 90


def test_an_erased_party_is_a_deleted_user_in_the_others_export(user, other_user):
    _call(user, other_user)
    erase_subject("account", user.pk)
    (received,) = VideoGDPRProvider().export(other_user.pk)["calls"]
    assert received["other_party"] == "deleted user"
    assert str(user.pk) not in str(received)
    assert VideoGDPRProvider().export(user.pk)["calls"] == []


# ── The meter's connection ids ─────────────────────────────────────────────


def _event(user, at=T0, left=None):
    return {
        "event_ts": left or at, "room": {"name": "room-1"},
        "participant": {"identity": f"{user.pk}_tab", "user_id": str(user.pk),
                        "connection_id": "tab", "joined_at": at, "scope_key": None},
    }


def _raw(user):
    return ParticipantSpan.objects.filter(connection_id="tab") | (
        ParticipantSpan.objects.filter(user_id=str(user.pk))
    )


def test_the_connection_id_goes_with_the_person(user, other_user):
    handle_participant_joined(_event(user))
    open_span(room_key="room-2", user_id=str(other_user.pk), connection_id="theirs",
              joined_at=T0)
    assert erase_subject("account", user.pk)["presence_spans"] == 1
    assert not _raw(user).exists()
    assert ParticipantSpan.objects.filter(connection_id="theirs").exists()


@pytest.mark.parametrize("closed", [True, False])
def test_a_late_event_does_not_bring_the_person_back(user, closed):
    left = T0 + timedelta(minutes=5)
    handle_participant_joined(_event(user))
    if closed:
        handle_participant_left(_event(user, left=left))
    erase_subject("account", user.pk)
    handle_participant_joined(_event(user))
    handle_participant_left(_event(user, left=left))
    span = ParticipantSpan.objects.get()
    assert span.left_at == left
    assert not _raw(user).exists()


def test_the_sweeper_still_recognises_an_erased_connection(user):
    handle_participant_joined(_event(user))
    erase_subject("account", user.pk)
    FakeProvider.live = {"room-1": [
        # The roster and the event may stamp the join a second apart.
        {"identity": f"{user.pk}_tab", "joined_at": int(T0.timestamp()) + 1}
    ]}
    result = sweep_open_spans()
    assert (result["confirmed"], result["closed"], result["opened"]) == (1, 0, 0)
    assert ParticipantSpan.objects.count() == 1


def test_a_span_erased_by_an_earlier_release_is_finished(user):
    from stapel_video.presence import pseudonymize_user

    handle_participant_joined(_event(user))
    pseudonymize_user(user.pk)
    ParticipantSpan.objects.update(connection_id="tab")
    assert pseudonymize_user(user.pk) == 0
    assert not _raw(user).exists()


# ── Merge ──────────────────────────────────────────────────────────────────


def _merge(guest, survivor):
    handle_user_merged(SimpleNamespace(event_id="evt", payload={
        "from_user_id": str(guest.pk), "into_user_id": str(survivor.pk),
    }))


def test_a_merged_guests_calls_follow_the_survivor(user, other_user, third):
    made, received = _call(user, other_user), _call(other_user, user)
    _merge(user, third)
    _merge(user, third)
    user.delete()
    made.refresh_from_db()
    received.refresh_from_db()
    assert (made.caller_id, received.callee_id) == (third.pk, third.pk)
    assert (made.client_call_id, made.caller_session) == ("key", "tab-a")


@pytest.mark.parametrize("state", [CallState.ENDED, CallState.ACCEPTED])
def test_a_call_between_the_two_accounts_goes(
    user, third, state, django_capture_on_commit_callbacks
):
    room = _call(user, third, state).room_name
    with django_capture_on_commit_callbacks(execute=True):
        _merge(user, third)
    assert not Call.objects.exists()
    assert FakeProvider.deletions == [room]


def test_the_survivors_live_call_stands(user, other_user, third, django_user_model, frames):
    fourth = django_user_model.objects.create_user(username="dan", password="x")
    guests = _call(user, other_user, CallState.ACCEPTED)
    own = _call(third, fourth, CallState.ACCEPTED, client_call_id="own")
    _merge(user, third)
    guests.refresh_from_db()
    own.refresh_from_db()
    assert (guests.state, guests.caller_id) == (CallState.ENDED, third.pk)
    assert own.state == CallState.ACCEPTED
    assert (str(other_user.pk), "call.ended") in frames


def test_a_guests_live_call_goes_on_when_the_survivor_has_none(user, other_user, third):
    guests = _call(user, other_user, CallState.ACCEPTED)
    _merge(user, third)
    guests.refresh_from_db()
    assert (guests.state, guests.caller_id) == (CallState.ACCEPTED, third.pk)


def test_a_key_both_accounts_used_stays_with_the_survivor(user, other_user, third):
    guests, own = _call(user, other_user), _call(third, other_user)
    _merge(user, third)
    guests.refresh_from_db()
    own.refresh_from_db()
    assert (guests.client_call_id, own.client_call_id) == (None, "key")
    assert guests.caller_id == third.pk


def test_calls_wait_for_the_survivor_too(user, other_user):
    from stapel_video.actions import MergeTargetNotReady

    call = _call(user, other_user, CallState.ACCEPTED)
    absent = SimpleNamespace(pk="00000000-0000-4000-8000-000000000000")
    with pytest.raises(MergeTargetNotReady):
        _merge(user, absent)
    call.refresh_from_db()
    assert (call.state, call.caller_id) == (CallState.ACCEPTED, user.pk)


def test_one_row_is_left_with_the_survivors_own_admission(user, other_user, third):
    room = Room.objects.create(created_by=other_user, join_code="abc-defg-hij")
    guests = RoomParticipant.objects.create(
        room=room, user=user, status=ParticipantStatus.WAITING
    )
    own = RoomParticipant.objects.create(
        room=room, user=third, status=ParticipantStatus.LEFT, role="host",
        left_at=dj_timezone.now(),
    )
    # Earlier than the guest's, whose row is the one that stays.
    RoomParticipant.objects.filter(pk=own.pk).update(
        joined_at=own.joined_at - timedelta(days=1)
    )
    own.refresh_from_db()
    _merge(user, third)
    row = RoomParticipant.objects.get(room=room)
    assert (row.pk, row.user_id) == (guests.pk, third.pk)
    for name in ("status", "role", "joined_at", "left_at"):
        assert getattr(row, name) == getattr(own, name)


@pytest.mark.parametrize("own", ["admitted", "left", "waiting", "denied"])
def test_a_denial_outlives_the_merge(user, other_user, third, own):
    room = Room.objects.create(created_by=other_user, join_code="abc-defg-hij")
    RoomParticipant.objects.create(room=room, user=user, status=ParticipantStatus.DENIED)
    RoomParticipant.objects.create(room=room, user=third, status=own)
    _merge(user, third)
    assert RoomParticipant.objects.get(room=room).status == ParticipantStatus.DENIED


@pytest.mark.parametrize("host_is_guest", [True, False])
def test_a_host_is_not_shut_out_of_their_own_room(user, third, host_is_guest):
    """One of the two accounts opened the room, the other was refused in it."""
    host, refused = (user, third) if host_is_guest else (third, user)
    room = Room.objects.create(created_by=host, join_code="abc-defg-hij")
    RoomParticipant.objects.create(
        room=room, user=host, status=ParticipantStatus.ADMITTED, role="host"
    )
    RoomParticipant.objects.create(
        room=room, user=refused, status=ParticipantStatus.DENIED
    )
    _merge(user, third)
    row = RoomParticipant.objects.get(room=room)
    assert (row.user_id, row.status, row.role) == (third.pk, "admitted", "host")


@pytest.mark.parametrize("host_is_guest", [True, False])
def test_a_denied_guests_row_does_not_shut_the_host_out(user, third, host_is_guest):
    """The survivor has no row of their own in the room."""
    room = Room.objects.create(
        created_by=user if host_is_guest else third, join_code="abc-defg-hij"
    )
    RoomParticipant.objects.create(room=room, user=user, status=ParticipantStatus.DENIED)
    _merge(user, third)
    row = RoomParticipant.objects.get(room=room)
    assert (row.user_id, row.status, row.role) == (third.pk, "admitted", "host")


def test_a_moved_denial_stays_one_in_somebody_elses_room(user, other_user, third):
    room = Room.objects.create(created_by=other_user, join_code="abc-defg-hij")
    RoomParticipant.objects.create(room=room, user=user, status=ParticipantStatus.DENIED)
    _merge(user, third)
    assert RoomParticipant.objects.get(room=room).status == ParticipantStatus.DENIED


def _removed_during_the_merge(remove):
    """Run *remove* once the merge has read its rows and before it writes them."""
    from django.db import connection

    done = []

    def _wrapper(execute, sql, params, many, context):
        if not done and sql.startswith('UPDATE "video_participantspan"'):
            done.append(True)
            remove()
        return execute(sql, params, many, context)

    return connection.execute_wrapper(_wrapper)


@pytest.mark.parametrize("hosted_by_guest", [False, True])
def test_a_removal_during_the_merge_stands(user, other_user, third, hosted_by_guest):
    room = Room.objects.create(
        created_by=user if hosted_by_guest else other_user, join_code="abc-defg-hij"
    )
    row = RoomParticipant.objects.create(
        room=room, user=user, status=ParticipantStatus.ADMITTED
    )
    denied = RoomParticipant.objects.filter(pk=row.pk)
    with _removed_during_the_merge(lambda: denied.update(status="denied")):
        _merge(user, third)
    row.refresh_from_db()
    assert (row.user_id, row.status) == (third.pk, ParticipantStatus.DENIED)
    assert row.role == ("host" if hosted_by_guest else "guest")


def _in_another_connection(work):
    """Start *work* in a thread with a connection of its own, and come back once it
    waits for a row lock or is done. Returns the thread; ``outcome`` holds what the
    work returned or raised, ``waited`` whether it had to wait."""
    from threading import Event, Thread
    from time import monotonic, sleep

    from django.db import connection, connections

    begun = Event()

    def _run():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                thread.backend = cursor.fetchone()[0]
            begun.set()
            thread.outcome = work()
        except Exception as exc:
            thread.outcome = exc
        finally:
            connections.close_all()

    thread = Thread(target=_run)
    thread.waited = False
    thread.start()
    assert begun.wait(10)
    until = monotonic() + 10
    while thread.is_alive() and not thread.waited and monotonic() < until:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_locks WHERE NOT granted AND pid = %s",
                [thread.backend],
            )
            thread.waited = bool(cursor.fetchone()[0])
        sleep(0.01)
    return thread


def _may_connect(person):
    from stapel_video.admission import admitted_by_rows
    from stapel_video.providers.base import MediaGrant

    return admitted_by_rows(
        MediaGrant("abc-defg-hij", f"{person.pk}_tab", str(person.pk))
    )


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("removed, survivors_own", [
    ("guest", None), ("guest", "admitted"), ("guest", "left"), ("guest", "waiting"),
    ("survivor", "admitted"),
])
def test_a_removal_during_the_merge_ends_with_the_person_out(
    user, other_user, third, removed, survivors_own
):
    """Two connections. The guest's row moves to the surviving account, or both have
    one and a single row is left."""
    from stapel_video import services

    FakeProvider.removals = []
    room = Room.objects.create(created_by=other_user, join_code="abc-defg-hij")
    RoomParticipant.objects.create(room=room, user=user, status=ParticipantStatus.ADMITTED)
    if survivors_own:
        RoomParticipant.objects.create(room=room, user=third, status=survivors_own)
    target = user if removed == "guest" else third
    started = []

    def _begin():
        started.append(_in_another_connection(
            lambda: services.remove_participant(room, target.pk)
        ))

    with _removed_during_the_merge(_begin):
        _merge(user, third)
    (removal,) = started
    removal.join(10)
    row = RoomParticipant.objects.get(room=room)
    assert (row.user_id, row.status) == (third.pk, ParticipantStatus.DENIED)
    # What the caller is told is the row that keeps the person out.
    told = removal.outcome
    assert (told.pk, told.user_id, told.status) == (row.pk, third.pk, "denied")
    assert not _may_connect(user) and not _may_connect(third)
    assert {who for _, who in FakeProvider.removals} == {str(target.pk), str(third.pk)}
    # The merge holds the rows it has read until it commits.
    assert removal.waited


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_a_removal_that_loses_the_row_and_the_account_says_so(user, other_user):
    """The account goes, with its row, while the removal waits for that row."""
    from django.db import transaction

    from stapel_video import services

    FakeProvider.removals = []
    room = Room.objects.create(created_by=other_user, join_code="abc-defg-hij")
    RoomParticipant.objects.create(room=room, user=user, status=ParticipantStatus.ADMITTED)
    gone = user.pk
    with transaction.atomic():
        user.delete()
        removal = _in_another_connection(
            lambda: services.remove_participant(room, gone)
        )
    removal.join(10)
    assert removal.waited
    assert isinstance(removal.outcome, services.RemovalNotStored)
    assert FakeProvider.removals == [("abc-defg-hij", str(gone))]


def test_two_spellings_of_one_id_are_no_merge(user, other_user):
    room = Room.objects.create(created_by=other_user, join_code="abc-defg-hij")
    RoomParticipant.objects.create(room=room, user=user, status=ParticipantStatus.ADMITTED)
    handle_user_merged(SimpleNamespace(event_id="evt", payload={
        "from_user_id": str(user.pk), "into_user_id": f" {user.pk}".upper().strip(),
    }))
    assert RoomParticipant.objects.filter(room=room, user=user).exists()


# ── The user row deleted without an erasure ────────────────────────────────


@pytest.mark.parametrize("by_queryset", [True, False])
def test_deleting_the_account_row_ends_a_live_call(
    api_client, user, other_user, frames, django_user_model, by_queryset,
    django_capture_on_commit_callbacks,
):
    call = _call(user, other_user, CallState.RINGING, answered_at=None)
    with django_capture_on_commit_callbacks(execute=True):
        if by_queryset:
            django_user_model.objects.filter(pk=user.pk).delete()
        else:
            user.delete()
    call.refresh_from_db()
    assert (call.state, call.caller_id) == (CallState.ENDED, None)
    assert FakeProvider.deletions == [call.room_name]
    assert (str(other_user.pk), "call.ended") in frames
    api_client.force_authenticate(user=other_user)
    accept = api_client.post(reverse("video-call-accept", args=[call.pk]), {}, format="json")
    assert accept.status_code == 409


def test_deleting_both_account_rows_deletes_the_call(
    user, other_user, django_capture_on_commit_callbacks
):
    _call(user, other_user)
    user.delete()
    assert Call.objects.exists()
    with django_capture_on_commit_callbacks(execute=True):
        other_user.delete()
    assert not Call.objects.exists()


def test_an_account_loaded_as_a_proxy_is_the_same_account(
    user, other_user, django_user_model
):
    class Staff(django_user_model):
        class Meta:
            proxy = True
            app_label = "users"

    call = _call(user, other_user, CallState.ACCEPTED)
    Staff.objects.get(pk=user.pk).delete()
    call.refresh_from_db()
    assert (call.state, call.caller_id) == (CallState.ENDED, None)


def test_other_models_keep_their_fast_deletion():
    """Django loads every row of a model whose deletion somebody listens to."""
    from django.db.models.signals import pre_delete

    assert not pre_delete.has_listeners(ParticipantSpan)


# ── The media room that is still there when both are gone ──────────────────


def _both_leave(how, user, other_user):
    if how == "rows":
        type(user).objects.filter(pk__in=(user.pk, other_user.pk)).delete()
    elif how == "erased":
        erase_subject("account", user.pk)
        erase_subject("account", other_user.pk)
    else:
        _merge(user, other_user)


@pytest.mark.parametrize("how", ["rows", "erased", "merged"])
def test_the_room_of_a_call_nobody_is_left_in_is_deleted_until_it_is_gone(
    user, other_user, monkeypatch, django_capture_on_commit_callbacks, how
):
    from stapel_video.calls.sweeper import sweep_calls

    def _down(self, room):
        raise RuntimeError("the media server is down")

    ids = (user.pk, other_user.pk)
    call = _call(user, other_user, CallState.ACCEPTED, scope_key="tenant")
    # Older than the sweep looks back for a call somebody is left in.
    Call.objects.update(started_at=dj_timezone.now() - timedelta(days=30))
    with monkeypatch.context() as patched:
        patched.setattr(FakeProvider, "delete_room", _down)
        with django_capture_on_commit_callbacks(execute=True):
            _both_leave(how, user, other_user)
    row = Call.objects.get()
    assert (row.room_name, row.state) == (call.room_name, CallState.ENDED)
    assert (row.caller_id, row.callee_id, row.caller_session, row.answered_session,
            row.client_call_id, row.thread_key, row.scope_key) == (None,) * 5 + ("", "")
    for uid in ids:
        assert VideoGDPRProvider().export(uid)["calls"] == []
        assert erase_subject("account", uid)["calls"] == 0

    assert sweep_calls(now=row.media_retry_at + timedelta(seconds=1))["rooms_deleted"] == 1
    assert FakeProvider.deletions == [call.room_name]
    assert not Call.objects.exists()


def test_a_provider_that_deletes_no_rooms_keeps_no_row(user, other_user, monkeypatch):
    from stapel_video.providers import VideoProvider

    monkeypatch.setattr(FakeProvider, "delete_room", VideoProvider.delete_room)
    _call(user, other_user)
    _both_leave("erased", user, other_user)
    assert not Call.objects.exists()


def test_a_deletion_that_is_only_previewed_ends_nothing(user, other_user, frames):
    """The admin collects what a deletion would take before it asks."""
    from django.contrib.admin.utils import NestedObjects

    call = _call(user, other_user, CallState.RINGING, answered_at=None)
    NestedObjects(using="default").collect([user])
    call.refresh_from_db()
    assert call.state == CallState.RINGING and frames == []


# ── Nobody is called "None" ────────────────────────────────────────────────


def test_an_empty_field_is_null_in_the_export(user, other_user):
    _call(user, other_user, CallState.RINGING, answered_at=None, client_call_id=None,
          caller_session=None, answered_session=None)
    handle_participant_joined(_event(user))
    export = VideoGDPRProvider().export(user.pk)
    (made,) = export["calls"]
    for name in ("answered_at", "ended_at", "client_session_id", "client_call_id"):
        assert made[name] is None
    assert export["presence_spans"][0]["left_at"] is None
    assert "None" not in str([v for v in made.values() if v is not None])


def test_a_party_who_went_while_it_was_placed_is_not_called_none(
    settings, user, other_user, monkeypatch
):
    from stapel_video.calls import services
    from stapel_video.calls.notify import incoming_url, push_ring

    settings.STAPEL_VIDEO = {
        **settings.STAPEL_VIDEO, "CALL_INCOMING_URL": "/call/{call_id}?from={caller_id}",
    }
    asked, frames = [], []
    monkeypatch.setattr(
        "stapel_core.notifications.request_notification",
        lambda type, **kwargs: asked.append(kwargs) or True,
    )
    monkeypatch.setattr(
        services, "notify_user", lambda user_id, type, payload: frames.append(payload)
    )
    call = _call(user, other_user, CallState.RINGING, answered_at=None)
    call.caller = None
    services._ring(call)
    assert frames[0]["caller_id"] == "" and asked
    assert "None" not in str(asked + frames)
    assert incoming_url(call).endswith("?from=")
    asked.clear()
    Call.objects.update(callee=None, rung_at=None)
    call.refresh_from_db()
    push_ring(call)
    assert asked == []


# ── People, not recorders ──────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["egress", "agent", "ingress"])
def test_a_recorder_that_leaves_ends_no_call(client, user, other_user, kind):
    """Nor is it counted as somebody who was there."""
    call = _call(user, other_user, CallState.ACCEPTED, answered_at=T0)
    for event in ("participant_joined", "participant_left"):
        assert _hook(client, call.room_name, event, "EG_recorder", kind).status_code == 200
    call.refresh_from_db()
    assert call.state == CallState.ACCEPTED
    assert not ParticipantSpan.objects.exists()


def test_the_meter_takes_no_recorder_from_a_hosts_own_handler(user):
    """A host that ends webhooks itself calls the presence handlers directly."""
    event = _event(user)
    event["participant"]["kind"] = "egress"
    handle_participant_joined(event)
    handle_participant_left(event)
    assert not ParticipantSpan.objects.exists()


@pytest.mark.parametrize("kind", ["standard", "sip", "other", None])
def test_a_person_who_leaves_does(client, user, other_user, kind):
    """A provider that reports no kind reports people."""
    call = _call(user, other_user, CallState.ACCEPTED, answered_at=T0)
    _hook(client, call.room_name, "participant_left", f"{user.pk}_tab", kind)
    call.refresh_from_db()
    assert call.state == CallState.ENDED
    assert ParticipantSpan.objects.count() == 1


def test_a_recorder_does_not_stand_in_for_a_party(user, other_user):
    from stapel_video.calls.sweeper import sweep_calls

    call = _call(user, other_user, CallState.ACCEPTED, answered_at=T0)
    Call.objects.update(answered_at=dj_timezone.now() - timedelta(minutes=5))
    FakeProvider.live = {call.room_name: [
        {"identity": f"{user.pk}_tab", "kind": "standard"},
        {"identity": "EG_recorder", "kind": "egress"},
    ]}
    assert sweep_calls()["reconciled"] == 1


def test_the_presence_sweep_counts_people(user):
    handle_participant_joined(_event(user))
    open_span(room_key="room-1", user_id="EG", connection_id="old-recorder", joined_at=T0)
    FakeProvider.live = {"room-1": [
        {"identity": f"{user.pk}_tab", "joined_at": int(T0.timestamp()), "kind": "standard"},
        {"identity": "EG_recorder", "joined_at": int(T0.timestamp()), "kind": "egress"},
        {"identity": "EG_old-recorder", "joined_at": int(T0.timestamp()), "kind": "egress"},
    ]}
    result = sweep_open_spans()
    assert (result["confirmed"], result["opened"], result["closed"]) == (1, 0, 1)


def test_a_recorder_does_not_keep_somebody_in_a_room(user, other_user):
    from stapel_video.services import _still_connected

    room = Room.objects.create(created_by=user, join_code="abc-defg-hij")
    row = {"identity": f"{other_user.pk}_x", "kind": "egress"}
    FakeProvider.live = {room.join_code: [row]}
    assert not _still_connected(room, other_user)
    FakeProvider.live = {room.join_code: [{**row, "kind": "standard"}]}
    assert _still_connected(room, other_user)


def _hook(client, room, event, identity, kind):
    import json

    return client.post(
        "/video/api/v1/webhook",
        data=json.dumps({
            "event": event, "created_at": int(T0.timestamp()) + 60, "room": {"name": room},
            "participant": {
                "identity": identity, "joined_at": int(T0.timestamp()), "kind": kind,
            },
        }),
        content_type="application/json", HTTP_AUTHORIZATION="signed",
    )
