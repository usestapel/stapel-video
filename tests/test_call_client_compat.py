"""The released web client against this server, scenario by scenario.

``WebClient`` is @stapel/video-react 0.4.1 reduced to what it does on the wire:
which endpoint each verb calls, what it keeps from the answer, and how it
reacts to a refusal and to a frame. The functions name the module they mirror
(``callQueries``, ``CallsProvider``, ``callInbox``, ``CallRoute``). It is a
model of a published artifact: when a scenario here fails, the server broke a
client that is already in people's browsers, so change the server.

Every scenario runs three times: on this library's defaults, on a deployment
that spells its call settings out, and with a reconnect window.
"""
import json
from datetime import datetime, timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from stapel_video.calls import services
from stapel_video.calls.models import Call
from stapel_video.calls.sweeper import sweep_calls
from stapel_video.tests.fakeprovider import FakeProvider

pytestmark = pytest.mark.django_db

THREAD = "conv-compat"

#: What 0.4.1's ``decodeCallEvent`` reads per type. Any other type decodes to
#: nothing and any other field is never looked at.
KNOWN_FRAMES = {
    "call.incoming": {
        "call_id", "caller_id", "thread_key", "media", "started_at", "expires_at",
    },
    "call.accepted": {"call_id", "answered_at"},
    "call.declined": {"call_id"},
    "call.ended": {"call_id", "state", "end_reason", "duration_seconds"},
}
#: Fields this server adds on top of them.
ADDED_FIELDS = {"call.accepted": {"answered_by_session"}, "call.declined": {"answered_by_session"}}


class Refused(Exception):
    """The mutation rejected. 0.4.1 keeps the error and changes nothing else."""

    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(f"{status} {code}")


class WebClient:
    """One browser tab running ``<CallsProvider>`` and ``<CallRoute>``."""

    def __init__(self, world, user, session=None):
        self.world, self.user, self.session = world, user, session
        self.cached = None  # the `active` query
        self.held = None  # {"call_id", "token", "url"}
        self.absent_once = False
        self.error = None
        world.tabs.append(self)
        self.refresh()  # the read on mount

    # ── transport ──────────────────────────────────────────────────────

    def _request(self, method, route, call_id=None, body=None):
        api = self.world.api
        api.force_authenticate(user=self.user)
        path = reverse(route, args=[call_id] if call_id else [])
        self.world.requests.append((str(self.user.pk), route))
        resp = getattr(api, method)(path, body or {}, format="json")
        if resp.status_code >= 400:
            self.error = resp.data["localizable_error"]
            raise Refused(resp.status_code, self.error)
        self.error = None
        return resp.data

    def _session(self):
        return {"client_session_id": self.session} if self.session else {}

    # ── callQueries.useActiveCall ──────────────────────────────────────

    def refresh(self):
        self.cached = self._request("get", "video-call-active")["call"]
        # The provider's withdrawal effect: a different live call drops the
        # grant at once, an absence has to be confirmed by a second read.
        if self.held is None:
            return
        if self.call is not None:
            self.absent_once = False
            if self.call["id"] != self.held["call_id"]:
                self.held = None
        elif self.absent_once:
            self.held, self.absent_once = None, False
        else:
            self.absent_once = True
            self.refresh()

    @property
    def call(self):
        call = self.cached
        if call is None or call["state"] not in ("ringing", "accepted"):
            return None
        if call["state"] == "ringing" and call["expires_at"]:
            if datetime.fromisoformat(call["expires_at"]) <= timezone.now():
                return None
        return call

    # ── CallsProvider's verbs ──────────────────────────────────────────

    def place(self, callee, media="video"):
        answer = self._request("post", "video-calls", body={
            **self._session(), "callee_id": str(callee.pk),
            "thread_key": THREAD, "media": media,
        })
        self._hold(answer)
        self.world.deliver()
        return answer["call"]["id"]

    def accept(self):
        answer = self._request(
            "post", "video-call-accept", self.call["id"], self._session()
        )
        self._hold(answer)
        self.world.deliver()

    def _hold(self, answer):
        assert answer["token"] and answer["url"]
        self.cached = answer["call"]
        self.held = {
            "call_id": answer["call"]["id"],
            "token": answer["token"], "url": answer["url"],
        }

    def _finish(self, route):
        self._request("post", route, self.call["id"])
        self.cached = self.held = None
        self.world.deliver()

    def decline(self):
        self._finish("video-call-decline")

    def hangup(self):
        self._finish("video-call-hangup")

    def press_reconnect(self):
        """``CallRoute.onReconnect`` — only a mounted call panel has it."""
        assert self.in_call
        answer = self._request(
            "post", "video-call-token", self.call["id"], self._session()
        )
        self.held = {"call_id": self.call["id"], "token": answer["token"], "url": answer["url"]}

    # ── callInbox.decodeCallEvent + CallsProvider.onEvent ───────────────

    def on_frame(self, type, payload):
        if type not in KNOWN_FRAMES or not payload.get("call_id"):
            return
        if type in ("call.declined", "call.ended"):
            if self.held and self.held["call_id"] == payload["call_id"]:
                self.held = None
        self.refresh()

    # ── what is on screen ──────────────────────────────────────────────

    @property
    def rings(self):
        call = self.call
        return bool(
            call and call["state"] == "ringing" and call["callee_id"] == str(self.user.pk)
        )

    @property
    def calling(self):
        call = self.call
        return bool(
            call and call["state"] == "ringing" and call["caller_id"] == str(self.user.pk)
        )

    @property
    def in_call(self):
        """``CallRoute``: an accepted call and a grant for it."""
        call = self.call
        return bool(
            call and call["state"] == "accepted"
            and self.held and self.held["call_id"] == call["id"]
        )

    @property
    def idle(self):
        return not (self.rings or self.calling or self.in_call)

    def close(self):
        self.world.tabs.remove(self)


class World:
    """The server, its sockets, and what it asked of its neighbours."""

    def __init__(self, api):
        self.api = api
        self.tabs, self.requests = [], []
        self.queue, self.frames = [], []
        self.frames_first = False
        self.pushes, self.lines = [], []

    def send(self, user_id, type, payload):
        self.queue.append((str(user_id), type, payload))
        self.frames.append((str(user_id), type, payload))
        if self.frames_first:
            self.deliver()

    def deliver(self):
        while self.queue:
            user_id, type, payload = self.queue.pop(0)
            for tab in list(self.tabs):
                if str(tab.user.pk) == user_id:
                    tab.on_frame(type, payload)

    def media_reports(self, event, call_id, user):
        now = int(timezone.now().timestamp())
        body = json.dumps({
            "event": event, "created_at": now,
            "room": {"name": f"call-{call_id}", "sid": "RM"},
            "participant": {"identity": f"{user.pk}_{user.username}", "joined_at": now - 60},
        }).encode()
        resp = self.api.post(
            reverse("video-webhook"), body, content_type="application/json",
            HTTP_AUTHORIZATION="valid",
        )
        assert resp.status_code == 200
        self.deliver()

    def sweep(self, **ahead):
        sweep_calls(now=timezone.now() + timedelta(**ahead))
        self.deliver()


EXPLICIT = {
    "CALL_AUTHORIZER": "stapel_video.calls.authorize.thread_participants",
    "CALL_NOTIFY_ON_RING": True,
    "CALL_RING_TIMEOUT_SECONDS": 45,
    "CALL_TOKEN_TTL_SECONDS": 3600,
}
DEPLOYMENTS = {
    "defaults": {},
    "explicit": EXPLICIT,
    "with-window": {**EXPLICIT, "CALL_RECONNECT_GRACE_SECONDS": 20},
}


@pytest.fixture(params=DEPLOYMENTS)
def world(request, api_client, user, other_user, settings, monkeypatch):
    from stapel_core.comm import function, function_registry

    world = World(api_client)
    deployment = DEPLOYMENTS[request.param]
    world.waits = bool(deployment.get("CALL_RECONNECT_GRACE_SECONDS"))
    settings.STAPEL_VIDEO = {
        **settings.STAPEL_VIDEO,
        **deployment,
        # The neighbours, stood in for: only their names differ from a default.
        "CALL_PARTICIPANTS_FUNCTION": "test.compat_participants",
        "CALL_THREAD_MESSAGE_FUNCTION": "test.compat_system_message",
    }
    function("test.compat_participants")(lambda payload: {"conversations": {THREAD: {
        "exists": True,
        "participants": [{"user_id": str(user.pk)}, {"user_id": str(other_user.pk)}],
    }}})
    function("test.compat_system_message")(
        lambda payload: world.lines.append(payload["body"]) or {"message_id": "m"}
    )
    monkeypatch.setattr(services, "notify_user", world.send)
    monkeypatch.setattr(
        "stapel_core.notifications.request_notification",
        lambda type, *, user_id, variables: world.pushes.append((type, user_id)) or True,
    )
    yield world
    for name in ("test.compat_participants", "test.compat_system_message"):
        function_registry._providers.pop(name, None)


@pytest.fixture(params=[None, "browser"], ids=["no-session-id", "session-id"])
def tabs(request, world, user, other_user):
    """The caller's tab and the callee's, with and without a session id."""
    def _session(name):
        return f"{request.param}-{name}" if request.param else None

    return WebClient(world, user, _session("a")), WebClient(world, other_user, _session("b"))


def _asked_for_a_token(world):
    return [r for r in world.requests if r[1] == "video-call-token"]


def test_place_ring_accept_talk_hangup(world, tabs, other_user):
    caller, callee = tabs
    call_id = caller.place(other_user)
    assert caller.calling and callee.rings
    assert world.pushes == [("call.incoming", str(other_user.pk))]

    callee.accept()
    assert caller.in_call and callee.in_call

    callee.press_reconnect()
    caller.press_reconnect()
    assert caller.in_call and callee.in_call

    caller.hangup()
    assert caller.idle and callee.idle
    assert callee.held is None
    assert Call.objects.get(pk=call_id).end_reason == "hangup"
    assert len(world.lines) == 1
    assert world.lines[0].startswith("video.call.ended:")


def test_the_callee_hangs_up(tabs, other_user):
    caller, callee = tabs
    caller.place(other_user)
    callee.accept()
    callee.hangup()
    assert caller.idle and callee.idle and caller.held is None


def test_decline(world, tabs, other_user):
    caller, callee = tabs
    caller.place(other_user)
    callee.decline()
    assert caller.idle and callee.idle and caller.held is None
    assert world.lines == ["video.call.declined"]
    # And the pair can call again.
    caller.place(other_user)
    assert callee.rings


def test_the_caller_cancels(tabs, other_user):
    caller, callee = tabs
    caller.place(other_user)
    caller.hangup()
    assert caller.idle and callee.idle


def test_a_missed_call(world, tabs, other_user):
    caller, callee = tabs
    call_id = caller.place(other_user)
    Call.objects.filter(pk=call_id).update(
        started_at=timezone.now() - timedelta(seconds=46)
    )
    world.sweep()
    assert caller.idle and callee.idle
    assert Call.objects.get(pk=call_id).state == "missed"
    assert world.pushes[-1] == ("call.missed", str(other_user.pk))
    assert world.lines == ["video.call.missed"]


def test_the_callee_opens_the_app_after_the_ring_started(world, user, other_user):
    """No frame arrived: ``GET /calls/active`` on mount is the recovery."""
    caller = WebClient(world, user)
    caller.place(other_user)
    late = WebClient(world, other_user)
    assert late.rings
    late.accept()
    assert late.in_call and caller.in_call


def test_lost_frames_are_repaired_by_the_active_read(world, tabs, other_user):
    caller, callee = tabs
    caller.place(other_user)
    world.deliver = lambda: world.queue.clear()  # the sockets go quiet
    callee.accept()
    assert caller.calling
    caller.refresh()
    assert caller.in_call
    callee.hangup()
    assert caller.in_call
    caller.refresh()
    assert caller.idle and caller.held is None


def test_a_host_page_accepts_straight_from_the_active_read(world, user, other_user):
    """A host that answers from its own notification screen, without the pair."""
    caller = WebClient(world, user)
    call_id = caller.place(other_user)
    api = world.api
    api.force_authenticate(user=other_user)
    active = api.get(reverse("video-call-active")).data["call"]
    assert active["id"] == call_id and active["state"] == "ringing"
    resp = api.post(reverse("video-call-accept", args=[call_id]), {}, format="json")
    assert resp.status_code == 200 and resp.data["token"]
    world.deliver()
    assert caller.in_call


def test_a_reload_while_the_call_rings(world, tabs, user, other_user):
    caller, callee = tabs
    caller.place(other_user)
    callee.close()
    again = WebClient(world, other_user, callee.session)
    assert again.rings
    again.accept()
    assert caller.in_call and again.in_call


def test_a_reload_during_a_call(world, tabs, user, other_user):
    """A reload loses the grant, and 0.4.1 has no way back into the call.

    It must be able to call again straight away, and the other side must be
    let go of the old call.
    """
    caller, callee = tabs
    first = caller.place(other_user)
    callee.accept()
    callee.close()
    world.media_reports("participant_left", first, other_user)
    assert caller.in_call is world.waits
    again = WebClient(world, other_user, callee.session)
    assert again.idle

    second = again.place(user)
    assert again.calling
    assert Call.objects.get(pk=first).state == "ended"
    assert caller.held is None and not caller.in_call
    assert caller.rings and caller.call["id"] == second


def test_a_party_who_never_comes_back(world, tabs, other_user):
    """The other screen closes by itself once the departure is final."""
    caller, callee = tabs
    call_id = caller.place(other_user)
    callee.accept()
    callee.close()
    FakeProvider.live = {f"call-{call_id}": [{"identity": "a_x", "joined_at": 1}]}
    world.media_reports("participant_left", call_id, other_user)
    # Without a window the screen closes on the report itself.
    assert caller.in_call is world.waits
    world.sweep(seconds=31)
    assert caller.idle and caller.held is None


def test_the_callers_media_drops_while_it_rings(world, tabs, user, other_user):
    caller, callee = tabs
    call_id = caller.place(other_user)
    world.media_reports("participant_left", call_id, user)
    assert callee.rings
    callee.accept()
    assert caller.in_call and callee.in_call


def test_a_busy_refusal_leaves_the_tab_usable(world, tabs, user, other_user):
    caller, callee = tabs
    caller.place(other_user)
    with pytest.raises(Refused) as refusal:
        callee.place(user)
    assert (refusal.value.status, refusal.value.code) == (
        409, "error.409.video_call_busy"
    )
    assert callee.rings
    callee.accept()
    assert callee.in_call


def test_two_tabs_of_the_callee(world, tabs, other_user):
    """The one that did not answer stops ringing and joins nothing."""
    caller, callee = tabs
    second = WebClient(world, other_user, callee.session)
    caller.place(other_user)
    assert callee.rings and second.rings
    callee.accept()
    assert callee.in_call
    assert not second.rings and not second.in_call


def test_a_second_tab_accepts_on_a_stale_screen(world, tabs, other_user):
    """Its socket was quiet, so it still rings. The answer is today's 409."""
    caller, callee = tabs
    second = WebClient(
        world, other_user, callee.session and callee.session + "-second"
    )
    world.deliver = lambda: world.queue.clear()
    call_id = caller.place(other_user)
    callee.refresh()
    second.refresh()
    callee.accept()
    assert second.rings
    with pytest.raises(Refused) as refusal:
        second.accept()
    assert (refusal.value.status, refusal.value.code) == (
        409, "error.409.video_call_state"
    )
    assert second.held is None and callee.in_call
    assert Call.objects.get(pk=call_id).state == "accepted"


def test_frames_arrive_before_their_responses(world, tabs, other_user):
    """The socket is faster than the request that caused the frame."""
    world.frames_first = True
    caller, callee = tabs
    caller.place(other_user)
    assert caller.calling and callee.rings
    callee.accept()
    assert caller.in_call and callee.in_call
    caller.hangup()
    assert caller.idle and callee.idle and callee.held is None
    caller.place(other_user)
    callee.decline()
    assert caller.idle and callee.idle


def test_hanging_up_a_call_the_other_side_already_ended(world, tabs, other_user):
    """Both press the button; the later one is on a stale screen."""
    caller, callee = tabs
    caller.place(other_user)
    callee.accept()
    world.deliver = lambda: world.queue.clear()
    caller.hangup()
    assert callee.in_call
    callee.hangup()
    assert callee.idle and callee.held is None and callee.error is None
    assert len(world.lines) == 1


def test_two_tabs_place_at_the_same_instant(world, tabs, user, other_user):
    """The later one is refused as busy and rings for the call that stands."""
    from unittest import mock

    first, second = tabs
    call_id = first.place(other_user)
    # The second request passed the busy gate before the first row was visible.
    with mock.patch.object(services, "_refuse_if_busy"):
        with pytest.raises(Refused) as refusal:
            second.place(user)
    world.deliver()
    assert (refusal.value.status, refusal.value.code) == (
        409, "error.409.video_call_busy"
    )
    assert first.calling and first.call["id"] == call_id
    assert second.rings and second.held is None
    second.accept()
    assert first.in_call and second.in_call


def test_no_flow_asks_for_a_token_before_accept(world, tabs, other_user):
    """The refusal of the callee's early token is never met by this client.

    The only control that requests one is the call panel's, and the panel is
    mounted by an accepted call plus a grant.
    """
    caller, callee = tabs
    caller.place(other_user)
    callee.refresh()
    assert not callee.in_call and not caller.in_call
    for tab in tabs:
        with pytest.raises(AssertionError):
            tab.press_reconnect()
    assert _asked_for_a_token(world) == []
    callee.accept()
    callee.press_reconnect()
    assert _asked_for_a_token(world) == [(str(other_user.pk), "video-call-token")]


def test_every_frame_is_one_this_client_decodes(world, tabs, other_user):
    """No new frame type; every field it reads is there; the rest is known."""
    caller, callee = tabs
    caller.place(other_user)
    callee.accept()
    caller.hangup()
    caller.place(other_user)
    callee.decline()
    caller.place(other_user)
    caller.hangup()
    assert {type for _u, type, _p in world.frames} == set(KNOWN_FRAMES)
    for _user, type, payload in world.frames:
        assert KNOWN_FRAMES[type] <= set(payload)
        extra = set(payload) - KNOWN_FRAMES[type]
        assert extra <= ADDED_FIELDS.get(type, set())


def test_a_frame_type_it_does_not_know_changes_nothing(world, tabs, other_user):
    caller, callee = tabs
    call_id = caller.place(other_user)
    before = len(world.requests)
    world.send(other_user.pk, "call.something_new", {"call_id": call_id})
    world.deliver()
    assert callee.rings and len(world.requests) == before
