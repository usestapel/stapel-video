"""Removing somebody from a room, coming back to one, and the way out of a mistake."""
import pytest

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
    with django_capture_on_commit_callbacks(execute=True):
        assert services.remove_participant(room, other_user.pk).status == "denied"
    assert FakeProvider.removals == [(ROOM, str(other_user.pk))]
    assert _join(api_client, other_user).status_code == 403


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
    assert not _may_connect(other_user)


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
        ).status_code

    assert _present() == 204
    with django_capture_on_commit_callbacks(execute=True):
        services.remove_participant(room, other_user.pk)
    assert _present() == 403
