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
    ("Ann <a@b.io>", ""),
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


@pytest.mark.parametrize("name", [
    "Ada Lovelace", "\u0410\u043d\u043d\u0430-\u041c\u0430\u0440\u0438\u044f", "Ann @ Acme", "@ann", "R2-D2", "Louis XIV", "Agent 007",
    "Room 12, floor 3", "Ann (2nd)", "Facade Decade",
    "Unit 20251234 Support", "Anna 89161234567", "Ann +44 20 7946 0958",
    "Ann \u0661\u0662\u0663\u0664\u0665\u0666\u0667", "123-456",
])
def test_an_ordinary_name_is_shown(name):
    from stapel_video.services import presentable_name

    assert presentable_name(f" {name} ", 42) == name


@pytest.mark.parametrize("name", [
    None, "  ", "a@b.io", "Ann <a@b.io>", "Ann a@b.io", "mailto:a@b.io", "ann@localhost",
    "ann\uff20example.com", '"a b"@c.io',
    "+7 916 123-45-67", "+15550100123", "(555) 010-0123", "555.010.0123", "+44 (0)20 7946 0958",
    "1234567", "+7/916/123\u201345\u201367", "\uff0b\uff17\uff19\uff11\uff16\uff11\uff12\uff13", "tel:+1-555-010-0123",
    "\u202a+7 916 123-45-67\u202c",
    "\u0661\u0662\u0663\u0664\u0665\u0666\u0667",
    "3fa85f64-5717-4562-b3fc-2c963f66afa6", "3FA85F64-5717-4562-B3FC-2C963F66AFA6",
    "3fa85f6457174562b3fc2c963f66afa6", "{3fa85f64-5717-4562-b3fc-2c963f66afa6}",
    "urn:uuid:3fa85f64-5717-4562-b3fc-2c963f66afa6",
    "User 3fa85f64-5717-4562-b3fc-2c963f66afa6",
    "42", "Ada-1",
])
def test_an_address_a_number_or_an_id_is_not_a_name(name):
    from stapel_video.services import presentable_name

    assert presentable_name(name, "ada-1" if name == "Ada-1" else 42) == ""
