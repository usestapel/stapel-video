"""Signalling under repetition, simultaneity and dropped connections.

What each half of a call may assume when the other half, the network or the
media server misbehaves: who may hold a token, which devices stop ringing,
which of two simultaneous calls stands, and how long a dropped party has to
come back.
"""
import json
import threading
from datetime import timedelta
from unittest import mock

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from stapel_video.calls import services, sweeper
from stapel_video.calls.models import Call, CallEndReason, CallState, room_name_for
from stapel_video.calls.realtime import (
    SIGNAL_ACCEPTED,
    SIGNAL_DECLINED,
    SIGNAL_ENDED,
    SIGNAL_INCOMING,
)
from stapel_video.calls.sweeper import sweep_calls
from stapel_video.providers import VideoProviderError
from stapel_video.tasks import CALL_SWEEP_TASK_NAME
from stapel_video.tests.fakeprovider import FakeProvider

pytestmark = pytest.mark.django_db

THREAD = "conv-signalling"


@pytest.fixture(autouse=True)
def _open_gate(settings):
    settings.STAPEL_VIDEO = {
        **settings.STAPEL_VIDEO,
        "CALL_AUTHORIZER": "stapel_video.calls.authorize.allow_any",
        "CALL_THREAD_MESSAGE_FUNCTION": "",
    }


@pytest.fixture
def third_user(db):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.create_user(
        username="carol", email="carol@example.com", password="x"
    )


@pytest.fixture
def frames(monkeypatch):
    """Every frame put on a call inbox: ``(user_id, type, payload)``."""
    captured = []
    monkeypatch.setattr(
        services,
        "notify_user",
        lambda user_id, type, payload: captured.append((str(user_id), type, payload)),
    )
    return captured


@pytest.fixture
def notifications(monkeypatch):
    """Every notification request: ``(type, user_id, variables)``."""
    captured = []

    def _request(notification_type, *, user_id, variables, dedup_key=None):
        captured.append((notification_type, user_id, variables))
        return True

    monkeypatch.setattr("stapel_core.notifications.request_notification", _request)
    return captured


def _post(api_client, user, route, call_id=None, **body):
    api_client.force_authenticate(user=user)
    args = [call_id] if call_id else []
    return api_client.post(reverse(route, args=args), body, format="json")


def _place(api_client, caller, callee, **extra):
    return _post(
        api_client, caller, "video-calls",
        callee_id=str(callee.pk), thread_key=THREAD, **extra,
    )


def _ringing(api_client, caller, callee):
    return _place(api_client, caller, callee).data["call"]["id"]


def _answered(api_client, caller, callee, session="phone"):
    call_id = _ringing(api_client, caller, callee)
    resp = _post(
        api_client, callee, "video-call-accept", call_id, client_session_id=session
    )
    assert resp.status_code == 200
    return Call.objects.get(pk=call_id)


# ── The callee's token waits for accept ────────────────────────────────────


def test_the_callee_gets_no_token_while_the_call_rings(api_client, user, other_user):
    call_id = _ringing(api_client, user, other_user)
    minted = len(FakeProvider.call_mints)
    resp = _post(api_client, other_user, "video-call-token", call_id)
    assert resp.status_code == 409
    assert resp.data["localizable_error"] == "error.409.video_call_not_accepted"
    assert "token" not in resp.data
    assert len(FakeProvider.call_mints) == minted


def test_the_caller_may_renew_their_token_while_it_rings(api_client, user, other_user):
    call_id = _ringing(api_client, user, other_user)
    assert _post(api_client, user, "video-call-token", call_id).data["token"]


def test_both_parties_get_a_token_once_it_is_accepted(api_client, user, other_user):
    call = _answered(api_client, user, other_user)
    for party in (user, other_user):
        assert _post(api_client, party, "video-call-token", call.pk).status_code == 200


def test_the_refusal_holds_for_a_host_calling_the_service(api_client, user, other_user):
    call = Call.objects.get(pk=_ringing(api_client, user, other_user))
    with pytest.raises(services.CallNotAccepted):
        services.mint_token_for(call, other_user)


# ── The callee's other devices ─────────────────────────────────────────────


def _still_rings(own_session, frames_for_callee, call_id):
    """A second device of the callee: does it go on ringing after these?"""
    for _uid, type, payload in frames_for_callee:
        if payload["call_id"] != call_id:
            continue
        if type == SIGNAL_ENDED:
            return False
        if type in (SIGNAL_ACCEPTED, SIGNAL_DECLINED):
            return payload["answered_by_session"] == own_session
    return True


@pytest.mark.parametrize(
    "route,signal",
    [("video-call-accept", SIGNAL_ACCEPTED), ("video-call-decline", SIGNAL_DECLINED)],
)
def test_answering_on_one_device_stops_the_other(
    api_client, user, other_user, frames, route, signal
):
    call_id = _ringing(api_client, user, other_user)
    frames.clear()
    _post(api_client, other_user, route, call_id, client_session_id="phone")

    to_callee = [f for f in frames if f[0] == str(other_user.pk)]
    named = next(payload for _u, type, payload in to_callee if type == signal)
    assert named["answered_by_session"] == "phone"
    assert not _still_rings("laptop", to_callee, call_id)

    # The caller's frame does not disclose the callee's device.
    to_caller = [f for f in frames if f[0] == str(user.pk) and f[1] == signal]
    assert len(to_caller) == 1
    assert "answered_by_session" not in to_caller[0][2]


def test_an_answer_with_no_session_says_so(api_client, user, other_user, frames):
    call_id = _ringing(api_client, user, other_user)
    _post(api_client, other_user, "video-call-accept", call_id)
    payload = next(
        p for u, t, p in frames if u == str(other_user.pk) and t == SIGNAL_ACCEPTED
    )
    assert payload["answered_by_session"] is None


# ── Repeats ────────────────────────────────────────────────────────────────


def test_a_repeated_accept_gets_a_fresh_token_and_tells_nobody(
    api_client, user, other_user, frames
):
    call = _answered(api_client, user, other_user, session="phone")
    frames.clear()
    minted = len(FakeProvider.call_mints)
    resp = _post(
        api_client, other_user, "video-call-accept", call.pk, client_session_id="phone"
    )
    assert resp.status_code == 200
    assert resp.data["token"]
    assert resp.data["call"]["answered_at"] == call.answered_at.isoformat()
    assert len(FakeProvider.call_mints) == minted + 1
    assert frames == []


def test_a_second_device_cannot_accept_an_answered_call(api_client, user, other_user):
    call = _answered(api_client, user, other_user, session="phone")
    resp = _post(
        api_client, other_user, "video-call-accept", call.pk, client_session_id="laptop"
    )
    assert resp.status_code == 409
    assert resp.data["localizable_error"] == "error.409.video_call_state"
    # Nor can the caller, whatever the state.
    assert _post(api_client, user, "video-call-accept", call.pk).status_code == 403


def test_a_session_id_longer_than_the_column_still_accepts(api_client, user, other_user):
    call = _answered(api_client, user, other_user, session="s" * 400)
    assert len(call.answered_session) <= 255
    resp = _post(
        api_client, other_user, "video-call-accept", call.pk, client_session_id="s" * 400
    )
    assert resp.status_code == 200


def test_long_session_ids_are_told_apart_past_the_column(
    api_client, user, other_user
):
    call = _answered(api_client, user, other_user, session="s" * 300 + "1")
    resp = _post(
        api_client, other_user, "video-call-accept", call.pk,
        client_session_id="s" * 300 + "2",
    )
    assert resp.status_code == 409


@pytest.mark.parametrize(
    "first,second", [(None, None), (None, "laptop"), ("phone", None), ("phone", "laptop")]
)
def test_an_answered_call_is_accepted_again_only_by_the_same_session(
    api_client, user, other_user, frames, first, second
):
    """Without two equal session ids it may be a second device."""
    def _accept(session):
        body = {"client_session_id": session} if session else {}
        return _post(api_client, other_user, "video-call-accept", call_id, **body)

    call_id = _ringing(api_client, user, other_user)
    assert _accept(first).status_code == 200
    frames.clear()
    resp = _accept(second)
    assert resp.status_code == 409
    assert resp.data["localizable_error"] == "error.409.video_call_state"
    assert frames == []


def test_a_lost_accept_response_is_recovered_without_a_session(
    api_client, user, other_user
):
    """Read the call, then ask for a token: no session id takes part."""
    call_id = _ringing(api_client, user, other_user)
    assert _post(api_client, other_user, "video-call-accept", call_id).status_code == 200
    active = api_client.get(reverse("video-call-active")).data["call"]
    assert (active["id"], active["state"]) == (call_id, CallState.ACCEPTED)
    resp = _post(api_client, other_user, "video-call-token", call_id)
    assert resp.status_code == 200
    assert resp.data["token"] and resp.data["url"]


def test_a_renewal_that_names_another_session_is_refused(api_client, user, other_user):
    """The call is in one place; a second device does not move it silently."""
    call = _answered(api_client, user, other_user, session="phone")
    minted = len(FakeProvider.call_mints)
    resp = _post(
        api_client, other_user, "video-call-token", call.pk, client_session_id="laptop"
    )
    assert resp.status_code == 409
    assert resp.data["localizable_error"] == "error.409.video_call_other_session"
    assert "token" not in resp.data
    assert len(FakeProvider.call_mints) == minted


@pytest.mark.parametrize("session", ["phone", "p" * 400])
def test_the_answering_session_renews(api_client, user, other_user, session):
    call = _answered(api_client, user, other_user, session=session)
    resp = _post(
        api_client, other_user, "video-call-token", call.pk, client_session_id=session
    )
    assert resp.status_code == 200 and resp.data["token"]


def test_the_answering_session_does_not_bind_the_caller(api_client, user, other_user):
    call = _answered(api_client, user, other_user, session="phone")
    resp = _post(
        api_client, user, "video-call-token", call.pk, client_session_id="callers-tab"
    )
    assert resp.status_code == 200


def test_an_accept_without_a_session_binds_nobody(api_client, user, other_user):
    call_id = _ringing(api_client, user, other_user)
    assert _post(api_client, other_user, "video-call-accept", call_id).status_code == 200
    resp = _post(
        api_client, other_user, "video-call-token", call_id, client_session_id="laptop"
    )
    assert resp.status_code == 200


def test_an_accept_the_provider_failed_leaves_the_call_ringing(
    api_client, user, other_user, frames
):
    call_id = _ringing(api_client, user, other_user)
    frames.clear()
    with mock.patch.object(
        FakeProvider, "mint_call_token", side_effect=VideoProviderError("down")
    ):
        resp = _post(api_client, other_user, "video-call-accept", call_id)
    assert resp.status_code == 503
    assert resp.data["localizable_error"] == "error.503.video_call_provider_unavailable"
    assert frames == []
    assert Call.objects.get(pk=call_id).state == CallState.RINGING

    assert _post(api_client, other_user, "video-call-accept", call_id).data["token"]
    assert [(u, t) for u, t, _ in frames if u == str(user.pk)] == [
        (str(user.pk), SIGNAL_ACCEPTED)
    ]


def test_a_renewal_the_provider_failed_is_a_503(api_client, user, other_user):
    call = _answered(api_client, user, other_user)
    with mock.patch.object(
        FakeProvider, "mint_call_token", side_effect=VideoProviderError("down")
    ):
        assert _post(api_client, user, "video-call-token", call.pk).status_code == 503


@pytest.mark.parametrize(
    "route,actor",
    [("video-call-decline", "callee"), ("video-call-hangup", "caller")],
)
def test_a_repeated_ending_returns_the_row_and_tells_nobody(
    api_client, user, other_user, frames, notifications, route, actor
):
    who = other_user if actor == "callee" else user
    call_id = _ringing(api_client, user, other_user)
    first = _post(api_client, who, route, call_id)
    frames.clear()
    notifications.clear()
    again = _post(api_client, who, route, call_id)
    assert (first.status_code, again.status_code) == (200, 200)
    assert again.data == first.data
    assert frames == [] and notifications == []


def test_declining_a_call_the_caller_already_dropped_reads_the_end(
    api_client, user, other_user
):
    call_id = _ringing(api_client, user, other_user)
    _post(api_client, user, "video-call-hangup", call_id)
    resp = _post(api_client, other_user, "video-call-decline", call_id)
    assert resp.status_code == 200
    assert resp.data["state"] == CallState.ENDED


def test_an_accepted_call_cannot_be_declined(api_client, user, other_user):
    call = _answered(api_client, user, other_user)
    resp = _post(api_client, other_user, "video-call-decline", call.pk)
    assert resp.status_code == 409


# ── client_call_id ─────────────────────────────────────────────────────────


def test_a_repeated_place_is_one_call_and_one_ring(
    api_client, user, other_user, frames, notifications
):
    first = _place(api_client, user, other_user, client_call_id="k1")
    again = _place(api_client, user, other_user, client_call_id="k1")
    assert (first.status_code, again.status_code) == (201, 201)
    assert again.data["call"] == first.data["call"]
    assert again.data["token"]
    assert Call.objects.count() == 1
    assert [t for _u, t, _p in frames] == [SIGNAL_INCOMING]
    assert len(notifications) == 1


def test_without_a_key_a_repeated_place_is_busy(api_client, user, other_user):
    _place(api_client, user, other_user)
    assert _place(api_client, user, other_user).status_code == 409
    assert _place(api_client, user, other_user, client_call_id="").status_code == 409


def test_a_key_is_the_callers_own(api_client, user, other_user, third_user):
    first = _place(api_client, user, other_user, client_call_id="k1")
    _post(api_client, user, "video-call-hangup", first.data["call"]["id"])
    second = _place(api_client, third_user, other_user, client_call_id="k1")
    assert second.status_code == 201
    assert second.data["call"]["id"] != first.data["call"]["id"]


def test_a_key_of_a_finished_call_reads_it_without_a_token(api_client, user, other_user):
    first = _place(api_client, user, other_user, client_call_id="k1")
    _post(api_client, user, "video-call-hangup", first.data["call"]["id"])
    again = _place(api_client, user, other_user, client_call_id="k1")
    assert again.status_code == 201
    assert again.data["call"]["state"] == CallState.ENDED
    assert again.data["token"] == "" and again.data["url"] == ""
    assert again.data["ice_servers"] == []


@pytest.mark.parametrize("step", ["ensure_call_room", "mint_call_token"])
def test_a_key_whose_first_attempt_the_provider_failed_places_the_call_anew(
    api_client, user, other_user, frames, notifications, step
):
    with mock.patch.object(FakeProvider, step, side_effect=VideoProviderError("down")):
        assert _place(api_client, user, other_user, client_call_id="k1").status_code == 503
    assert {t for _u, t, _p in frames} == {SIGNAL_ENDED} and notifications == []
    frames.clear()
    again = _place(api_client, user, other_user, client_call_id="k1")
    assert again.status_code == 201 and again.data["token"]
    assert Call.objects.get(state=CallState.FAILED).client_call_id is None
    assert [t for _u, t, _p in frames] == [SIGNAL_INCOMING]
    assert [t for t, _u, _v in notifications] == ["call.incoming"]


class _Killed(BaseException):
    """The process went away: nothing downstream may catch it."""


@pytest.mark.parametrize(
    "target,name",
    [
        (services, "_stands_against_glare"),
        (FakeProvider, "ensure_call_room"),
        (FakeProvider, "mint_call_token"),
        (services, "_ring"),
    ],
    ids=["after-insert", "at-the-room", "at-the-grant", "at-the-ring"],
)
def test_a_repeat_finishes_a_ring_the_first_attempt_died_before(
    api_client, user, other_user, frames, notifications, target, name
):
    with mock.patch.object(target, name, side_effect=_Killed()):
        with pytest.raises(_Killed):
            _place(api_client, user, other_user, client_call_id="k1")
    assert frames == [] and notifications == []

    again = [_place(api_client, user, other_user, client_call_id="k1") for _ in range(2)]
    assert [r.status_code for r in again] == [201, 201]
    assert all(r.data["token"] for r in again)
    assert Call.objects.count() == 1
    assert [t for _u, t, _p in frames] == [SIGNAL_INCOMING]
    assert [t for t, _u, _v in notifications] == ["call.incoming"]


@pytest.fixture
def ring_steps(settings):
    """The steps of a ring in the order they happen, each with whether a
    transaction (and so the row lock) was open. ``at`` runs code at a step."""
    from stapel_core.comm import function, function_registry
    from stapel_core.notifications import publish as publisher

    class Steps(list):
        at = {}
        live = False

        def reach(self, name):
            self.append((name, connection.in_atomic_block))
            self.at.get(name, lambda: None)()

    steps = Steps()
    steps.at = {}
    name = "test.signalling_presence"

    def _presence(payload):
        steps.reach("presence")
        return {"live": steps.live}

    function(name)(_presence)
    settings.STAPEL_COMM = {
        **getattr(settings, "STAPEL_COMM", {}),
        "SIGNAL_TRANSPORT": lambda *a, **k: steps.reach("frame"),
    }
    settings.STAPEL_VIDEO = {**settings.STAPEL_VIDEO, "CALL_PRESENCE_FUNCTION": name}
    with mock.patch.object(publisher, "publish", lambda *a: steps.reach("push")):
        yield steps
    function_registry._providers.pop(name, None)


@pytest.mark.django_db(transaction=True)
def test_the_frame_leaves_before_presence_is_asked_and_nothing_is_locked(
    api_client, user, other_user, ring_steps
):
    """A slow presence service delays the push, not the ring or the answer."""
    assert _place(api_client, user, other_user).status_code == 201
    assert ring_steps == [("frame", False), ("presence", False), ("push", False)]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "live,step",
    [(True, "frame"), (True, "presence"), (False, "frame"), (False, "presence"), (False, "push")],
)
def test_a_ring_cut_short_at_any_step_is_rung_by_the_repeat(
    api_client, user, other_user, ring_steps, live, step
):
    def _die():
        raise _Killed()

    ring_steps.live, ring_steps.at = live, {step: _die}
    with pytest.raises(_Killed):
        _place(api_client, user, other_user, client_call_id="k1")
    ring_steps.at = {}
    ring_steps.clear()
    for _ in range(2):
        resp = _place(api_client, user, other_user, client_call_id="k1")
        assert resp.status_code == 201
    assert [name for name, _ in ring_steps] == (
        ["frame", "presence"] if live else ["frame", "presence", "push"]
    )


@pytest.mark.django_db(transaction=True)
def test_the_ring_survives_presence_timing_out(
    api_client, user, other_user, ring_steps
):
    def _time_out():
        assert ring_steps[0] == ("frame", False)
        raise TimeoutError("presence did not answer")

    ring_steps.at = {"presence": _time_out}
    assert _place(api_client, user, other_user).status_code == 201
    assert [name for name, _ in ring_steps] == ["frame", "presence", "push"]
    assert Call.objects.get().rung_at is not None


@pytest.mark.django_db(transaction=True)
def test_a_call_answered_while_presence_was_slow_is_not_pushed(
    api_client, user, other_user, ring_steps
):
    ring_steps.at = {"presence": lambda: services.accept_call(
        Call.objects.get(), other_user, "phone"
    )}
    resp = _place(api_client, user, other_user)
    assert resp.data["call"]["state"] == CallState.ACCEPTED and resp.data["token"]
    assert "push" not in [name for name, _ in ring_steps]


def test_every_push_of_one_ring_carries_one_dedup_key(
    api_client, user, other_user, monkeypatch
):
    """What the notifications consumer needs to deliver a repeated one once."""
    asked = []
    monkeypatch.setattr(
        "stapel_core.notifications.request_notification",
        lambda type, **kwargs: asked.append((type, kwargs["dedup_key"])) and False,
    )
    ids = {
        _place(api_client, user, other_user, client_call_id="k1").data["call"]["id"]
        for _ in range(2)
    }
    assert asked == [("call.incoming", *ids)] * 2


def test_a_provider_failure_after_the_frame_closes_the_ringing_screens(
    api_client, user, other_user, frames, monkeypatch
):
    """The push was refused, so a repeat goes through the provider again."""
    monkeypatch.setattr(
        "stapel_core.notifications.request_notification", lambda *a, **k: False
    )
    call_id = _place(
        api_client, user, other_user, client_call_id="k1"
    ).data["call"]["id"]
    assert [t for _u, t, _p in frames] == [SIGNAL_INCOMING]
    frames.clear()
    with mock.patch.object(
        FakeProvider, "mint_call_token", side_effect=VideoProviderError("down")
    ):
        assert _place(api_client, user, other_user, client_call_id="k1").status_code == 503
    assert {u for u, _t, _p in frames} == {str(user.pk), str(other_user.pk)}
    for _user, type, payload in frames:
        assert type == SIGNAL_ENDED
        assert payload == {
            "call_id": call_id, "state": "failed", "end_reason": "provider_error",
            "duration_seconds": 0,
        }


def test_a_repeat_sends_a_push_the_bus_refused(api_client, user, other_user, monkeypatch):
    answers, asked = [False, True, True], []
    monkeypatch.setattr(
        "stapel_core.notifications.request_notification",
        lambda type, **_: asked.append(type) or answers.pop(0),
    )
    for _ in range(3):
        resp = _place(api_client, user, other_user, client_call_id="k1")
        assert resp.status_code == 201
    assert asked == ["call.incoming"] * 2


def test_a_failing_first_attempt_does_not_close_a_call_its_repeat_rang(
    api_client, user, other_user
):
    """The client gave up waiting and asked again; the first is still running."""
    repeated = []

    def _slow_then_down(self, *args, **kwargs):
        if not repeated:
            repeated.append(None)
            repeated.append(_place(api_client, user, other_user, client_call_id="k1"))
            raise VideoProviderError("down")
        return "token"

    with mock.patch.object(FakeProvider, "mint_call_token", _slow_then_down):
        first = _place(api_client, user, other_user, client_call_id="k1")
    assert (first.status_code, repeated[1].status_code) == (503, 201)
    call = Call.objects.get()
    assert (call.state, call.client_call_id) == (CallState.RINGING, "k1")


@pytest.mark.parametrize("finished", [False, True])
@pytest.mark.parametrize("what", ["callee", "media", "thread"])
def test_a_key_is_refused_for_another_call(
    api_client, user, other_user, third_user, what, finished
):
    placed = _place(api_client, user, other_user, client_call_id="k1").data["call"]["id"]
    if finished:
        _post(api_client, user, "video-call-hangup", placed)
    body = {
        "callee_id": str((third_user if what == "callee" else other_user).pk),
        "thread_key": "another" if what == "thread" else THREAD,
        "media": "audio" if what == "media" else "video",
        "client_call_id": "k1",
    }
    resp = _post(api_client, user, "video-calls", **body)
    assert resp.status_code == 409
    assert resp.data["localizable_error"] == "error.409.video_call_key_reused"
    assert "token" not in resp.data and "call" not in resp.data
    assert Call.objects.count() == 1


def test_another_spelling_of_the_same_callee_is_the_same_request(
    api_client, user, other_user
):
    first = _place(api_client, user, other_user, client_call_id="k1")
    again = _post(
        api_client, user, "video-calls", callee_id=str(other_user.pk).upper(),
        thread_key=THREAD, client_call_id="k1",
    )
    assert again.data["call"]["id"] == first.data["call"]["id"]


@pytest.mark.parametrize("key", [{}, {"client_call_id": "k1"}])
def test_a_call_that_ended_during_provisioning_hands_out_no_token(
    api_client, user, other_user, frames, key
):
    real = FakeProvider.mint_call_token

    def _closed_meanwhile(self, room, *args, **kwargs):
        services.close_from_room(room, reason=CallEndReason.ROOM_FINISHED)
        return real(self, room, *args, **kwargs)

    with mock.patch.object(FakeProvider, "mint_call_token", _closed_meanwhile):
        resp = _place(api_client, user, other_user, **key)
    assert resp.status_code == 201
    assert resp.data["call"]["state"] == CallState.ENDED
    assert (resp.data["token"], resp.data["url"], resp.data["ice_servers"]) == ("", "", [])
    assert SIGNAL_INCOMING not in [t for _u, t, _p in frames]


def test_a_concurrent_twin_answers_with_the_same_call(api_client, user, other_user):
    """The key's row appears between the lookup and the insert."""
    placed = _place(api_client, user, other_user, client_call_id="k1").data["call"]["id"]
    real, calls = services._create_twin, []

    def _late(caller, key):
        calls.append(key)
        return None if len(calls) == 1 else real(caller, key)

    with mock.patch.object(services, "_create_twin", _late):
        resp = _place(api_client, user, other_user, client_call_id="k1")
    assert resp.status_code == 201
    assert resp.data["call"]["id"] == placed


def test_an_overlong_key_is_refused_not_truncated(api_client, user, other_user):
    resp = _place(api_client, user, other_user, client_call_id="k" * 65)
    assert resp.status_code == 400
    assert Call.objects.count() == 0


# ── Glare ──────────────────────────────────────────────────────────────────


def _forge(caller, callee, *, age=0, state=CallState.RINGING):
    """A live call written past the busy gate, as a simultaneous create is."""
    import uuid

    call_id = uuid.uuid4()
    call = Call.objects.create(
        id=call_id, thread_key=THREAD, caller=caller, callee=callee,
        room_name=room_name_for(call_id), state=state,
    )
    Call.objects.filter(pk=call_id).update(
        started_at=timezone.now() - timedelta(seconds=age)
    )
    call.refresh_from_db()
    return call


def test_the_later_of_two_crossed_creates_gives_way(
    api_client, user, other_user, frames, notifications
):
    earlier = _forge(other_user, user, age=1)
    with mock.patch.object(services, "_refuse_if_busy"):
        resp = _place(api_client, user, other_user, client_call_id="k1")
    assert resp.status_code == 409
    assert resp.data["localizable_error"] == "error.409.video_call_busy"

    loser = Call.objects.exclude(pk=earlier.pk).get()
    assert (loser.state, loser.end_reason) == (CallState.ENDED, CallEndReason.GLARE)
    # Both sides are told, and nobody was rung or notified for the loser.
    assert {(u, t) for u, t, _ in frames} == {
        (str(user.pk), SIGNAL_ENDED), (str(other_user.pk), SIGNAL_ENDED)
    }
    assert all(p["end_reason"] == "glare" for _u, _t, p in frames)
    assert notifications == []
    # The one left can be answered, and the losing key repeats its answer.
    assert _place(api_client, user, other_user, client_call_id="k1").status_code == 409
    assert _post(api_client, user, "video-call-accept", earlier.pk).status_code == 200


def test_the_earlier_of_two_crossed_creates_closes_the_other(
    api_client, user, other_user, frames
):
    """The other row committed first but started later."""
    later = _forge(other_user, user, age=-1)
    with mock.patch.object(services, "_refuse_if_busy"):
        resp = _place(api_client, user, other_user)
    assert resp.status_code == 201
    later.refresh_from_db()
    assert later.end_reason == CallEndReason.GLARE
    assert [t for _u, t, _p in frames] == [SIGNAL_ENDED, SIGNAL_ENDED, SIGNAL_INCOMING]


def test_two_crossed_rings_can_be_answered(api_client, user, other_user):
    """Two rows neither create could see: the winner answers, not neither."""
    winner = _forge(user, other_user, age=2)
    loser = _forge(other_user, user, age=1)
    resp = _post(api_client, other_user, "video-call-accept", winner.pk)
    assert resp.status_code == 200
    loser.refresh_from_db()
    assert (loser.state, loser.end_reason) == (CallState.ENDED, CallEndReason.GLARE)


def test_answering_the_losing_ring_closes_it_and_leaves_the_other(
    api_client, user, other_user
):
    winner = _forge(user, other_user, age=2)
    loser = _forge(other_user, user, age=1)
    resp = _post(api_client, user, "video-call-accept", loser.pk)
    assert resp.status_code == 409
    loser.refresh_from_db()
    assert loser.end_reason == CallEndReason.GLARE
    assert _post(api_client, other_user, "video-call-accept", winner.pk).status_code == 200


def test_equal_starts_fall_back_to_the_lower_id(user, other_user):
    one, two = _forge(user, other_user), _forge(other_user, user)
    Call.objects.update(started_at=one.started_at)
    two.refresh_from_db()
    expected = min((one, two), key=lambda c: str(c.pk))
    assert min((one, two), key=services._precedence) is expected


def test_a_ring_past_its_deadline_outranks_nothing(api_client, user, other_user):
    dead = _forge(user, other_user, age=120)
    live = _forge(other_user, user, age=1)
    assert _post(api_client, user, "video-call-accept", live.pk).status_code == 200
    dead.refresh_from_db()
    assert dead.state == CallState.MISSED


def test_a_call_closed_while_its_room_was_provisioned_never_rings(
    api_client, user, other_user, frames
):
    def _closed_meanwhile(call):
        Call.objects.filter(pk=call.pk).update(
            state=CallState.ENDED, end_reason=CallEndReason.GLARE
        )

    with mock.patch.object(services, "_provision_room", _closed_meanwhile):
        assert _place(api_client, user, other_user).status_code == 409
    assert SIGNAL_INCOMING not in [t for _u, t, _p in frames]


def test_the_losing_call_writes_no_thread_line():
    from stapel_video.calls.thread import call_body

    assert call_body(Call(state=CallState.ENDED, end_reason=CallEndReason.GLARE)) == ""


def test_several_locks_are_taken_in_primary_key_order(user, other_user):
    query = services._lock_live_calls(_forge(user, other_user)).query
    assert query.select_for_update
    assert query.order_by == ("pk",)


# ── Under real concurrency ─────────────────────────────────────────────────


def _at_once(*targets):
    """Run the targets in parallel threads; a refusal is an outcome, not an error."""
    barrier, errors = threading.Barrier(len(targets)), []

    def _wrap(target):
        try:
            barrier.wait(timeout=10)
            target()
        except (services.CallBusy, services.InvalidCallState):
            pass
        except Exception as exc:
            errors.append(repr(exc))
        finally:
            connection.close()

    threads = [threading.Thread(target=_wrap, args=(t,)) for t in targets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []


def _the_call_left():
    assert Call.objects.filter(end_reason=CallEndReason.GLARE).count() == 1
    return Call.objects.get(state__in=("ringing", "accepted"))


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_crossed_creates_under_real_concurrency(user, other_user):
    """Both parties place at once, both past the busy gate, many times over."""
    from django.test import RequestFactory

    real_gate = services._refuse_if_busy

    def _create(caller, callee):
        request = RequestFactory().post("/")
        request.user = caller
        services.create_call(
            caller, callee_id=callee.pk, request=request, thread_key=THREAD
        )

    for _ in range(25):
        Call.objects.all().delete()
        both_past = threading.Barrier(2)

        def _gate(*ids):
            real_gate(*ids)
            both_past.wait(timeout=10)

        with mock.patch.object(services, "_refuse_if_busy", _gate):
            _at_once(
                lambda: _create(user, other_user), lambda: _create(other_user, user)
            )
        live = _the_call_left()
        services.accept_call(live, live.callee)  # and it can be answered


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_crossed_accepts_under_real_concurrency(user, other_user):
    """Both parties answer the other's ring at once, many times over."""
    for _ in range(25):
        Call.objects.all().delete()
        one, two = _forge(user, other_user), _forge(other_user, user)
        _at_once(
            lambda: services.accept_call(one, other_user),
            lambda: services.accept_call(two, user),
        )
        assert _the_call_left().state == CallState.ACCEPTED


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_a_cancel_racing_the_ring_timeout_under_real_concurrency(
    user, other_user, notifications
):
    """Both endings run at once; the callee is notified of one missed call."""
    for _ in range(25):
        Call.objects.all().delete()
        notifications.clear()
        call_id = _forge(user, other_user).pk
        cancelled, expired = (Call.objects.get(pk=call_id) for _ in range(2))
        _at_once(
            lambda: services.hangup_call(cancelled, user),
            lambda: services.expire_call(expired),
        )
        assert [t for t, _u, _v in notifications] == ["call.missed"]


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_a_repeat_racing_its_first_attempt_rings_once_under_real_concurrency(
    user, other_user, frames, notifications
):
    """The first is past its insert, the repeat finds the row, both reach the ring."""
    from django.test import RequestFactory

    request = RequestFactory().post("/")
    request.user = user
    for _ in range(25):
        Call.objects.all().delete()
        frames.clear()
        notifications.clear()
        first, repeat = (
            Call.objects.get(pk=pk) for pk in [_forge(user, other_user).pk] * 2
        )
        _at_once(
            lambda: services._connect_caller(first, user, None, request),
            lambda: services._connect_caller(repeat, user, None, request),
        )
        # Told apart by nothing: one overlay, and one push once deduplicated.
        assert {(t, p["call_id"]) for _u, t, p in frames} == {
            (SIGNAL_INCOMING, str(first.pk))
        }
        assert {(t, v["call_id"]) for t, _u, v in notifications} == {
            ("call.incoming", str(first.pk))
        }


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_accept_does_not_wait_for_presence_under_real_concurrency(
    api_client, user, other_user, ring_steps
):
    """Presence hangs until the call has been answered: the frame is out."""
    asked, answered = threading.Event(), threading.Event()
    in_time = []

    def _slow():
        assert ring_steps == [("frame", False), ("presence", False)]
        asked.set()
        in_time.append(answered.wait(timeout=10))

    ring_steps.at = {"presence": _slow}

    def _accept():
        assert asked.wait(timeout=10)
        services.accept_call(Call.objects.get(), other_user, "phone")
        answered.set()

    _at_once(lambda: _place(api_client, user, other_user), _accept)
    assert in_time == [True]


# ── The caller gives up ────────────────────────────────────────────────────


def test_a_cancelled_ring_reaches_the_callee_on_both_channels(
    api_client, user, other_user, frames, notifications
):
    call_id = _ringing(api_client, user, other_user)
    frames.clear()
    notifications.clear()
    resp = _post(api_client, user, "video-call-hangup", call_id)
    assert resp.data["state"] == CallState.ENDED

    ended = [p for u, t, p in frames if u == str(other_user.pk) and t == SIGNAL_ENDED]
    assert ended == [{
        "call_id": call_id, "state": "ended", "end_reason": "hangup",
        "duration_seconds": 0,
    }]
    ((type, to, variables),) = notifications
    assert (type, to) == ("call.missed", str(other_user.pk))
    assert variables["call_id"] == call_id
    assert variables["expires_at"]
    assert (variables["state"], variables["end_reason"]) == ("ended", "hangup")


def test_a_cancel_is_notified_exactly_as_a_timeout_is(
    api_client, user, other_user, monkeypatch
):
    """Same published event but for the outcome.

    Preferences and quiet hours are applied by the notifications service from
    the type and the recipient, so an identical envelope is treated alike.
    """
    from stapel_core.notifications import publish as publisher

    published = []
    monkeypatch.setattr(
        publisher, "publish",
        lambda topic, event: published.append((topic, event.event_type, event.payload)),
    )
    cancelled = Call.objects.get(pk=_ringing(api_client, user, other_user))
    published.clear()
    services.hangup_call(cancelled, user)

    timed_out = Call.objects.get(pk=_ringing(api_client, user, other_user))
    published.pop()  # the second ring
    services.expire_call(timed_out)

    assert len(published) == 2
    (topic_a, event_a, by_cancel), (topic_b, event_b, by_timeout) = published
    assert (topic_a, event_a) == (topic_b, event_b)
    cancel_vars, timeout_vars = by_cancel.pop("variables"), by_timeout.pop("variables")
    assert by_cancel == by_timeout
    assert by_cancel["notification_type"] == "call.missed"
    assert by_cancel["user_id"] == str(other_user.pk)
    assert set(cancel_vars) == set(timeout_vars)
    differs = {k for k in cancel_vars if cancel_vars[k] != timeout_vars[k]}
    assert differs == {"call_id", "expires_at", "state", "end_reason"}


@pytest.mark.parametrize("first", ["hangup", "timeout"])
def test_a_cancel_and_a_timeout_request_one_missed_call(
    api_client, user, other_user, notifications, first
):
    call_id = _ringing(api_client, user, other_user)
    notifications.clear()
    # Two workers, each holding a copy read while it still rang.
    one, two = (Call.objects.get(pk=call_id) for _ in range(2))
    endings = [
        lambda: services.hangup_call(one, user), lambda: services.expire_call(two)
    ]
    for ending in endings if first == "hangup" else reversed(endings):
        ending()
    assert [t for t, _u, _v in notifications] == ["call.missed"]


def test_nobody_misses_a_call_they_ended_or_answered(
    api_client, user, other_user, notifications
):
    call_id = _ringing(api_client, user, other_user)
    _post(api_client, other_user, "video-call-hangup", call_id)
    call = _answered(api_client, user, other_user)
    _post(api_client, user, "video-call-hangup", call.pk)
    assert "call.missed" not in [t for t, _u, _v in notifications]


def test_a_hangup_racing_an_accept_is_not_a_missed_call(
    api_client, user, other_user, notifications
):
    """The caller's instance predates the accept; the row does not."""
    stale = Call.objects.get(pk=_ringing(api_client, user, other_user))
    _post(api_client, other_user, "video-call-accept", stale.pk)
    ended = services.hangup_call(stale, user)
    assert ended.answered_at is not None
    assert "call.missed" not in [t for t, _u, _v in notifications]


# ── A departure ───────────────────────────────────────────────────


def _webhook(api_client, call, user, *, at=None, event="participant_left"):
    at = at or timezone.now()
    body = json.dumps({
        "event": event,
        "created_at": int(at.timestamp()),
        "room": {"name": call.room_name, "sid": "RM_1"},
        "participant": {
            "identity": f"{user.pk}_tab-{user.username}",
            "joined_at": int(at.timestamp()) - 60,
        },
    }).encode()
    resp = api_client.post(
        reverse("video-webhook"), body, content_type="application/json",
        HTTP_AUTHORIZATION="valid",
    )
    assert resp.status_code == 200


def _roster(call, *users):
    FakeProvider.live = {
        call.room_name: [{"identity": f"{u.pk}_x", "joined_at": 1} for u in users]
    }


@pytest.fixture
def connected(api_client, user, other_user):
    """An answered call well past the connect grace, both parties in the room."""
    call = _answered(api_client, user, other_user)
    Call.objects.filter(pk=call.pk).update(
        started_at=timezone.now() - timedelta(minutes=5),
        answered_at=timezone.now() - timedelta(minutes=5),
    )
    call.refresh_from_db()
    _roster(call, user, other_user)
    return call


@pytest.fixture
def settled(connected, settings):
    """The same call on a host that gives a dropped party time to return."""
    settings.STAPEL_VIDEO = {**settings.STAPEL_VIDEO, "CALL_RECONNECT_GRACE_SECONDS": 20}
    return connected


def test_by_default_a_departure_ends_the_call_at_once(
    api_client, user, other_user, connected, frames
):
    left = timezone.now() - timedelta(seconds=3)
    _webhook(api_client, connected, user, at=left)
    connected.refresh_from_db()
    assert (connected.state, connected.end_reason) == (
        CallState.ENDED, CallEndReason.REMOTE_LEFT
    )
    assert connected.ended_at == left.replace(microsecond=0)
    assert connected.peer_left_at is None
    assert {u for u, t, _ in frames if t == SIGNAL_ENDED} == {
        str(user.pk), str(other_user.pk)
    }


def test_by_default_a_departure_right_after_accept_does_not_wait(
    api_client, user, other_user
):
    """The connect grace is the sweeper's; it does not hold a reported end."""
    call = _answered(api_client, user, other_user)
    _webhook(api_client, call, user)
    call.refresh_from_db()
    assert call.end_reason == CallEndReason.REMOTE_LEFT


def test_by_default_the_first_sweep_closes_a_call_short_of_a_party(
    other_user, connected
):
    _roster(connected, other_user)
    assert sweep_calls()["reconciled"] == 1
    connected.refresh_from_db()
    assert connected.end_reason == CallEndReason.RECONCILED


def test_a_window_left_open_when_the_host_turns_it_off_closes(
    api_client, user, other_user, settled, settings
):
    _webhook(api_client, settled, user)
    settings.STAPEL_VIDEO = {**settings.STAPEL_VIDEO, "CALL_RECONNECT_GRACE_SECONDS": 0}
    _roster(settled, other_user)
    assert sweep_calls()["reconciled"] == 1


def test_a_departure_within_the_window_ends_nothing(api_client, user, other_user, settled):
    _webhook(api_client, settled, user)
    _roster(settled, other_user)
    assert sweep_calls(now=timezone.now() + timedelta(seconds=15))["reconciled"] == 0
    settled.refresh_from_db()
    assert settled.state == CallState.ACCEPTED
    assert settled.peer_left_at is not None


def test_a_departure_beyond_the_window_ends_the_call_as_of_the_departure(
    api_client, user, other_user, settled, frames
):
    _webhook(api_client, settled, user)
    _roster(settled, other_user)
    assert sweep_calls(now=timezone.now() + timedelta(seconds=21))["reconciled"] == 1
    settled.refresh_from_db()
    assert (settled.state, settled.end_reason) == (
        CallState.ENDED, CallEndReason.REMOTE_LEFT
    )
    # The wait is not billed as conversation.
    assert settled.ended_at == settled.peer_left_at
    assert {u for u, t, _ in frames if t == SIGNAL_ENDED} == {
        str(user.pk), str(other_user.pk)
    }


def test_a_party_who_came_back_keeps_the_call(api_client, user, other_user, settled):
    _webhook(api_client, settled, user)
    assert sweep_calls(now=timezone.now() + timedelta(seconds=60))["reconciled"] == 0
    settled.refresh_from_db()
    assert settled.state == CallState.ACCEPTED
    assert settled.peer_left_at is None


def test_a_redelivered_departure_does_not_move_the_window_back(
    api_client, user, settled
):
    now = timezone.now()
    _webhook(api_client, settled, user, at=now - timedelta(seconds=5))
    settled.refresh_from_db()
    opened = settled.peer_left_at
    _webhook(api_client, settled, user, at=now - timedelta(seconds=40))
    settled.refresh_from_db()
    assert settled.peer_left_at == opened


@pytest.mark.parametrize("grace", [None, 20], ids=["defaults", "with-window"])
def test_a_departure_while_ringing_does_not_touch_the_ring(
    api_client, user, other_user, settings, grace
):
    if grace is not None:
        settings.STAPEL_VIDEO = {
            **settings.STAPEL_VIDEO, "CALL_RECONNECT_GRACE_SECONDS": grace
        }
    call = Call.objects.get(pk=_ringing(api_client, user, other_user))
    _webhook(api_client, call, user)
    call.refresh_from_db()
    assert call.state == CallState.RINGING
    assert call.peer_left_at is None
    assert _post(api_client, other_user, "video-call-accept", call.pk).status_code == 200


@pytest.mark.parametrize("event", ["participant_left", "room_finished"])
@pytest.mark.parametrize("grace", [None, 20], ids=["defaults", "with-window"])
def test_a_report_from_the_ring_that_arrives_after_the_answer_is_ignored(
    api_client, user, other_user, settings, grace, event
):
    if grace is not None:
        settings.STAPEL_VIDEO = {
            **settings.STAPEL_VIDEO, "CALL_RECONNECT_GRACE_SECONDS": grace
        }
    call = _answered(api_client, user, other_user)
    _webhook(
        api_client, call, user, at=call.answered_at - timedelta(seconds=3), event=event
    )
    call.refresh_from_db()
    assert call.state == CallState.ACCEPTED
    assert call.peer_left_at is None


def test_a_call_never_ends_before_it_was_answered(api_client, user, other_user):
    """The media server's stamps are whole seconds, rounded down."""
    call = _answered(api_client, user, other_user)
    answered = timezone.now().replace(microsecond=700_000) - timedelta(seconds=2)
    Call.objects.filter(pk=call.pk).update(answered_at=answered)
    _webhook(api_client, call, user, at=answered)
    call.refresh_from_db()
    assert call.end_reason == CallEndReason.REMOTE_LEFT
    assert call.ended_at == answered


def test_an_explicit_hangup_does_not_wait(api_client, user, other_user, settled):
    _webhook(api_client, settled, user)
    resp = _post(api_client, other_user, "video-call-hangup", settled.pk)
    assert resp.data["state"] == CallState.ENDED


def test_a_departure_nobody_reported_gets_the_same_window(
    api_client, user, other_user, settled
):
    _roster(settled, other_user)
    now = timezone.now()
    assert sweep_calls(now=now)["reconciled"] == 0
    assert sweep_calls(now=now + timedelta(seconds=10))["reconciled"] == 0
    assert sweep_calls(now=now + timedelta(seconds=20))["reconciled"] == 1
    settled.refresh_from_db()
    assert settled.end_reason == CallEndReason.RECONCILED


def test_a_return_closes_the_window_at_once(api_client, user, other_user, settled):
    now = timezone.now()
    _webhook(api_client, settled, other_user, at=now - timedelta(seconds=8))
    _roster(settled, user, other_user)
    _webhook(
        api_client, settled, other_user, at=now - timedelta(seconds=5),
        event="participant_joined",
    )
    settled.refresh_from_db()
    assert settled.peer_left_at is None and settled.peer_left_reason is None


def test_the_other_partys_reload_does_not_close_the_window(
    api_client, user, other_user, settled
):
    _webhook(api_client, settled, user)
    _roster(settled, other_user)
    _webhook(api_client, settled, other_user, event="participant_joined")
    settled.refresh_from_db()
    assert settled.peer_left_at is not None


@pytest.fixture
def fourth_user(db):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.create_user(
        username="dan", email="dan@example.com", password="x"
    )


def test_a_recovered_call_makes_its_party_busy(
    api_client, user, other_user, third_user, settled
):
    """They are back in the room, though no event has said so yet."""
    _webhook(api_client, settled, other_user, at=timezone.now() - timedelta(seconds=8))
    _roster(settled, user, other_user)
    assert _place(api_client, user, third_user).status_code == 409
    settled.refresh_from_db()
    assert settled.state == CallState.ACCEPTED and settled.peer_left_at is None


def test_placing_a_call_ends_the_one_its_party_was_left_alone_in(
    api_client, user, other_user, third_user, settled
):
    _webhook(api_client, settled, other_user)
    _roster(settled, user)
    assert _place(api_client, user, third_user).status_code == 201
    settled.refresh_from_db()
    assert settled.end_reason == CallEndReason.REMOTE_LEFT


def test_a_call_that_cannot_be_placed_costs_nothing(
    api_client, user, other_user, third_user, fourth_user, settled
):
    _webhook(api_client, settled, other_user)
    _roster(settled, user)
    _place(api_client, third_user, fourth_user)
    assert _place(api_client, user, third_user).status_code == 409
    settled.refresh_from_db()
    assert settled.state == CallState.ACCEPTED


def test_an_unreadable_roster_ends_nothing(
    api_client, user, other_user, third_user, settled
):
    _webhook(api_client, settled, other_user)
    with mock.patch.object(
        FakeProvider, "list_participants", side_effect=VideoProviderError("down")
    ):
        assert _place(api_client, user, third_user).status_code == 409
        _webhook(api_client, settled, other_user, event="participant_joined")
    settled.refresh_from_db()
    assert settled.state == CallState.ACCEPTED


def test_a_third_caller_is_not_kept_out_by_a_call_that_is_over(
    api_client, user, other_user, third_user, settled
):
    """Nobody sweeps and neither party reads."""
    for party in (user, other_user):
        _webhook(api_client, settled, party, at=timezone.now() - timedelta(minutes=4))
    FakeProvider.live = {}
    assert _place(api_client, third_user, user).status_code == 201
    settled.refresh_from_db()
    assert settled.end_reason == CallEndReason.REMOTE_LEFT


def test_a_third_caller_is_not_kept_out_by_a_ring_past_its_deadline(
    api_client, user, other_user, third_user
):
    dead = _forge(user, other_user, age=120)
    assert _place(api_client, third_user, user).status_code == 201
    dead.refresh_from_db()
    assert dead.state == CallState.MISSED


def test_the_sweep_judges_the_row_as_it_is_now(
    api_client, user, other_user, settled
):
    """They came back and left again while the pass was busy with other rooms."""
    now = timezone.now()
    _webhook(api_client, settled, other_user, at=now - timedelta(seconds=25))
    stale = Call.objects.get(pk=settled.pk)
    _webhook(api_client, settled, other_user, at=now - timedelta(seconds=1))
    _roster(settled, user)
    assert sweeper._reconcile([stale], now) == (0, 1)
    settled.refresh_from_db()
    assert settled.state == CallState.ACCEPTED


@pytest.mark.parametrize("change", ["left-again", "came-back"])
def test_an_event_that_lands_during_the_roster_read_voids_the_judgement(
    api_client, user, other_user, settled, change
):
    now = timezone.now()
    _webhook(api_client, settled, other_user, at=now - timedelta(seconds=25))
    newer = now - timedelta(seconds=1) if change == "left-again" else None

    def _roster_read(self, room):
        Call.objects.filter(pk=settled.pk).update(peer_left_at=newer)
        return [{"user_id": str(user.pk), "identity": f"{user.pk}_x"}]

    with mock.patch.object(FakeProvider, "list_participants", _roster_read):
        assert sweep_calls(now=now)["reconciled"] == 0
    settled.refresh_from_db()
    assert (settled.state, settled.peer_left_at) == (CallState.ACCEPTED, newer)


@pytest.mark.parametrize("grace", [0, 20])
def test_one_person_on_two_devices_is_alone(
    api_client, user, other_user, settled, settings, grace
):
    settings.STAPEL_VIDEO = {
        **settings.STAPEL_VIDEO, "CALL_RECONNECT_GRACE_SECONDS": grace
    }
    FakeProvider.live = {settled.room_name: [
        {"identity": f"{other_user.pk}_{device}", "joined_at": 1}
        for device in ("phone", "laptop")
    ]}
    now = timezone.now()
    sweep_calls(now=now)
    sweep_calls(now=now + timedelta(seconds=21))
    settled.refresh_from_db()
    assert settled.state == CallState.ENDED


@pytest.mark.parametrize(
    "window,schedule,warns",
    [
        (20, {"x": {"task": "other"}}, True),
        (20, {"x": {"task": CALL_SWEEP_TASK_NAME, "schedule": 60}}, True),
        (20, {"x": {"task": CALL_SWEEP_TASK_NAME, "schedule": timedelta(seconds=10)}}, False),
        (20, {"x": {"task": CALL_SWEEP_TASK_NAME, "schedule": object()}}, False),
        (20, {}, False),
        (0, {"x": {"task": "other"}}, False),
    ],
    ids=["missing", "too-slow", "fine", "a-crontab", "no-beat-here", "no-window"],
)
def test_w009_a_window_needs_a_sweeper(settings, window, schedule, warns):
    from stapel_video.checks import check_reconnect_window_has_a_sweeper

    settings.STAPEL_VIDEO = {
        **settings.STAPEL_VIDEO, "CALL_RECONNECT_GRACE_SECONDS": window
    }
    settings.CELERY_BEAT_SCHEDULE = schedule
    found = [m.id for m in check_reconnect_window_has_a_sweeper(None)]
    assert found == (["stapel_video.W009"] if warns else [])


@pytest.mark.parametrize(
    "installed,push,warns",
    [
        ("0.28.4", True, True), ("0.29.0", True, False), ("1.0.0", True, False),
        (None, True, False), ("0.28.4", False, False),
    ],
)
def test_w010_the_ring_push_needs_a_consumer_that_deduplicates(
    settings, monkeypatch, installed, push, warns
):
    from importlib import metadata

    from stapel_video.checks import check_notifications_deduplicates_the_ring

    def _version(name):
        assert name == "stapel-notifications"
        if installed is None:
            raise metadata.PackageNotFoundError(name)
        return installed

    monkeypatch.setattr(metadata, "version", _version)
    settings.STAPEL_VIDEO = {**settings.STAPEL_VIDEO, "CALL_NOTIFY_ON_RING": push}
    found = [m.id for m in check_notifications_deduplicates_the_ring(None)]
    assert found == (["stapel_video.W010"] if warns else [])


def test_a_read_closes_the_window_without_a_sweeper(api_client, user, other_user, settled):
    _webhook(api_client, settled, user, at=timezone.now() - timedelta(seconds=30))
    _roster(settled, other_user)
    api_client.force_authenticate(user=other_user)
    assert api_client.get(reverse("video-call-active")).data["call"] is None
    settled.refresh_from_db()
    assert settled.end_reason == CallEndReason.REMOTE_LEFT


class RosterlessProvider(FakeProvider):
    def list_participants(self, provider_room_ref):
        raise NotImplementedError


@pytest.mark.parametrize("returned", [True, False])
def test_without_a_roster_the_open_spans_decide(
    api_client, user, other_user, settled, settings, returned
):
    settings.STAPEL_VIDEO = {
        **settings.STAPEL_VIDEO,
        "VIDEO_PROVIDER": "stapel_video.tests.test_call_signalling.RosterlessProvider",
    }
    now = timezone.now()
    _webhook(api_client, settled, other_user, at=now, event="participant_joined")
    _webhook(api_client, settled, user, at=now)
    if returned:
        _webhook(
            api_client, settled, user,
            at=now + timedelta(seconds=5), event="participant_joined",
        )
    sweep_calls(now=now + timedelta(seconds=30))
    settled.refresh_from_db()
    assert settled.state == (CallState.ACCEPTED if returned else CallState.ENDED)


# ── The ring push ──────────────────────────────────────────────────────────


@pytest.fixture
def live_callee(settings):
    """The presence oracle says the callee has a live socket."""
    from stapel_core.comm import function, function_registry

    name = "test.signalling_is_live"
    function(name)(lambda payload: {"live": True, "sessions": 1})
    settings.STAPEL_VIDEO = {**settings.STAPEL_VIDEO, "CALL_PRESENCE_FUNCTION": name}
    yield
    function_registry._providers.pop(name, None)


def test_a_live_callee_is_not_pushed_by_default(
    api_client, user, other_user, notifications, live_callee
):
    _place(api_client, user, other_user)
    assert notifications == []


def test_a_live_callee_is_pushed_when_the_host_asks(
    api_client, user, other_user, notifications, live_callee, settings
):
    settings.STAPEL_VIDEO = {**settings.STAPEL_VIDEO, "CALL_NOTIFY_WHEN_LIVE": True}
    _place(api_client, user, other_user)
    assert [t for t, _u, _v in notifications] == ["call.incoming"]


def test_the_master_switch_outranks_the_live_one(
    api_client, user, other_user, notifications, settings
):
    settings.STAPEL_VIDEO = {
        **settings.STAPEL_VIDEO,
        "CALL_NOTIFY_ON_RING": False, "CALL_NOTIFY_WHEN_LIVE": True,
    }
    _place(api_client, user, other_user)
    assert notifications == []


def test_the_ring_push_says_when_it_expires_and_sends_no_link_by_default(
    api_client, user, other_user, notifications
):
    """A link nobody asked for would outrank the notification type's own."""
    call = _place(api_client, user, other_user).data["call"]
    ((_type, _to, variables),) = notifications
    assert variables["call_id"] == call["id"]
    assert variables["expires_at"] == call["expires_at"]
    assert "url" not in variables and "push_url" not in variables


def test_the_ring_push_leads_where_the_host_says(
    api_client, user, other_user, notifications, settings
):
    settings.STAPEL_VIDEO = {
        **settings.STAPEL_VIDEO, "CALL_INCOMING_URL": "/calls/{call_id}"
    }
    call = _place(api_client, user, other_user).data["call"]
    ((_type, _to, variables),) = notifications
    assert variables["expires_at"] == call["expires_at"]
    assert variables["url"] == variables["push_url"] == f"/calls/{call['id']}"


@pytest.mark.parametrize(
    "target,expected",
    [
        ("https://app.example.test/c?t={thread_key}", "https://app.example.test/c?t=a%2Fb"),
        (lambda call: f"/x/{call.media}", "/x/video"),
        ("", ""),
        ("/calls/{no_such_field}", ""),
    ],
)
def test_the_link_is_the_hosts_to_shape(user, other_user, settings, target, expected):
    from stapel_video.calls.notify import incoming_url

    settings.STAPEL_VIDEO = {**settings.STAPEL_VIDEO, "CALL_INCOMING_URL": target}
    assert incoming_url(Call(caller=user, callee=other_user, thread_key="a/b")) == expected


@pytest.mark.parametrize("extra, warns", [
    ({}, False),
    ({"CALL_PARTICIPANTS_FUNCTION": "video_test.w010_members"}, True),
    ({"CALL_PARTICIPANTS_FUNCTION": ""}, False),
    ({"CALL_AUTHORIZER": "stapel_video.calls.authorize.allow_any"}, True),
], ids=["unrouted", "routed", "no function", "own authorizer"])
def test_w010_is_silent_where_no_call_can_be_placed(settings, monkeypatch, extra, warns):
    """A host that uses only rooms never gave the default authorizer its answer."""
    from importlib import metadata

    from stapel_core.comm import function_registry

    from stapel_video.checks import check_notifications_deduplicates_the_ring

    name = "video_test.w010_members"
    function_registry.register(name, lambda payload: {})
    monkeypatch.setattr(metadata, "version", lambda _name: "0.28.4")
    settings.STAPEL_VIDEO = {"VIDEO_PROVIDER": "stapel_video.tests.fakeprovider.FakeProvider", **extra}
    try:
        found = check_notifications_deduplicates_the_ring(None)
    finally:
        function_registry._providers.pop(name, None)
    assert [m.id for m in found] == (["stapel_video.W010"] if warns else [])
    assert all("0.36.1" in m.hint for m in found)


@pytest.mark.parametrize("extra, told", [
    ({}, True),
    ({"CALL_RECONNECT_GRACE_SECONDS": 20}, False),
    ({"CALL_AUTHORIZER": "stapel_video.calls.authorize.thread_participants"}, False),
], ids=["calls without a grace", "with one", "no calls"])
def test_i002_says_that_one_dropped_connection_ends_a_call(settings, extra, told):
    from stapel_video.checks import check_a_dropped_connection_ends_a_call

    settings.STAPEL_VIDEO = {
        **settings.STAPEL_VIDEO, "CALL_PARTICIPANTS_FUNCTION": "", **extra,
    }
    found = check_a_dropped_connection_ends_a_call(None)
    assert [m.id for m in found] == (["stapel_video.I002"] if told else [])
    assert all(m.level < 30 for m in found)
