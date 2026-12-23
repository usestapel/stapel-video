"""The second line: a refused participant is removed when the join is reported."""
import json

import pytest

from stapel_video.models import ParticipantSpan, ParticipantStatus, Room, RoomParticipant
from stapel_video.providers.base import METADATA_USER_ID, VideoProviderError
from stapel_video.tests.fakeprovider import FakeProvider

pytestmark = pytest.mark.django_db

ROOM = "abc-defg-hij"


@pytest.fixture(autouse=True)
def _clean():
    FakeProvider.removals = []
    yield
    FakeProvider.removals = []


@pytest.fixture
def denied(user, other_user):
    room = Room.objects.create(
        created_by=user, join_code=ROOM, provider_room_ref=ROOM
    )
    RoomParticipant.objects.create(
        room=room, user=other_user, status=ParticipantStatus.DENIED
    )
    return other_user


def _configure(settings, **extra):
    settings.STAPEL_VIDEO = {
        "VIDEO_PROVIDER": "stapel_video.tests.fakeprovider.FakeProvider", **extra
    }


def _joined(client, identity, **participant):
    return client.post(
        "/video/api/v1/webhook",
        data=json.dumps({
            "event": "participant_joined", "id": "EV_1", "created_at": 1_780_000_000,
            "room": {"name": ROOM, "sid": "RM_1"},
            "participant": {
                "identity": identity, "joined_at": 1_780_000_000, "kind": "standard",
                **participant,
            },
        }),
        content_type="application/json", HTTP_AUTHORIZATION="signed",
    )


def _stated(user):
    return {"metadata": {METADATA_USER_ID: str(user.pk)}}


@pytest.mark.parametrize("boundary", ["webhook", "proxy"])
def test_a_refused_join_is_removed(client, settings, denied, boundary):
    _configure(settings, MEDIA_BOUNDARY=boundary)
    assert _joined(client, f"{denied.pk}_tab", **_stated(denied)).status_code == 200
    assert FakeProvider.removals == [(ROOM, str(denied.pk))]
    assert ParticipantSpan.objects.filter(room_key=ROOM).exists()


def test_an_old_shape_join_is_removed_by_its_identity(client, settings, denied):
    _configure(settings, MEDIA_BOUNDARY="webhook")
    _joined(client, f"{denied.pk}_tab")
    assert FakeProvider.removals == [(ROOM, f"{denied.pk}_tab")]


@pytest.mark.parametrize("boundary", ["", "accepted_none"])
def test_nothing_is_removed_unless_the_boundary_is_on(client, settings, denied, boundary):
    _configure(settings, MEDIA_BOUNDARY=boundary)
    _joined(client, f"{denied.pk}_tab", **_stated(denied))
    assert FakeProvider.removals == []


def test_an_admitted_join_stays(client, settings, denied):
    _configure(settings, MEDIA_BOUNDARY="webhook")
    RoomParticipant.objects.update(status=ParticipantStatus.ADMITTED)
    _joined(client, f"{denied.pk}_tab", **_stated(denied))
    assert FakeProvider.removals == []


@pytest.mark.parametrize("answer", [None, 0, "", 1])
def test_no_verdict_never_removes_anybody(client, settings, denied, answer):
    _configure(
        settings, MEDIA_BOUNDARY="webhook", MEDIA_ADMISSION_RESOLVER=lambda grant: answer
    )
    assert _joined(client, f"{denied.pk}_tab").status_code == 200
    assert FakeProvider.removals == []


@pytest.mark.parametrize("kind", ["egress", "agent", "ingress", "sip", "other", None])
def test_only_a_known_standard_participant_is_removed(client, settings, denied, kind):
    """A recorder has no row; a provider that reports no kind cannot say."""
    _configure(settings, MEDIA_BOUNDARY="webhook")
    _joined(client, "EG_recorder", kind=kind)
    assert FakeProvider.removals == []


def test_a_host_that_replaced_the_join_handler_keeps_the_boundary(client, settings, denied):
    _configure(
        settings, MEDIA_BOUNDARY="webhook", WEBHOOK_HANDLERS={"participant_joined": None}
    )
    _joined(client, f"{denied.pk}_tab", **_stated(denied))
    assert FakeProvider.removals == [(ROOM, str(denied.pk))]


def test_a_removal_that_failed_is_delivered_again(client, settings, denied, monkeypatch):
    """A 500 asks for another delivery; a 400 would read as a bad signature."""
    _configure(settings, MEDIA_BOUNDARY="webhook")

    def _down(self, room, user_id):
        raise VideoProviderError("media server unreachable")

    client.raise_request_exception = False
    with monkeypatch.context() as patch:
        patch.setattr(FakeProvider, "remove_participant", _down)
        assert _joined(client, f"{denied.pk}_tab", **_stated(denied)).status_code == 500
    assert _joined(client, f"{denied.pk}_tab", **_stated(denied)).status_code == 200
    assert FakeProvider.removals == [(ROOM, str(denied.pk))]
    assert ParticipantSpan.objects.filter(room_key=ROOM).count() == 1


def test_the_livekit_shape_of_a_participant():
    from types import SimpleNamespace

    from stapel_video.providers.livekit import _participant_dict

    def read(**fields):
        row = _participant_dict(SimpleNamespace(identity="org_7_tab", **fields))
        return row["kind"], row["stated_user_id"], row["user_id"], row["connection_id"]

    stated = json.dumps({METADATA_USER_ID: "org_7"})
    assert read(kind=0, metadata=stated) == ("standard", "org_7", "org_7", "tab")
    assert read(kind=2, metadata="")[:2] == ("egress", None)
    assert read(kind=4)[0] == "agent"
    assert read(kind=9)[0] == "other"
    assert read()[0] is None
    recorder = SimpleNamespace(recorder=True, agent=False)
    assert read(kind=0, permission=recorder)[0] == "egress"
    # The twirp JSON of the same message names the enum, or omits its zero.
    assert _participant_dict({"identity": "7_tab"})["kind"] == "standard"
    assert _participant_dict({"identity": "7_tab", "kind": "SIP"})["kind"] == "sip"
