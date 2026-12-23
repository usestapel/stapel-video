"""The media room of a finished call is deleted, and stays deleted."""
import json
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from stapel_video.calls import services
from stapel_video.calls.models import Call, CallEndReason, CallState
from stapel_video.calls.sweeper import sweep_calls
from stapel_video.providers import VideoProviderError
from stapel_video.tests.fakeprovider import FakeProvider

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _open_gate(settings):
    settings.STAPEL_VIDEO = {
        **settings.STAPEL_VIDEO,
        "CALL_AUTHORIZER": "stapel_video.calls.authorize.allow_any",
        "CALL_THREAD_MESSAGE_FUNCTION": "",
    }


@pytest.fixture
def committed(django_capture_on_commit_callbacks):
    """Run what is waiting for the commit when the block ends."""
    return lambda: django_capture_on_commit_callbacks(execute=True)


def _post(api_client, who, route, call=None):
    api_client.force_authenticate(user=who)
    return api_client.post(reverse(route, args=[call.pk] if call else []), {}, format="json")


@pytest.fixture
def ringing(api_client, user, other_user):
    api_client.force_authenticate(user=user)
    resp = api_client.post(
        reverse("video-calls"), {"callee_id": str(other_user.pk)}, format="json"
    )
    return Call.objects.get(pk=resp.data["call"]["id"])


@pytest.fixture
def answered(ringing, other_user):
    return services.accept_call(ringing, other_user, "phone")[0]


def _age(call, **ago):
    then = timezone.now() - timedelta(**ago)
    Call.objects.filter(pk=call.pk).update(started_at=then, answered_at=(
        then if call.answered_at else None
    ))
    call.refresh_from_db()


@pytest.fixture
def no_retry(monkeypatch):
    """Without the sweep's own second look, so that the end itself is seen to do it."""
    monkeypatch.setattr("stapel_video.calls.sweeper.sweep_media_rooms", lambda now: 0)


def _assert_deleted(call):
    assert FakeProvider.deletions == [call.room_name]
    call.refresh_from_db()
    assert call.media_closed_at is not None


# ── Every way a call ends ──────────────────────────────────────────────────


@pytest.mark.parametrize("party", ["user", "other_user"])
def test_a_hangup_deletes_the_room(api_client, answered, committed, request, party):
    with committed():
        _post(api_client, request.getfixturevalue(party), "video-call-hangup", answered)
    _assert_deleted(answered)


def test_a_decline_deletes_the_room(api_client, ringing, other_user, committed):
    with committed():
        _post(api_client, other_user, "video-call-decline", ringing)
    _assert_deleted(ringing)


def test_a_ring_that_ran_out_deletes_the_room(ringing, committed, no_retry):
    _age(ringing, minutes=5)
    with committed():
        assert sweep_calls()["expired"] == 1
    _assert_deleted(ringing)


def test_the_duration_cap_deletes_the_room(answered, committed, no_retry):
    _age(answered, hours=3)
    with committed():
        assert sweep_calls()["capped"] == 1
    _assert_deleted(answered)


def test_a_departure_deletes_the_room(answered, committed):
    with committed():
        services.note_departure(answered.room_name)
    _assert_deleted(answered)


def test_a_reconciled_call_deletes_the_room(answered, committed, no_retry):
    _age(answered, minutes=5)
    with committed():
        assert sweep_calls()["reconciled"] == 1
    _assert_deleted(answered)


def test_a_call_that_gave_way_deletes_the_room(ringing, committed):
    with committed():
        assert services._yield_to_glare(ringing)
        services._announce_ended(ringing)
    _assert_deleted(ringing)


def test_a_failed_call_deletes_the_room(ringing, committed):
    Call.objects.filter(pk=ringing.pk).update(rung_at=None)
    with committed():
        services._fail(ringing, CallEndReason.PROVIDER_ERROR)
    _assert_deleted(ringing)


def test_a_live_call_keeps_its_room(answered, committed):
    FakeProvider.live[answered.room_name] = [{"identity": "1_a"}, {"identity": "2_b"}]
    _age(answered, minutes=5)
    with committed():
        sweep_calls()
    assert FakeProvider.deletions == []


# ── Order, failure, repetition ─────────────────────────────────────────────


def test_the_end_frame_leaves_before_the_room_goes(answered, user, committed, monkeypatch):
    """A client told that the call ended is not surprised by the disconnect."""
    order = []
    monkeypatch.setattr(
        "stapel_core.comm.signal",
        lambda stream, type, payload=None, **kw: _on_commit(lambda: order.append(type)),
    )
    monkeypatch.setattr(
        FakeProvider, "delete_room", lambda self, ref: order.append("deleted")
    )
    with committed():
        services.hangup_call(answered, user)
    assert order == ["call.ended", "call.ended", "deleted"]


def _on_commit(fn):
    from django.db import transaction

    transaction.on_commit(fn)


def test_nothing_is_deleted_before_the_end_is_committed(
    answered, user, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=False) as waiting:
        services.hangup_call(answered, user)
    assert FakeProvider.deletions == [] and waiting


def _fails(self, ref):
    FakeProvider.deletions.append(ref)
    raise VideoProviderError("media server unreachable")


def test_a_failed_deletion_does_not_undo_the_hangup_and_is_retried(
    api_client, answered, user, committed, monkeypatch
):
    with monkeypatch.context() as patch:
        patch.setattr(FakeProvider, "delete_room", _fails)
        with committed():
            assert _post(api_client, user, "video-call-hangup", answered).status_code == 200
        assert sweep_calls()["rooms_deleted"] == 0
    answered.refresh_from_db()
    assert answered.state == CallState.ENDED and answered.media_closed_at is None

    FakeProvider.deletions.clear()
    assert sweep_calls()["rooms_deleted"] == 1
    _assert_deleted(answered)
    assert sweep_calls()["rooms_deleted"] == 0
    assert FakeProvider.deletions == [answered.room_name]


def _finished(user, other_user, count, **fields):
    from uuid import uuid4

    calls = Call.objects.bulk_create([
        Call(
            caller=user, callee=other_user, room_name=f"call-{uuid4()}",
            state=CallState.ENDED, **fields,
        ) for _ in range(count)
    ])
    return Call.objects.filter(pk__in=[call.pk for call in calls])


def test_an_unreachable_media_server_does_not_hold_the_sweep_up(
    user, other_user, monkeypatch
):
    _finished(user, other_user, 10)
    monkeypatch.setattr(FakeProvider, "delete_room", _fails)
    sweep_calls()
    assert len(FakeProvider.deletions) == 3


def test_an_old_call_is_left_alone(user, other_user):
    _finished(user, other_user, 1).update(started_at=timezone.now() - timedelta(days=3))
    assert sweep_calls()["rooms_deleted"] == 0


def test_a_provider_that_cannot_delete_is_not_asked_again(
    answered, user, committed, monkeypatch, caplog
):
    """The provider seam grew a method; one written before it keeps working."""
    from stapel_video.providers import VideoProvider

    monkeypatch.setattr(FakeProvider, "delete_room", VideoProvider.delete_room)
    with committed():
        services.hangup_call(answered, user)
    assert "cannot delete a media room" in caplog.text
    caplog.clear()
    assert sweep_calls()["rooms_deleted"] == 0
    assert caplog.text == ""
    answered.refresh_from_db()
    assert answered.media_closed_at is None


# ── A join into a finished call ────────────────────────────────────────────


def _joined(client, room):
    return client.post(
        "/video/api/v1/webhook",
        data=json.dumps({
            "event": "participant_joined", "created_at": 1_780_000_000,
            "room": {"name": room},
            "participant": {"identity": "7_tab", "joined_at": 1_780_000_000},
        }),
        content_type="application/json", HTTP_AUTHORIZATION="signed",
    )


@pytest.mark.parametrize("handlers", [{}, {"participant_joined": None}])
def test_a_join_into_a_finished_call_deletes_the_room_again(
    client, settings, answered, user, committed, handlers
):
    """At any MEDIA_BOUNDARY, whatever handlers the host configured."""
    settings.STAPEL_VIDEO = {**settings.STAPEL_VIDEO, "WEBHOOK_HANDLERS": handlers}
    with committed():
        services.hangup_call(answered, user)
    FakeProvider.deletions.clear()
    with committed():
        assert _joined(client, answered.room_name).status_code == 200
    _assert_deleted(answered)


def test_a_reopened_room_that_was_not_deleted_is_retried(
    client, answered, user, committed, monkeypatch
):
    with committed():
        services.hangup_call(answered, user)
    with monkeypatch.context() as patch:
        patch.setattr(FakeProvider, "delete_room", _fails)
        with committed():
            assert _joined(client, answered.room_name).status_code == 200
    FakeProvider.deletions.clear()
    assert sweep_calls()["rooms_deleted"] == 1
    _assert_deleted(answered)


def test_a_join_into_a_live_call_or_another_room_deletes_nothing(
    client, answered, committed
):
    with committed():
        _joined(client, answered.room_name)
        _joined(client, "some-other-room")
    assert FakeProvider.deletions == []


# ── LiveKit ────────────────────────────────────────────────────────────────


class _Requests:
    RequestException = OSError

    def __init__(self, status=200, exc=None):
        self.status, self.exc, self.calls = status, exc, []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.exc:
            raise self.exc

        class _Response:
            status_code = self.status
            text = "body"

        return _Response()


@pytest.fixture
def livekit(settings, monkeypatch):
    from stapel_video.providers import livekit as lk

    settings.STAPEL_VIDEO = {
        "LIVEKIT_URL": "ws://media:7880", "LIVEKIT_API_KEY": "k", "LIVEKIT_API_SECRET": "s"
    }
    monkeypatch.setattr(lk.LiveKitProvider, "_room_create_headers", lambda self, ref: {})

    def _provider(requests):
        monkeypatch.setattr(lk, "_require_requests", lambda: requests)
        return lk.LiveKitProvider()

    return _provider


@pytest.mark.parametrize("status", [200, 404])
def test_livekit_deletes_a_room_or_finds_it_gone(livekit, status):
    requests = _Requests(status)
    livekit(requests).delete_room("call-1")
    url, kwargs = requests.calls[0]
    assert url == "http://media:7880/twirp/livekit.RoomService/DeleteRoom"
    assert kwargs["json"] == {"room": "call-1"}
    assert kwargs["timeout"] <= 3


@pytest.mark.parametrize("requests", [_Requests(500), _Requests(exc=OSError("down"))])
def test_livekit_reports_a_deletion_that_failed(livekit, requests):
    with pytest.raises(VideoProviderError):
        livekit(requests).delete_room("call-1")
