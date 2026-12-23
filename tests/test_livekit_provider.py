"""LiveKitProvider unit tests — token building + egress/webhook requests with
the LiveKit SDK and HTTP client fully mocked (no network, no livekit-api install)."""
import pytest

from stapel_video.providers import livekit as lk
from stapel_video.providers.base import VideoProviderError


# ── Fake LiveKit SDK ────────────────────────────────────────────────────────


class _FakeAccessToken:
    def __init__(self, api_key=None, api_secret=None):
        self.api_key = api_key
        self.api_secret = api_secret
        self.identity = None
        self.name = None
        self.grants = None
        self.metadata = None

    def with_identity(self, identity):
        self.identity = identity
        return self

    def with_name(self, name):
        self.name = name
        return self

    def with_ttl(self, ttl):
        self.ttl = ttl
        return self

    def with_grants(self, grants):
        self.grants = grants
        return self

    def with_metadata(self, metadata):
        self.metadata = metadata
        return self

    def to_jwt(self):
        return f"jwt::{self.identity}::{getattr(self.grants, 'room', None)}"


class _FakeGrants:
    def __init__(
        self,
        room_join=False,
        room=None,
        room_record=False,
        room_admin=False,
        room_list=False,
        can_publish=True,
        can_subscribe=True,
        can_publish_data=True,
        can_publish_sources=None,
        can_update_own_metadata=None,
    ):
        self.room_join = room_join
        self.room = room
        self.room_record = room_record
        self.room_admin = room_admin
        self.room_list = room_list
        self.can_publish = can_publish
        self.can_subscribe = can_subscribe
        self.can_publish_data = can_publish_data
        self.can_publish_sources = can_publish_sources
        self.can_update_own_metadata = can_update_own_metadata


class _FakeEvent:
    event = "egress_ended"

    class egress_info:  # noqa: N801 - mimic protobuf attr access
        egress_id = "eg_9"
        status = 3

        class _FileResult:
            filename = "recordings/room.mp4"

        file_results = [_FileResult()]


class _FakeReceiver:
    def __init__(self, verifier):
        self.verifier = verifier

    def receive(self, body, auth):
        if auth == "bad":
            raise ValueError("signature mismatch")
        return _FakeEvent()


class _FakeVerifier:
    def __init__(self, api_key=None, api_secret=None):
        pass


class _FakeApi:
    AccessToken = _FakeAccessToken
    VideoGrants = _FakeGrants
    WebhookReceiver = _FakeReceiver
    TokenVerifier = _FakeVerifier


# ── Fake requests ───────────────────────────────────────────────────────────


class _FakeResp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


class _FakeRequests:
    RequestException = Exception

    def __init__(self):
        self.calls = []
        self.next_resp = _FakeResp(payload={"egress_id": "eg_1"})
        # Multi-call flows (rename = ListParticipants then N UpdateParticipant)
        # queue their responses; an empty queue falls back to next_resp so the
        # single-call egress tests keep their original shape.
        self.queue = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        if self.queue:
            return self.queue.pop(0)
        return self.next_resp


@pytest.fixture
def livekit_provider(monkeypatch, settings):
    settings.STAPEL_VIDEO = {
        "VIDEO_PROVIDER": "stapel_video.providers.livekit.LiveKitProvider",
        "LIVEKIT_URL": "wss://lk.example.com",
        "LIVEKIT_API_KEY": "key",
        "LIVEKIT_API_SECRET": "secret",
    }
    fake_requests = _FakeRequests()
    monkeypatch.setattr(lk, "_require_sdk", lambda: _FakeApi)
    monkeypatch.setattr(lk, "_require_requests", lambda: fake_requests)
    provider = lk.LiveKitProvider()
    provider._fake_requests = fake_requests
    return provider


def test_create_room_returns_join_code_as_ref(livekit_provider):
    assert livekit_provider.create_room("abc-defg-hij") == "abc-defg-hij"


def test_mint_join_token_builds_scoped_token(livekit_provider):
    token = livekit_provider.mint_join_token("abc-defg-hij", 42, "Alice")
    # Identity is user-id-prefixed + unique suffix; grant is scoped to the room.
    assert token.startswith("jwt::42_")
    assert token.endswith("::abc-defg-hij")


# ── identity + metadata (the reload-ghost defect) ───────────────────────────


def _minted(provider, *args, **kwargs):
    """Mint and hand back the fake AccessToken the provider built."""
    built = []
    original = _FakeAccessToken.to_jwt

    def _capture(self):
        built.append(self)
        return original(self)

    _FakeAccessToken.to_jwt = _capture
    try:
        provider.mint_join_token(*args, **kwargs)
    finally:
        _FakeAccessToken.to_jwt = original
    return built[-1]


def test_a_client_session_id_makes_the_identity_deterministic(livekit_provider):
    # The whole point: reconnecting under the SAME identity makes LiveKit
    # evict the pre-reload connection instead of leaving a ghost tile behind.
    first = livekit_provider.mint_join_token(
        "abc-defg-hij", 42, "Alice", "", "sess1234"
    )
    second = livekit_provider.mint_join_token(
        "abc-defg-hij", 42, "Alice", "", "sess1234"
    )
    assert first == second == "jwt::42_sess1234::abc-defg-hij"


def test_without_a_session_id_two_devices_still_get_two_identities(livekit_provider):
    first = livekit_provider.mint_join_token("abc-defg-hij", 42, "Alice")
    second = livekit_provider.mint_join_token("abc-defg-hij", 42, "Alice")
    assert first != second


def test_metadata_is_always_json_even_without_an_avatar(livekit_provider):
    import json

    with_avatar = _minted(livekit_provider, "r", 42, "Alice", "https://a/x.png")
    without = _minted(livekit_provider, "r", 42, "Alice")
    # Never "sometimes absent": every client parses one shape.
    assert json.loads(with_avatar.metadata) == {
        "avatar": "https://a/x.png", "stapel_user_id": "42",
    }
    assert json.loads(without.metadata) == {"avatar": "", "stapel_user_id": "42"}


def test_start_room_egress_posts_composite_request(livekit_provider):
    egress_id = livekit_provider.start_room_egress("abc-defg-hij", "recordings/x.mp4")
    assert egress_id == "eg_1"
    call = livekit_provider._fake_requests.calls[-1]
    assert call["url"].endswith("/twirp/livekit.Egress/StartRoomCompositeEgress")
    assert call["url"].startswith("https://lk.example.com")  # wss -> https
    assert call["json"]["room_name"] == "abc-defg-hij"
    assert call["json"]["file_outputs"][0]["filepath"] == "recordings/x.mp4"
    assert "Authorization" in call["headers"]


def test_start_room_egress_raises_on_non_200(livekit_provider):
    livekit_provider._fake_requests.next_resp = _FakeResp(status_code=500, text="boom")
    with pytest.raises(VideoProviderError):
        livekit_provider.start_room_egress("abc-defg-hij", "recordings/x.mp4")


def test_stop_room_egress_posts_stop(livekit_provider):
    livekit_provider._fake_requests.next_resp = _FakeResp(status_code=200)
    livekit_provider.stop_room_egress("eg_1")
    call = livekit_provider._fake_requests.calls[-1]
    assert call["url"].endswith("/twirp/livekit.Egress/StopEgress")
    assert call["json"] == {"egress_id": "eg_1"}


def test_stop_room_egress_tolerates_already_finished(livekit_provider):
    livekit_provider._fake_requests.next_resp = _FakeResp(status_code=404, text="egress not found")
    # No raise: the goal (no active egress) is met.
    livekit_provider.stop_room_egress("eg_gone")


def test_parse_webhook_normalizes_egress_event(livekit_provider):
    parsed = livekit_provider.parse_webhook(b"{}", "Bearer good")
    assert parsed["event"] == "egress_ended"
    assert parsed["egress_id"] == "eg_9"
    assert parsed["storage_key"] == "recordings/room.mp4"


def test_parse_webhook_rejects_bad_signature(livekit_provider):
    with pytest.raises(VideoProviderError):
        livekit_provider.parse_webhook(b"{}", "bad")


# ── rename_participant (mid-call name propagation) ──────────────────────────


def _roster(*participants):
    """Queue a ListParticipants response carrying *participants*."""
    return _FakeResp(payload={"participants": list(participants)})


def test_rename_participant_updates_every_connection_of_that_user(livekit_provider):
    # Same person on two devices = two identities sharing the user-id prefix;
    # a third participant is somebody else and must not be touched.
    livekit_provider._fake_requests.queue = [
        _roster(
            {"identity": "42_aaaa", "name": "Old", "metadata": '{"avatar":"a.png"}'},
            {"identity": "42_bbbb", "name": "Old", "metadata": ""},
            {"identity": "99_cccc", "name": "Someone", "metadata": ""},
        ),
        _FakeResp(status_code=200),
        _FakeResp(status_code=200),
    ]
    renamed = livekit_provider.rename_participant("abc-defg-hij", 42, "New Name")
    assert renamed == 2

    calls = livekit_provider._fake_requests.calls
    assert calls[0]["url"].endswith("/twirp/livekit.RoomService/ListParticipants")
    updates = [c for c in calls if c["url"].endswith("UpdateParticipant")]
    assert [u["json"]["identity"] for u in updates] == ["42_aaaa", "42_bbbb"]
    assert {u["json"]["name"] for u in updates} == {"New Name"}
    # Metadata is echoed back, not dropped — UpdateParticipant overwrites it.
    assert updates[0]["json"]["metadata"] == '{"avatar":"a.png"}'


def test_rename_participant_scopes_the_admin_grant_to_the_room(livekit_provider):
    livekit_provider._fake_requests.queue = [_roster()]
    livekit_provider.rename_participant("abc-defg-hij", 42, "New Name")
    # LiveKit refuses room_admin that is not scoped to the room in the request.
    assert livekit_provider._fake_requests.calls[0]["headers"]["Authorization"].endswith(
        "::abc-defg-hij"
    )


def test_rename_participant_is_idempotent_on_redelivery(livekit_provider):
    # At-least-once delivery: a connection already carrying the name is skipped.
    livekit_provider._fake_requests.queue = [
        _roster({"identity": "42_aaaa", "name": "New Name", "metadata": ""})
    ]
    assert livekit_provider.rename_participant("abc-defg-hij", 42, "New Name") == 0
    assert len(livekit_provider._fake_requests.calls) == 1


def test_rename_participant_treats_an_unknown_room_as_nobody_to_rename(livekit_provider):
    livekit_provider._fake_requests.queue = [
        _FakeResp(status_code=404, text="requested room does not exist")
    ]
    assert livekit_provider.rename_participant("gone-room", 42, "New Name") == 0


def test_rename_participant_raises_on_a_real_list_failure(livekit_provider):
    livekit_provider._fake_requests.queue = [_FakeResp(status_code=500, text="boom")]
    with pytest.raises(VideoProviderError):
        livekit_provider.rename_participant("abc-defg-hij", 42, "New Name")


def test_rename_participant_tolerates_a_participant_leaving_mid_flight(livekit_provider):
    # Lost race: they hung up between the list and the update. They will carry
    # the new name on their next join anyway.
    livekit_provider._fake_requests.queue = [
        _roster(
            {"identity": "42_aaaa", "name": "Old", "metadata": ""},
            {"identity": "42_bbbb", "name": "Old", "metadata": ""},
        ),
        _FakeResp(status_code=404, text="participant does not exist"),
        _FakeResp(status_code=200),
    ]
    assert livekit_provider.rename_participant("abc-defg-hij", 42, "New Name") == 1


def test_rename_participant_does_not_match_a_merely_prefixed_user_id(livekit_provider):
    # Bare startswith(user_id) would match user 4 against user 42's connection.
    livekit_provider._fake_requests.queue = [
        _roster({"identity": "42_aaaa", "name": "Old", "metadata": ""})
    ]
    assert livekit_provider.rename_participant("abc-defg-hij", 4, "New Name") == 0


# ── remove_participant (the kick counterpart) ───────────────────────────────


def test_remove_participant_disconnects_every_connection_of_that_user(livekit_provider):
    livekit_provider._fake_requests.queue = [
        _roster(
            {"identity": "42_sess1234"},
            {"identity": "42_bbbb"},
            {"identity": "99_cccc"},
        ),
        _FakeResp(status_code=200),
        _FakeResp(status_code=200),
    ]
    assert livekit_provider.remove_participant("abc-defg-hij", 42) == 2
    removals = [
        c for c in livekit_provider._fake_requests.calls
        if c["url"].endswith("RemoveParticipant")
    ]
    # Both identity FORMS match — the deterministic one and the random one.
    assert [r["json"]["identity"] for r in removals] == ["42_sess1234", "42_bbbb"]


def test_remove_participant_does_not_match_a_merely_prefixed_user_id(livekit_provider):
    livekit_provider._fake_requests.queue = [_roster({"identity": "42_aaaa"})]
    assert livekit_provider.remove_participant("abc-defg-hij", 4) == 0


def test_remove_participant_treats_an_unknown_room_as_nobody_to_kick(livekit_provider):
    livekit_provider._fake_requests.queue = [
        _FakeResp(status_code=404, text="requested room does not exist")
    ]
    assert livekit_provider.remove_participant("gone-room", 42) == 0


def test_remove_participant_tolerates_a_participant_leaving_mid_flight(livekit_provider):
    livekit_provider._fake_requests.queue = [
        _roster({"identity": "42_aaaa"}, {"identity": "42_bbbb"}),
        _FakeResp(status_code=404, text="participant does not exist"),
        _FakeResp(status_code=200),
    ]
    assert livekit_provider.remove_participant("abc-defg-hij", 42) == 1


def test_remove_participant_raises_on_a_real_failure(livekit_provider):
    livekit_provider._fake_requests.queue = [
        _roster({"identity": "42_aaaa"}),
        _FakeResp(status_code=500, text="boom"),
    ]
    with pytest.raises(VideoProviderError):
        livekit_provider.remove_participant("abc-defg-hij", 42)


# ── room metadata + health probe ────────────────────────────────────────────


def test_get_room_metadata_parses_the_blob(livekit_provider):
    livekit_provider._fake_requests.queue = [
        _FakeResp(payload={"rooms": [{"metadata": '{"admin_pin": "1234"}'}]})
    ]
    assert livekit_provider.get_room_metadata("abc-defg-hij") == {"admin_pin": "1234"}
    call = livekit_provider._fake_requests.calls[-1]
    assert call["url"].endswith("/twirp/livekit.RoomService/ListRooms")


def test_get_room_metadata_of_a_room_nobody_is_in_is_empty(livekit_provider):
    # LiveKit materializes a room lazily — an empty list is "not there yet".
    livekit_provider._fake_requests.queue = [_FakeResp(payload={"rooms": []})]
    assert livekit_provider.get_room_metadata("abc-defg-hij") == {}


def test_update_room_metadata_serializes_the_dict(livekit_provider):
    livekit_provider._fake_requests.queue = [_FakeResp(status_code=200)]
    assert livekit_provider.update_room_metadata("abc-defg-hij", {"admin_pin": None})
    call = livekit_provider._fake_requests.calls[-1]
    assert call["url"].endswith("/twirp/livekit.RoomService/UpdateRoomMetadata")
    assert call["json"] == {
        "room": "abc-defg-hij",
        "metadata": '{"admin_pin": null}',
    }


def test_probe_reachable_is_true_on_200(livekit_provider):
    livekit_provider._fake_requests.queue = [_FakeResp(status_code=200)]
    assert livekit_provider.probe_reachable() is True


def test_probe_reachable_never_raises(livekit_provider, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(livekit_provider._fake_requests, "post", _boom)
    # A health probe that can itself throw is not a probe.
    assert livekit_provider.probe_reachable() is False


def _told_apart(livekit_provider, user_id, *rows):
    from stapel_video.providers.livekit import _mine

    return [p["identity"] for p in _mine(list(rows), user_id)]


@pytest.fixture
def text_ids(monkeypatch):
    """User ids are free text, so one may be the beginning of another."""
    from django.contrib.auth import get_user_model
    from django.db import models

    monkeypatch.setattr(get_user_model()._meta, "pk", models.CharField(max_length=64))


def test_a_neighbour_whose_id_begins_the_same_is_never_touched(livekit_provider, text_ids):
    stated = [
        {"identity": "1_a", "metadata": '{"stapel_user_id": "1"}'},
        {"identity": "1_5_b", "metadata": '{"stapel_user_id": "1_5"}'},
    ]
    assert _told_apart(livekit_provider, "1", *stated) == ["1_a"]
    assert _told_apart(livekit_provider, "1_5", *stated) == ["1_5_b"]
    unstated = [{"identity": "1_a"}, {"identity": "1_5_b"}, {"identity": "1"}]
    assert _told_apart(livekit_provider, "1", *unstated) == ["1_a", "1"]
    assert _told_apart(livekit_provider, "1_5", *unstated) == ["1_5_b"]


def test_a_connection_that_may_be_theirs_is_named_in_the_log(
    livekit_provider, text_ids, caplog
):
    assert _told_apart(livekit_provider, "1", {"identity": "1_5_b"}) == []
    assert "1_5_b" in caplog.text


@pytest.mark.parametrize("key", ["integer", "uuid"])
def test_an_id_without_the_separator_cannot_be_the_start_of_another(
    livekit_provider, monkeypatch, key
):
    """No user id contains ``_`` here, so the whole rest is the session."""
    from django.contrib.auth import get_user_model
    from django.db import models

    field = {"integer": models.BigAutoField(), "uuid": models.UUIDField()}[key]
    mine, other = {
        "integer": ("1", "15"),
        "uuid": ("6f1c1b9e-1f0a-4e0e-9a51-0d5a4b1f7c11", "6f1c1b9e-1f0a-4e0e-9a51-0d5a4b1f7c12"),
    }[key]
    monkeypatch.setattr(get_user_model()._meta, "pk", field)
    rows = [
        {"identity": f"{mine}_tab_1"}, {"identity": f"{mine}_5_b", "metadata": '{"a": ""}'},
        {"identity": f"{other}_tab_1"}, {"identity": f"{other}_b"},
    ]
    assert _told_apart(livekit_provider, mine, *rows) == [f"{mine}_tab_1", f"{mine}_5_b"]


def test_a_key_that_cannot_be_judged_is_left_alone(livekit_provider, monkeypatch):
    from django.contrib.auth import get_user_model
    from django.db import models

    class Odd(models.Field):
        def to_python(self, value):
            raise RuntimeError

    monkeypatch.setattr(get_user_model()._meta, "pk", Odd())
    assert _told_apart(livekit_provider, "1", {"identity": "1_5_b"}) == []
