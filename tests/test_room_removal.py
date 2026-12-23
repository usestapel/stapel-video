"""Removing somebody from a room, coming back to one, and the way out of a mistake."""
from datetime import timedelta

import pytest
from django.db import IntegrityError
from django.db.models import F
from django.utils import timezone

from stapel_video import services
from stapel_video.models import ParticipantStatus, Room, RoomParticipant
from stapel_video.presence import open_span
from stapel_video.providers import VideoProviderError
from stapel_video.providers.base import MediaGrant
from stapel_video.tests.fakeprovider import FakeProvider

pytestmark = pytest.mark.django_db

ROOM = "abc-defg-hij"


@pytest.fixture(autouse=True)
def _clean():
    FakeProvider.removals = []
    yield
    FakeProvider.removals = []


@pytest.fixture
def room(user):
    return Room.objects.create(created_by=user, join_code=ROOM, provider_room_ref=ROOM)


@pytest.fixture
def seated(room, other_user):
    return RoomParticipant.objects.create(
        room=room, user=other_user, status=ParticipantStatus.ADMITTED
    )


def _status(participant):
    participant.refresh_from_db()
    return participant.status


def _may_connect(person):
    from stapel_video.admission import admitted_by_rows

    return admitted_by_rows(
        MediaGrant(room=ROOM, identity=f"{person.pk}_tab", user_id=str(person.pk))
    )


def _join(api_client, person):
    api_client.force_authenticate(user=person)
    return api_client.post(f"/video/api/v1/rooms/{ROOM}/join", {}, format="json")


# ── Removal ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("before", ["admitted", "left", "waiting", "denied"])
def test_a_removed_person_cannot_connect_or_join_again(
    api_client, room, seated, other_user, before, django_capture_on_commit_callbacks
):
    RoomParticipant.objects.update(status=before)
    with django_capture_on_commit_callbacks(execute=True):
        assert services.remove_participant(room, other_user.pk).status == "denied"
    assert _status(seated) == ParticipantStatus.DENIED
    assert FakeProvider.removals == [(ROOM, str(other_user.pk))]
    assert not _may_connect(other_user)
    assert _join(api_client, other_user).status_code == 403


def test_the_mark_is_committed_before_the_disconnect(
    room, seated, other_user, django_capture_on_commit_callbacks
):
    """Disconnected first, a client that retries at once would be let back in."""
    with django_capture_on_commit_callbacks(execute=False) as waiting:
        services.remove_participant(room, other_user.pk)
    assert FakeProvider.removals == [] and waiting
    assert _status(seated) == ParticipantStatus.DENIED


def test_a_disconnect_that_failed_is_reported_and_can_be_repeated(
    room, seated, other_user, monkeypatch, django_capture_on_commit_callbacks
):
    def _down(self, ref, user_id):
        raise VideoProviderError("media server unreachable")

    with monkeypatch.context() as patch:
        patch.setattr(FakeProvider, "remove_participant", _down)
        with pytest.raises(VideoProviderError):
            with django_capture_on_commit_callbacks(execute=True):
                services.remove_participant(room, other_user.pk)
    assert _status(seated) == ParticipantStatus.DENIED
    with django_capture_on_commit_callbacks(execute=True):
        services.remove_participant(room, other_user.pk)
    assert FakeProvider.removals == [(ROOM, str(other_user.pk))]


def test_somebody_without_a_row_is_refused_from_then_on(
    api_client, room, other_user, django_capture_on_commit_callbacks
):
    """They may have joined with a token the host minted itself."""
    Room.objects.update(access_level="public")
    for times in (1, 2):
        with django_capture_on_commit_callbacks(execute=True):
            # Refused, but nobody who held a place here is out: that is not said.
            assert services.remove_participant(room, other_user.pk) is None
        assert FakeProvider.removals == [(ROOM, str(other_user.pk))] * times
        assert RoomParticipant.objects.get(room=room).status == ParticipantStatus.DENIED
    assert _join(api_client, other_user).status_code == 403


@pytest.mark.parametrize("both_had_rows", [False, True])
@pytest.mark.parametrize("user_row_kept", [True, False])
def test_an_id_absorbed_before_the_removal_is_not_reported_as_removed(
    room, seated, other_user, django_user_model, django_capture_on_commit_callbacks,
    both_had_rows, user_row_kept,
):
    """The person goes on under the surviving account, which the participants list
    shows; removing that one is what puts them out."""
    survivor = django_user_model.objects.create_user(username="carol", password="x")
    if both_had_rows:
        RoomParticipant.objects.create(
            room=room, user=survivor, status=ParticipantStatus.ADMITTED
        )
    absorbed = other_user.pk
    _merged(other_user, survivor)
    if not user_row_kept:
        django_user_model.objects.filter(pk=absorbed).delete()
    for _ in range(2):
        with django_capture_on_commit_callbacks(execute=True):
            assert services.remove_participant(room, absorbed) is None
    assert set(FakeProvider.removals) == {(ROOM, str(absorbed))}
    (listed,) = services.participants_queryset(room)
    assert (listed.user_id, listed.status) == (survivor.pk, ParticipantStatus.ADMITTED)
    told = services.remove_participant(room, listed.user_id)
    assert (told.pk, told.status) == (listed.pk, ParticipantStatus.DENIED)
    assert not _may_connect(survivor)


def test_an_id_that_is_nobodys_is_only_disconnected(
    room, django_capture_on_commit_callbacks
):
    nobody = "00000000-0000-4000-8000-000000000000"
    with django_capture_on_commit_callbacks(execute=True):
        assert services.remove_participant(room, nobody) is None
    assert FakeProvider.removals == [(ROOM, nobody)]
    assert not RoomParticipant.objects.exists()


def test_a_removal_opens_no_view_into_the_room(api_client, room, other_user):
    """The row that refuses somebody is not a membership."""
    services.remove_participant(room, other_user.pk)
    api_client.force_authenticate(user=other_user)
    assert api_client.get(f"/video/api/v1/rooms/{ROOM}/participants").status_code == 403

    from stapel_video.consumers import _is_member

    assert not _is_member(other_user.pk, ROOM)


def test_a_waiting_guest_is_told(room, seated, other_user, monkeypatch):
    frames = []
    monkeypatch.setattr(services, "notify_lobby", lambda *args: frames.append(args[1]))
    services.remove_participant(room, other_user.pk)
    assert frames == []
    RoomParticipant.objects.update(status=ParticipantStatus.WAITING)
    services.remove_participant(room, other_user.pk)
    assert frames == ["lobby.denied"]


def _before_the_mark(meanwhile, once=True):
    """Run *meanwhile* once the removal has read the row and before it writes it."""
    from django.db import connection

    done = []

    def _wrapper(execute, sql, params, many, context):
        if not (done and once) and sql.startswith('UPDATE "video_roomparticipant"'):
            done.append(True)
            meanwhile()
        return execute(sql, params, many, context)

    return connection.execute_wrapper(_wrapper)


def test_a_row_that_went_away_is_written_again(
    room, seated, other_user, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        with _before_the_mark(lambda: seated.delete()):
            told = services.remove_participant(room, other_user.pk)
    row = RoomParticipant.objects.get(room=room)
    assert (row.user_id, row.status) == (other_user.pk, "denied")
    assert told is None  # the place they held went away by itself
    assert FakeProvider.removals == [(ROOM, str(other_user.pk))]


def test_a_refusal_stamped_at_the_instant_of_its_row_is_not_a_removal(room, other_user):
    """A coarse clock can give ``left_at`` and ``joined_at`` the same value: the
    row is still only a refusal."""
    assert services.remove_participant(room, other_user.pk) is None
    RoomParticipant.objects.update(left_at=F("joined_at"))
    assert services.remove_participant(room, other_user.pk) is None
    assert not services.participants_queryset(room).exists()


def _insert_fails_once(monkeypatch, meanwhile=lambda: None):
    """The first ``get_or_create`` of a participant row raises ``IntegrityError``."""
    original = RoomParticipant.objects.get_or_create
    calls = []

    def _failing(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            meanwhile()
            raise IntegrityError("the account went")
        return original(*args, **kwargs)

    monkeypatch.setattr(RoomParticipant.objects, "get_or_create", _failing)


def test_a_refusal_whose_insert_failed_is_tried_again(
    room, other_user, monkeypatch, django_capture_on_commit_callbacks
):
    _insert_fails_once(monkeypatch)
    with django_capture_on_commit_callbacks(execute=True):
        assert services.remove_participant(room, other_user.pk) is None
    assert RoomParticipant.objects.get(room=room).status == ParticipantStatus.DENIED
    assert FakeProvider.removals == [(ROOM, str(other_user.pk))]


def test_an_account_that_goes_before_the_refusal_is_stored_is_no_success(
    room, other_user, monkeypatch
):
    gone = other_user.pk
    _insert_fails_once(monkeypatch, meanwhile=other_user.delete)
    with pytest.raises(services.RemovalNotStored):
        services.remove_participant(room, gone)
    assert FakeProvider.removals == [(ROOM, str(gone))]


@pytest.mark.parametrize("media_server_down", [False, True])
def test_a_removal_that_cannot_be_stored_is_no_success(
    room, seated, other_user, monkeypatch, media_server_down
):
    """The connection is cut all the same, and at once: no commit is coming."""
    asked = []

    def _remove(self, ref, user_id):
        asked.append((ref, user_id))
        if media_server_down:
            raise VideoProviderError("media server unreachable")

    monkeypatch.setattr(FakeProvider, "remove_participant", _remove)
    rows = RoomParticipant.objects.all()
    with _before_the_mark(lambda: rows.delete(), once=False):
        with pytest.raises(services.RemovalNotStored):
            services.remove_participant(room, other_user.pk)
    assert asked == [(ROOM, other_user.pk)]
    # The remedy is to ask again.
    services.remove_participant(room, other_user.pk)
    assert RoomParticipant.objects.get(room=room).status == ParticipantStatus.DENIED


def test_both_identities_are_disconnected_even_if_one_fails(
    room, seated, user, other_user, monkeypatch, django_capture_on_commit_callbacks
):
    asked = []

    def _down(self, ref, user_id):
        asked.append(str(user_id))
        raise VideoProviderError("media server unreachable")

    monkeypatch.setattr(FakeProvider, "remove_participant", _down)
    moved = RoomParticipant.objects.filter(pk=seated.pk)
    with pytest.raises(VideoProviderError):
        with django_capture_on_commit_callbacks(execute=True):
            with _before_the_mark(lambda: moved.update(user_id=user.pk)):
                services.remove_participant(room, other_user.pk)
    assert asked == [str(other_user.pk), str(user.pk)]
    assert _status(seated) == ParticipantStatus.DENIED


# ── A merge or an erasure while somebody joins ─────────────────────────────


def _merged(user, into, own=None):
    from types import SimpleNamespace

    from stapel_video.actions import handle_user_merged

    handle_user_merged(SimpleNamespace(event_id="evt", payload={
        "from_user_id": str(user.pk), "into_user_id": str(into.pk),
    }))


@pytest.mark.parametrize("meanwhile", ["moved", "duplicate", "erased"])
@pytest.mark.parametrize("before", ["left", "waiting"])
def test_a_join_whose_row_went_away_can_be_repeated(
    api_client, room, seated, other_user, django_user_model, monkeypatch, before, meanwhile
):
    from stapel_video.erasure import erase_subject

    survivor = django_user_model.objects.create_user(username="carol", password="x")
    if meanwhile == "duplicate":
        RoomParticipant.objects.create(room=room, user=survivor, status=before)
    RoomParticipant.objects.update(status=before)
    Room.objects.update(admit_required=False)
    with monkeypatch.context() as patch:
        real = services._should_auto_admit

        def _racing(*args):
            if meanwhile == "erased":
                erase_subject("account", other_user.pk)
            else:
                _merged(other_user, survivor)
            return real(*args)

        patch.setattr(services, "_should_auto_admit", _racing)
        resp = _join(api_client, other_user)
    assert resp.status_code == 409
    assert resp.data["localizable_error"] == "error.409.video_join_interrupted"
    # Nobody else was let in on the strength of this join.
    rows = RoomParticipant.objects.filter(room=room)
    assert list(rows.values_list("user_id", "status")) == (
        [] if meanwhile == "erased" else [(survivor.pk, before)]
    )
    assert FakeProvider.mints == []
    assert _join(api_client, other_user).data["token"]


@pytest.mark.django_db(transaction=True)
def test_a_first_join_of_an_account_that_goes_meanwhile(
    api_client, room, other_user, monkeypatch
):
    def _racing(*args):
        type(other_user).objects.filter(pk=other_user.pk).delete()
        return True

    monkeypatch.setattr(services, "_should_auto_admit", _racing)
    assert _join(api_client, other_user).status_code == 409


def test_the_host_does_not_admit_whoever_the_row_went_to(
    room, seated, user, other_user, monkeypatch
):
    RoomParticipant.objects.update(status=ParticipantStatus.WAITING)
    waiting = services._waiting(room, seated.pk)
    RoomParticipant.objects.update(user=user)
    monkeypatch.setattr(services, "_waiting", lambda *args: waiting)
    assert services.admit_participant(room, seated.pk) is None
    assert _status(seated) == ParticipantStatus.WAITING


def _removed_meanwhile(monkeypatch, name):
    """The removal lands between the read of the row and the write."""
    real = getattr(services, name)

    def _racing(*args, **kwargs):
        RoomParticipant.objects.update(status=ParticipantStatus.DENIED)
        return real(*args, **kwargs)

    monkeypatch.setattr(services, name, _racing)


@pytest.mark.parametrize("before", ["left", "waiting"])
def test_a_join_does_not_overwrite_a_removal(
    api_client, room, seated, other_user, monkeypatch, before
):
    RoomParticipant.objects.update(status=before)
    Room.objects.update(admit_required=False)
    _removed_meanwhile(monkeypatch, "_should_auto_admit")
    assert _join(api_client, other_user).status_code == 403
    assert _status(seated) == ParticipantStatus.DENIED


@pytest.mark.parametrize("act", ["admit_participant", "deny_participant"])
def test_a_lobby_decision_does_not_overwrite_a_removal(room, seated, monkeypatch, act):
    RoomParticipant.objects.update(status=ParticipantStatus.WAITING)
    waiting = services._waiting(room, seated.pk)
    RoomParticipant.objects.update(status=ParticipantStatus.DENIED)
    monkeypatch.setattr(services, "_waiting", lambda *args: waiting)
    assert getattr(services, act)(room, seated.pk) is None
    assert _status(seated) == ParticipantStatus.DENIED


# ── Coming back after leaving ──────────────────────────────────────────────


@pytest.fixture
def left(seated):
    RoomParticipant.objects.update(status=ParticipantStatus.LEFT)
    return seated


def test_somebody_who_left_asks_again(api_client, left, other_user):
    resp = _join(api_client, other_user)
    assert resp.data["status"] == "waiting" and not resp.data["token"]
    assert _status(left) == ParticipantStatus.WAITING


def test_somebody_who_left_and_is_refused_stays_out(api_client, room, left, other_user):
    """Nobody of theirs is in the room, so the refusal is about the person: the token
    they still hold opens nothing until the host lets them in."""
    gone = open_span(
        room_key=ROOM, user_id=str(other_user.pk), connection_id="tab",
        joined_at=timezone.now() - timedelta(minutes=5), closed_at=timezone.now(),
        close_reason="webhook",
    )[0]
    assert gone.left_at is not None
    _join(api_client, other_user)
    services.deny_participant(room, left.pk)
    assert _status(left) == ParticipantStatus.DENIED
    assert not _may_connect(other_user)
    assert _join(api_client, other_user).status_code == 403


def test_refusing_a_second_device_leaves_the_connected_one(
    api_client, room, left, other_user, monkeypatch, django_capture_on_commit_callbacks
):
    """The meter says that another device of theirs is in the room."""
    _join(api_client, other_user)
    open_span(room_key=ROOM, user_id=str(other_user.pk), connection_id="tab",
              joined_at=timezone.now())
    # The media server is not asked while the host waits for the answer.
    monkeypatch.setattr(FakeProvider, "list_participants", lambda self, room: 1 / 0)
    with django_capture_on_commit_callbacks(execute=True):
        assert services.deny_participant(room, left.pk) is not None
    assert FakeProvider.removals == []
    assert _status(left) == ParticipantStatus.LEFT
    assert _may_connect(other_user)


def test_somebody_who_left_an_open_room_walks_back_in(api_client, left, other_user):
    Room.objects.update(admit_required=False)
    assert _join(api_client, other_user).data["token"]
    assert _status(left) == ParticipantStatus.ADMITTED


def test_the_creator_walks_back_in(api_client, room, user):
    row = RoomParticipant.objects.create(
        room=room, user=user, status=ParticipantStatus.LEFT, role="host"
    )
    assert _join(api_client, user).data["token"]
    assert _status(row) == ParticipantStatus.ADMITTED


@pytest.mark.parametrize("stated", [True, False])
def test_another_browser_still_in_the_call_is_not_locked_out(
    api_client, left, other_user, stated
):
    """The row is one per person; a page left in one tab says nothing about the other."""
    from stapel_video.providers.base import METADATA_USER_ID

    FakeProvider.live[ROOM] = [{
        "identity": f"{other_user.pk}_other-tab",
        "metadata": {METADATA_USER_ID: str(other_user.pk)} if stated else None,
    }]
    assert _join(api_client, other_user).data["token"]
    assert _status(left) == ParticipantStatus.ADMITTED
    assert _may_connect(other_user)


def test_somebody_else_in_the_call_does_not_vouch(api_client, left, user, other_user):
    FakeProvider.live[ROOM] = [{"identity": f"{user.pk}_tab"}]
    assert _join(api_client, other_user).data["status"] == "waiting"


@pytest.mark.parametrize("error", [NotImplementedError, VideoProviderError, ImportError])
def test_without_a_roster_the_presence_meter_answers(
    api_client, left, other_user, monkeypatch, error
):
    from django.utils import timezone

    def _no_roster(self, ref):
        raise error("no roster")

    monkeypatch.setattr(FakeProvider, "list_participants", _no_roster)
    assert _join(api_client, other_user).data["status"] == "waiting"
    RoomParticipant.objects.update(status=ParticipantStatus.LEFT)
    open_span(
        room_key=ROOM, user_id=str(other_user.pk), connection_id="other-tab",
        joined_at=timezone.now(),
    )
    assert _join(api_client, other_user).data["token"]


def test_admission_that_cannot_be_decided_leaves_the_row_alone(
    api_client, left, other_user, monkeypatch
):
    from rest_framework.exceptions import APIException

    def _unknown(*args):
        raise APIException("membership unavailable")

    monkeypatch.setattr(services, "_should_auto_admit", _unknown)
    assert _join(api_client, other_user).status_code >= 500
    assert _status(left) == ParticipantStatus.LEFT


# ── The way out of a mistake ───────────────────────────────────────────────


@pytest.fixture
def admin_action(rf):
    from django.contrib import admin

    from stapel_video.admin import RoomParticipantAdmin

    model_admin = RoomParticipantAdmin(RoomParticipant, admin.site)
    messages = []
    model_admin.message_user = lambda request, message, *args, **kw: messages.append(message)

    def _run(queryset):
        assert "clear_denial" in RoomParticipantAdmin.actions
        model_admin.clear_denial(rf.post("/"), queryset)
        return messages

    return _run


def test_an_admin_clears_a_mistaken_removal(api_client, room, seated, other_user, admin_action):
    services.remove_participant(room, other_user.pk)
    assert "1" in str(admin_action(RoomParticipant.objects.all())[0])
    assert _may_connect(other_user)
    # Cleared, not admitted: the room's own rules decide the next join.
    assert _join(api_client, other_user).data["status"] == "waiting"


def test_clearing_touches_only_the_denied(seated, admin_action):
    admin_action(RoomParticipant.objects.all())
    assert _status(seated) == ParticipantStatus.ADMITTED


def test_the_action_needs_the_change_permission():
    from stapel_video.admin import RoomParticipantAdmin

    assert RoomParticipantAdmin.clear_denial.allowed_permissions == ["change"]


# ── The admitted guest's token ─────────────────────────────────────────────


def test_the_token_is_pushed_only_once_the_admission_is_committed(
    room, seated, other_user, monkeypatch, django_capture_on_commit_callbacks
):
    """Earlier, the guest would connect against a row that still says waiting."""
    RoomParticipant.objects.update(status=ParticipantStatus.WAITING)
    sent = []
    monkeypatch.setattr(
        "stapel_core.comm.signals.signal_transport",
        lambda: lambda stream, frame: sent.append(frame),
    )
    with django_capture_on_commit_callbacks(execute=False) as waiting:
        assert services.admit_participant(room, seated.pk).admit_token
    assert sent == []
    for callback in waiting:
        callback()
    assert [frame["type"] for frame in sent] == ["lobby.admitted"]
    assert sent[0]["payload"]["token"]


def test_a_removed_person_is_refused_with_the_token_they_hold(
    client, settings, room, seated, other_user, monkeypatch,
    django_capture_on_commit_callbacks,
):
    pytest.importorskip("livekit.api")
    from stapel_video.providers.livekit import LiveKitProvider

    settings.STAPEL_VIDEO = {
        "VIDEO_PROVIDER": "stapel_video.providers.livekit.LiveKitProvider",
        "LIVEKIT_API_KEY": "key",
        "LIVEKIT_API_SECRET": "a-test-secret-at-least-32-bytes-long-ok",
    }
    monkeypatch.setattr(LiveKitProvider, "_list_participants", lambda self, ref: [])
    token = LiveKitProvider().mint_join_token(
        ROOM, other_user.pk, "N", client_session_id="tab"
    )

    def _present():
        return client.get(
            "/video/api/v1/media/admission",
            HTTP_X_ORIGINAL_URI=f"/rtc?access_token={token}",
            HTTP_X_ORIGINAL_METHOD="GET",
        ).status_code

    assert _present() == 204
    with django_capture_on_commit_callbacks(execute=True):
        services.remove_participant(room, other_user.pk)
    assert _present() == 403


# ── A knock is not an admission, and turning it down is not a removal ──────


@pytest.fixture
def interrupted(api_client, left, other_user):
    """Let in on one device, whose connection just dropped; a page left on another
    marked the person as gone, and that other one now waits in the lobby."""
    assert _join(api_client, other_user).data["status"] == "waiting"
    left.refresh_from_db()
    return left


def test_a_second_knock_leaves_the_first_admission_alone(interrupted, other_user):
    assert interrupted.status == ParticipantStatus.WAITING
    assert _may_connect(other_user)


def test_a_removal_outranks_the_earlier_admission(room, interrupted, other_user):
    services.remove_participant(room, other_user.pk)
    assert _status(interrupted) == ParticipantStatus.DENIED
    assert not _may_connect(other_user)


def test_a_first_knock_that_was_turned_down_stays_so(api_client, room, other_user):
    _join(api_client, other_user)
    row = RoomParticipant.objects.get(user=other_user)
    assert not _may_connect(other_user)
    services.deny_participant(room, row.pk)
    assert _status(row) == ParticipantStatus.DENIED
    assert not _may_connect(other_user)
    assert _join(api_client, other_user).status_code == 403


# ── The listing ────────────────────────────────────────────────────────────


def test_somebody_who_never_was_in_the_room_is_not_listed(
    api_client, room, user, other_user, django_user_model
):
    third = django_user_model.objects.create_user(username="carol", password="x")
    RoomParticipant.objects.create(room=room, user=third, status=ParticipantStatus.ADMITTED)
    for person in (other_user, third):
        services.remove_participant(room, person.pk)
    api_client.force_authenticate(user=user)
    listed = api_client.get(f"/video/api/v1/rooms/{ROOM}/participants").json()["items"]
    assert [(row["user_id"], row["status"]) for row in listed] == [(str(third.pk), "denied")]
    assert not _may_connect(other_user)
