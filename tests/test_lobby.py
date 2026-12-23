"""Host-only lobby admit/deny + denied-sticky behavior."""
import pytest

from stapel_video.models import ParticipantStatus, RoomParticipant

pytestmark = pytest.mark.django_db


def _restricted_room_with_waiter(api_client, host, guest):
    api_client.force_authenticate(user=host)
    code = api_client.post(
        "/video/api/v1/rooms", {"access_level": "restricted"}, format="json"
    ).data["room"]["join_code"]
    api_client.force_authenticate(user=guest)
    api_client.post(f"/video/api/v1/rooms/{code}/join", {}, format="json")
    pid = str(RoomParticipant.objects.get(room__join_code=code, user=guest).id)
    return code, pid


def test_host_admits_waiting_participant(api_client, user, other_user):
    code, pid = _restricted_room_with_waiter(api_client, user, other_user)

    api_client.force_authenticate(user=user)
    resp = api_client.post(
        f"/video/api/v1/rooms/{code}/lobby/admit", {"participant_id": pid}, format="json"
    )
    assert resp.status_code == 200, resp.data
    assert resp.data["participant"]["status"] == "admitted"
    assert resp.data["token"]
    assert RoomParticipant.objects.get(id=pid).status == ParticipantStatus.ADMITTED


def test_host_denies_waiting_participant_and_denial_is_sticky(api_client, user, other_user):
    code, pid = _restricted_room_with_waiter(api_client, user, other_user)

    api_client.force_authenticate(user=user)
    resp = api_client.post(
        f"/video/api/v1/rooms/{code}/lobby/deny", {"participant_id": pid}, format="json"
    )
    assert resp.status_code == 200
    # The same shape the admit above answers, minus the token a denied
    # participant is never minted: the host screen re-renders the row it
    # just acted on from the response, either way.
    assert resp.data["participant"]["id"] == str(pid)
    assert resp.data["participant"]["status"] == "denied"
    assert "token" not in resp.data
    assert RoomParticipant.objects.get(id=pid).status == ParticipantStatus.DENIED

    # A denied guest re-joining stays denied (403), not resurrected to waiting.
    api_client.force_authenticate(user=other_user)
    resp = api_client.post(f"/video/api/v1/rooms/{code}/join", {}, format="json")
    assert resp.status_code == 403
    assert resp.data["localizable_error"] == "error.403.video_join_denied"


def test_non_host_cannot_admit(api_client, user, other_user):
    code, pid = _restricted_room_with_waiter(api_client, user, other_user)

    # The waiting guest is not the host — must not be able to admit anyone.
    api_client.force_authenticate(user=other_user)
    resp = api_client.post(
        f"/video/api/v1/rooms/{code}/lobby/admit", {"participant_id": pid}, format="json"
    )
    assert resp.status_code == 403
    assert resp.data["localizable_error"] == "error.403.video_not_room_host"


def test_admit_unknown_participant_404(api_client, user, other_user):
    code, _ = _restricted_room_with_waiter(api_client, user, other_user)
    api_client.force_authenticate(user=user)
    resp = api_client.post(
        f"/video/api/v1/rooms/{code}/lobby/admit",
        {"participant_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6"},
        format="json",
    )
    assert resp.status_code == 404
    assert resp.data["localizable_error"] == "error.404.video_participant_not_found"


# ── What people are called ─────────────────────────────────────────────────


@pytest.mark.parametrize("full_name, shown", [
    ("", ""), ("Ada Lovelace", "Ada Lovelace"), ("alice@example.com", ""), ("{pk}", ""),
])
def test_a_name_is_never_an_address_or_an_id(user, other_user, monkeypatch, full_name, shown):
    """In the lobby frame, the media token and both pushes; a person without a name
    has none."""
    from stapel_video import services
    from stapel_video.calls.models import Call
    from stapel_video.calls.notify import _variables
    from stapel_video.calls.services import _mint
    from stapel_video.models import Room, RoomParticipant
    from stapel_video.tests.fakeprovider import FakeProvider

    monkeypatch.setattr(
        type(user), "get_full_name", lambda self: full_name.format(pk=self.pk)
    )
    frames = []
    monkeypatch.setattr(
        services, "notify_lobby", lambda code, type, payload: frames.append(payload)
    )
    room = Room.objects.create(created_by=other_user, join_code="abc-defg-hij")
    row = RoomParticipant.objects.create(room=room, user=user)
    services._wait(room, row, user)
    services._mint_token(room, user)
    call = Call.objects.create(caller=user, callee=other_user, room_name="call-1")
    _mint(call, user, None)
    pushes = [_variables(type, call) for type in ("call.incoming", "call.missed")]
    assert [push["caller_name"] for push in pushes] == [shown] * 2
    assert frames[0]["user_name"] == shown
    assert FakeProvider.mints[0][2] == FakeProvider.call_mints[0][2] == shown
    assert user.email not in str([pushes, frames, FakeProvider.mints, FakeProvider.call_mints])
