"""Who may open a media connection, asked at the moment they open it.

The media server accepts an issued token until it expires, whatever has happened
since. These tests present real signed tokens to the endpoint a reverse proxy
asks, and check the verdict against the rows. "Could not find out" is 503 in all
of them: the web client stops retrying on a 403.
"""
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import django
import pytest
from django.utils import timezone as dj_timezone

pytest.importorskip("livekit.api")
jwt = pytest.importorskip("jwt")

from stapel_video import checks  # noqa: E402
from stapel_video.calls.models import Call, CallState  # noqa: E402
from stapel_video.models import ParticipantStatus, Room, RoomParticipant  # noqa: E402
from stapel_video.providers.base import (  # noqa: E402
    METADATA_USER_ID,
    MediaGrant,
    VideoProvider,
)
from stapel_video.providers.livekit import LiveKitProvider  # noqa: E402

pytestmark = pytest.mark.django_db

URL = "/video/api/v1/media/admission"
KEY, SECRET = "key", "a-test-secret-at-least-32-bytes-long-ok"
CONFIG = {
    "VIDEO_PROVIDER": "stapel_video.providers.livekit.LiveKitProvider",
    "LIVEKIT_API_KEY": KEY,
    "LIVEKIT_API_SECRET": SECRET,
}
ALLOW, REFUSE, UNKNOWN = 204, 403, 503


@pytest.fixture(autouse=True)
def _livekit(settings):
    settings.STAPEL_VIDEO = dict(CONFIG)


def _configure(settings, **extra):
    settings.STAPEL_VIDEO = {**CONFIG, **extra}


def _ask(client, uri=None, authorization=None, **extra):
    extra.setdefault("HTTP_X_ORIGINAL_METHOD", "GET")
    headers = dict(extra)
    if uri is not None:
        headers["HTTP_X_ORIGINAL_URI"] = uri
    if authorization is not None:
        headers["HTTP_X_ORIGINAL_AUTHORIZATION"] = authorization
    resp = client.get(URL, **headers)
    assert resp.content == b""
    assert resp["Cache-Control"] == "no-store"
    return resp.status_code


def _present(client, token):
    return _ask(client, f"/rtc/v1?access_token={token}&auto_subscribe=1")


def _sign(secret=SECRET, **changes):
    """A media token built by hand, for the shapes the provider never mints."""
    now = datetime.now(timezone.utc)
    claims = {
        "iss": KEY, "sub": "7_tab", "nbf": now, "exp": now + timedelta(minutes=5),
        "video": {"roomJoin": True, "room": "abc-defg-hij"}, "metadata": "",
        **changes,
    }
    return jwt.encode(
        {k: v for k, v in claims.items() if v is not None}, secret, algorithm="HS256"
    )


@pytest.fixture
def room(user):
    return Room.objects.create(
        created_by=user, join_code="abc-defg-hij", provider_room_ref="abc-defg-hij"
    )


def _seat(room, user, status=ParticipantStatus.ADMITTED):
    return RoomParticipant.objects.create(room=room, user=user, status=status)


def _token(room, user, session="tab"):
    return LiveKitProvider().mint_join_token(
        room.provider_room_ref, user.pk, "Name", client_session_id=session
    )


def _old_token(room, user, session="tab"):
    return _sign(
        sub=f"{user.pk}_{session}", metadata='{"avatar": ""}',
        video={"roomJoin": True, "room": room.provider_room_ref},
    )


minted = pytest.mark.parametrize("mint", [_token, _old_token], ids=["current", "old shape"])


# ── Rooms ──────────────────────────────────────────────────────────────────


@minted
@pytest.mark.parametrize("status, verdict", [
    (ParticipantStatus.ADMITTED, ALLOW),
    (ParticipantStatus.LEFT, ALLOW),
    (ParticipantStatus.WAITING, REFUSE),
    (ParticipantStatus.DENIED, REFUSE),
])
def test_a_room_verdict_follows_the_row(client, room, other_user, mint, status, verdict):
    _seat(room, other_user, status)
    assert _present(client, mint(room, other_user)) == verdict


@minted
def test_one_token_changes_its_verdict_when_the_row_does(client, room, other_user, mint):
    seat, token = _seat(room, other_user), mint(room, other_user)
    assert _present(client, token) == ALLOW
    RoomParticipant.objects.filter(pk=seat.pk).update(status=ParticipantStatus.DENIED)
    assert _present(client, token) == REFUSE


@minted
def test_leaving_in_one_tab_does_not_shut_out_the_other(client, room, other_user, mint):
    """One row per person, several sessions: a page-leave marks them all."""
    _seat(room, other_user, ParticipantStatus.LEFT)
    for session in ("laptop", "phone"):
        assert _present(client, mint(room, other_user, session)) == ALLOW


@minted
def test_somebody_with_no_row_is_refused(client, room, other_user, mint):
    assert _present(client, mint(room, other_user)) == REFUSE


@minted
def test_a_token_opens_only_the_room_it_names(client, room, user, other_user, mint):
    other = Room.objects.create(
        created_by=user, join_code="xyz-defg-hij", provider_room_ref="xyz-defg-hij"
    )
    _seat(room, other_user)
    _seat(other, other_user, ParticipantStatus.DENIED)
    assert _present(client, mint(other, other_user)) == REFUSE
    assert _present(client, mint(room, other_user)) == ALLOW


@minted
def test_an_unknown_room_is_refused(client, room, other_user, mint):
    token = mint(room, other_user)
    room.delete()
    assert _present(client, token) == REFUSE


def test_a_provider_that_names_rooms_its_own_way(client, room, other_user):
    Room.objects.filter(pk=room.pk).update(provider_room_ref="vendor/42")
    room.refresh_from_db()
    _seat(room, other_user)
    assert _present(client, _token(room, other_user)) == ALLOW
    room.provider_room_ref = room.join_code
    assert _present(client, _token(room, other_user)) == REFUSE


# ── Calls ──────────────────────────────────────────────────────────────────


def _call(caller, callee, state, **extra):
    now = dj_timezone.now()
    call = Call.objects.create(
        caller=caller, callee=callee, room_name="call-1", state=state,
        answered_at=now if state == CallState.ACCEPTED else None, **extra,
    )
    return call


def _call_token(user, session="tab"):
    return LiveKitProvider().mint_call_token(
        "call-1", user.pk, "Name", client_session_id=session
    )


def _old_call_token(user, session="tab"):
    return _sign(
        sub=f"{user.pk}_{session}", metadata='{"avatar": ""}',
        video={"roomJoin": True, "room": "call-1"},
    )


@pytest.mark.parametrize("mint", [_call_token, _old_call_token], ids=["current", "old shape"])
@pytest.mark.parametrize("state, for_caller, for_callee", [
    (CallState.RINGING, ALLOW, REFUSE),
    (CallState.ACCEPTED, ALLOW, ALLOW),
    (CallState.ENDED, REFUSE, REFUSE),
    (CallState.DECLINED, REFUSE, REFUSE),
    (CallState.MISSED, REFUSE, REFUSE),
    (CallState.FAILED, REFUSE, REFUSE),
])
def test_a_call_verdict_follows_its_state(
    client, user, other_user, mint, state, for_caller, for_callee
):
    _call(user, other_user, state)
    assert _present(client, mint(user)) == for_caller
    assert _present(client, mint(other_user)) == for_callee


def test_a_ring_past_its_deadline_is_over(client, user, other_user):
    call = _call(user, other_user, CallState.RINGING)
    Call.objects.filter(pk=call.pk).update(
        started_at=dj_timezone.now() - timedelta(minutes=10)
    )
    assert _present(client, _call_token(user)) == REFUSE


def test_a_stranger_is_not_in_the_call(client, user, other_user, django_user_model):
    third = django_user_model.objects.create_user(username="carol", password="x")
    _call(user, other_user, CallState.ACCEPTED)
    assert _present(client, _call_token(third)) == REFUSE


# ── The user id is stated, not cut out of the identity ─────────────────────


@pytest.mark.parametrize("mint", ["mint_join_token", "mint_call_token"])
def test_a_minted_token_states_its_user(mint):
    provider = LiveKitProvider()
    token = getattr(provider, mint)("r", "org_7", "N", client_session_id="tab_1")
    assert provider.read_token(token) == MediaGrant(
        room="r", identity="org_7_tab_1", user_id="org_7", kind="standard"
    )
    assert provider.read_token(token).connection_id == "tab_1"


def test_a_stated_user_that_the_identity_contradicts_is_not_believed():
    """A participant allowed to edit its metadata cannot become somebody else."""
    token = _sign(sub="7_tab", metadata=json.dumps({METADATA_USER_ID: "8"}))
    grant = LiveKitProvider().read_token(token)
    assert grant.user_id is None
    assert grant.belongs_to("7") and not grant.belongs_to("8")


@pytest.mark.parametrize("metadata", ["", "not json", "[]", '"text"', "{}"])
def test_metadata_without_a_user_reads_as_not_stated(metadata):
    assert LiveKitProvider().read_token(_sign(metadata=metadata)).user_id is None


def test_an_old_identity_is_compared_never_split():
    old = MediaGrant(room="r", identity="org_7_tab", user_id=None)
    assert old.belongs_to("org_7") and not old.belongs_to("rg_7")
    assert not MediaGrant(room="r", identity="12_tab", user_id=None).belongs_to("1")
    stated = MediaGrant(room="r", identity="org_7_tab", user_id="org_7")
    assert not stated.belongs_to("org")


# ── What the proxy forwards ────────────────────────────────────────────────


@pytest.fixture
def token(room, other_user):
    _seat(room, other_user)
    return _token(room, other_user)


def test_a_native_client_sends_the_token_in_the_header(client, token):
    assert _ask(client, "/rtc?auto_subscribe=1", f"Bearer {token}") == ALLOW


def test_the_same_token_in_both_places_is_one_token(client, token):
    assert _ask(client, f"/rtc?access_token={token}", f"Bearer {token}") == ALLOW


def test_an_escaped_token_is_read_as_the_media_server_reads_it(client, token):
    assert _ask(client, f"/rtc/validate?access_token={quote(token, safe='')}") == ALLOW


@pytest.mark.parametrize("uri", [
    "/rtc",
    "/rtc?access_token=",
    "/rtc?access_token=garbage",
    "/rtc?access_token={t}&access_token={t}",
    "/rtc?access_token={t}&access_token=garbage",
    "/rtc?access_token={t}&ACCESS_TOKEN={t}",
    "/rtc?Access_Token={t}",
    "/rtc?access_token={t}&access%5Ftoken=x",
    "/rtc?x;access_token={t}",
    "",
])
def test_an_ambiguous_or_missing_token_is_refused(client, token, uri):
    assert _ask(client, uri.replace("{t}", token), "") == REFUSE


@pytest.mark.parametrize("header", ["{t}", "Basic {t}", "Bearer", "Bearer {t} {t}", "Bearer x"])
def test_a_malformed_header_is_refused(client, token, header):
    assert _ask(client, "/rtc", header.replace("{t}", token)) == REFUSE
    assert _ask(client, f"/rtc?access_token={token}", header.replace("{t}", token)) == REFUSE


def test_two_different_tokens_are_refused(client, room, token, other_user):
    second = _token(room, other_user, "phone")
    assert _ask(client, f"/rtc?access_token={token}", f"Bearer {second}") == REFUSE


def test_a_proxy_that_forwards_no_uri_gets_no_verdict(client, token):
    """Its configuration is broken; nobody's access was judged."""
    assert _ask(client, authorization=f"Bearer {token}") == UNKNOWN


def test_a_request_that_presents_nothing_is_refused_without_work(
    client, db, caplog, django_assert_num_queries
):
    with django_assert_num_queries(0):
        assert _ask(client) == REFUSE
    assert caplog.records == []


def test_a_proxy_that_drops_the_original_authorization_gets_no_verdict(client, token):
    """The media server would read that header first and this check never saw it."""
    uri = f"/rtc?access_token={token}"
    assert _ask(client, uri, HTTP_AUTHORIZATION="Bearer another") == UNKNOWN
    assert _ask(client, uri, f"Bearer {token}", HTTP_AUTHORIZATION="Bearer x") == ALLOW
    assert _ask(client, uri, HTTP_ACCEPT="application/x-nothing") == ALLOW


# ── What the token has to be ───────────────────────────────────────────────


@pytest.mark.parametrize("changes", [
    {"secret": "another-secret-at-least-32-bytes-long"},
    {"iss": "another-key"},
    {"iss": None},
    {"exp": datetime(2020, 1, 1, tzinfo=timezone.utc)},
    {"exp": None},
    {"nbf": datetime(2100, 1, 1, tzinfo=timezone.utc)},
    {"sub": ""},
    {"video": None},
    {"video": "all"},
    {"video": {"room": "abc-defg-hij"}},
    {"video": {"roomJoin": True}},
    {"video": {"roomAdmin": True, "room": "abc-defg-hij"}},
], ids=str)
def test_a_token_that_is_not_a_valid_join_is_refused(client, room, user, changes):
    _seat(room, user)
    base = {"sub": f"{user.pk}_tab"}
    assert _present(client, _sign(**base)) == ALLOW
    assert _present(client, _sign(**{**base, **changes})) == REFUSE


def test_refused_tokens_are_logged_once_in_ten_minutes(client, room, user, caplog, monkeypatch):
    """Anybody can send one, so the log must not follow their pace."""
    from stapel_video import admission

    caplog.set_level("INFO", logger="stapel_video")
    now = [1000.0]
    monkeypatch.setattr(admission.time, "monotonic", lambda: now[0])

    def _lines():
        return len([r for r in caplog.records if "refused a media token" in r.getMessage()])

    for n in range(5):
        assert _present(client, f"not-a-token-{n}") == REFUSE
        assert _present(client, _sign(sub=f"{user.pk}_tab", iss=f"key-{n}")) == REFUSE
    assert _lines() == 1
    now[0] += 601
    assert _present(client, "not-a-token") == REFUSE
    assert _lines() == 2


def test_an_unsigned_token_is_refused(client, room, user):
    _seat(room, user)
    claims = jwt.decode(_token(room, user), options={"verify_signature": False})
    assert _present(client, jwt.encode(claims, None, algorithm="none")) == REFUSE


@pytest.mark.parametrize("changes", [
    {"kind": "egress"}, {"kind": "agent"}, {"kind": "ingress"}, {"kind": "sip"},
    {"video": {"roomJoin": True, "room": "abc-defg-hij", "recorder": True}},
    {"video": {"roomJoin": True, "room": "abc-defg-hij", "agent": True}},
], ids=str)
def test_the_media_servers_own_participants_are_not_judged(client, changes, settings):
    """They have no row anywhere; their signed kind is what tells them apart."""
    _configure(settings, MEDIA_ADMISSION_RESOLVER=lambda grant: False)
    assert _present(client, _sign(sub="EG_x", **changes)) == ALLOW


@pytest.mark.parametrize("identity", ["EG_x", "egress_1", "agent-7"])
def test_a_name_that_looks_like_a_recorder_is_not_one(client, room, identity):
    assert _present(client, _sign(sub=identity)) == REFUSE


# ── The host's resolver: yes, no, and no verdict ───────────────────────────


async def _async_yes(grant):
    return True


def _raises(grant):
    raise RuntimeError("the host's database is down")


def _unavailable(grant):
    from rest_framework.exceptions import PermissionDenied

    raise PermissionDenied()


@pytest.mark.parametrize("resolver, verdict", [
    (lambda grant: True, ALLOW),
    (lambda grant: False, REFUSE),
    (lambda grant: None, UNKNOWN),
    (lambda grant: 1, UNKNOWN),
    (lambda grant: 0, UNKNOWN),
    (lambda grant: "yes", UNKNOWN),
    (lambda grant: "", UNKNOWN),
    (_async_yes, UNKNOWN),
    (dict, UNKNOWN),
    (_raises, UNKNOWN),
    (_unavailable, UNKNOWN),
    ("stapel_video.nowhere.gone", UNKNOWN),
], ids=["True", "False", "None", "1", "0", "yes", "empty", "async", "class", "raises",
        "raises a 403", "unimportable"])
def test_only_true_allows_and_only_false_refuses(client, settings, resolver, verdict):
    _configure(settings, MEDIA_ADMISSION_RESOLVER=resolver)
    assert _present(client, _sign()) == verdict


def test_the_resolver_is_told_the_room_and_the_user(client, settings):
    seen = []
    _configure(settings, MEDIA_ADMISSION_RESOLVER=lambda grant: seen.append(grant) or True)
    token = LiveKitProvider().mint_join_token("r-1", 7, "N", client_session_id="tab")
    assert _present(client, token) == ALLOW
    assert seen == [MediaGrant(room="r-1", identity="7_tab", user_id="7", kind="standard")]


def test_a_database_that_cannot_answer_gives_no_verdict(client, token, monkeypatch):
    from django.db import OperationalError

    def _down(*args, **kwargs):
        raise OperationalError("no connection")

    monkeypatch.setattr("stapel_video.admission._entitled", _down)
    assert _present(client, token) == UNKNOWN


def test_missing_credentials_give_no_verdict(client, token, settings):
    _configure(settings, LIVEKIT_API_SECRET="")
    assert _present(client, token) == UNKNOWN


def test_a_provider_that_cannot_read_tokens_gives_no_verdict(client, token, settings):
    class TokenOnly(VideoProvider):
        def create_room(self, join_code, *, scope_key=""):
            return join_code

        def mint_join_token(self, *args, **kwargs):
            return "x"

    _configure(settings, VIDEO_PROVIDER=TokenOnly)
    assert _present(client, token) == UNKNOWN


# ── Configuration ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("value, expected", [
    ("", ["stapel_video.W011"]),
    ("proxy", []),
    ("webhook", []),
    ("accepted_none", ["stapel_video.I001"]),
    ("Proxy", ["stapel_video.E012"]),
    ("none", ["stapel_video.E012"]),
    (True, ["stapel_video.E012"]),
])
def test_the_boundary_is_declared_or_warned_about(settings, value, expected):
    _configure(settings, MEDIA_BOUNDARY=value)
    assert [m.id for m in checks.check_media_boundary(None)] == expected


def test_the_boundary_is_off_by_default_and_the_environment_can_set_it(settings, monkeypatch):
    assert [m.id for m in checks.check_media_boundary(None)] == ["stapel_video.W011"]
    monkeypatch.setenv("MEDIA_BOUNDARY", "proxy")
    settings.STAPEL_VIDEO = dict(CONFIG)  # drops the cached value
    assert checks.check_media_boundary(None) == []


@pytest.mark.parametrize("resolver", [_async_yes, dict, None, "stapel_video.nowhere.gone"])
def test_a_resolver_that_can_never_answer_is_an_error(settings, resolver):
    _configure(settings, MEDIA_ADMISSION_RESOLVER=resolver)
    (message,) = checks.check_authorization_callables(None)
    assert message.id == "stapel_video.E013"
    assert "MEDIA_ADMISSION_RESOLVER" in message.msg


@pytest.mark.parametrize("boundary, own_rooms, expected", [
    ("webhook", True, ["stapel_video.W012"]),
    ("proxy", True, ["stapel_video.W012"]),
    ("", True, ["stapel_video.W011"]),
    ("webhook", False, []),
])
def test_a_host_with_its_own_rooms_needs_its_own_resolver(
    settings, boundary, own_rooms, expected
):
    extra = {"LIVE_ROOMS_PROVIDER": "stapel_video.tests.fakeliverooms.HostRoomsProvider"}
    _configure(settings, MEDIA_BOUNDARY=boundary, **(extra if own_rooms else {}))
    assert [m.id for m in checks.check_media_boundary(None)] == expected
    _configure(
        settings, MEDIA_BOUNDARY=boundary, MEDIA_ADMISSION_RESOLVER=lambda grant: True,
        **extra,
    )
    assert "stapel_video.W012" not in [m.id for m in checks.check_media_boundary(None)]


# ── The answer is quiet, and never repeats the token ───────────────────────


def _everything_logged(caplog):
    import logging

    text = [logging.Formatter().format(record) for record in caplog.records]
    return "\n".join(text + [repr(vars(record)) for record in caplog.records])


def _unreadable(token):
    raise RuntimeError(f"cannot read {token}")


@pytest.mark.parametrize("broken", ["resolver", "reader", "no uri", "authorization"])
def test_no_verdict_is_neither_mailed_nor_logged_with_the_token(
    client, settings, token, caplog, mailoutbox, monkeypatch, broken
):
    import logging

    from django.utils.log import AdminEmailHandler

    settings.DEBUG = False
    # Addresses since Django 6.0; (name, address) pairs before.
    settings.ADMINS = (
        ["ops@example.com"] if django.VERSION >= (6, 0) else [("Ops", "ops@example.com")]
    )
    uri, headers = f"/rtc?access_token={token}", {}
    if broken == "resolver":
        _configure(settings, MEDIA_ADMISSION_RESOLVER=_raises)
    elif broken == "reader":
        monkeypatch.setattr(LiveKitProvider, "read_token", lambda self, t: _unreadable(t))
    elif broken == "no uri":
        uri, headers = None, {"authorization": f"Bearer {token}"}
    else:
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
    handlers = [(logging.getLogger(name), AdminEmailHandler())
                for name in ("django.request", "stapel_video")]
    for logger, handler in handlers:
        logger.addHandler(handler)
    try:
        assert _ask(client, uri, **headers) == UNKNOWN
        assert _ask(client, uri, **headers) == UNKNOWN
    finally:
        for logger, handler in handlers:
            logger.removeHandler(handler)
    mine = [r for r in caplog.records if r.name.startswith("stapel_video")]
    assert len(mine) == 1  # said once, not once per attempt
    assert [r for r in caplog.records if r.name.startswith("django")] == []
    signature = token.rpartition(".")[2]
    assert signature not in _everything_logged(caplog)
    # The one line of this module, which shows that mail goes out here; Django's
    # own report of the 503, with the request headers in it, does not.
    (mail,) = mailoutbox
    assert signature not in mail.subject + mail.body


@pytest.mark.django_db(transaction=True)
def test_a_dead_database_is_503_under_atomic_requests(client, settings, monkeypatch):
    from django.db import OperationalError, connection

    def _down(*args, **kwargs):
        raise OperationalError("no connection")

    monkeypatch.setitem(connection.settings_dict, "ATOMIC_REQUESTS", True)
    monkeypatch.setattr(connection, "set_autocommit", _down)
    monkeypatch.setattr("stapel_video.admission._entitled", _down)
    client.raise_request_exception = False
    assert _present(client, _sign()) == UNKNOWN


# ── A token that does not state its user, and ids that begin alike ─────────


@pytest.fixture
def named_users(monkeypatch, django_user_model):
    """A user model whose keys are free text, so ``1_5`` can be somebody."""
    from django.db import models

    monkeypatch.setattr(django_user_model._meta, "pk", models.CharField(max_length=64))


@pytest.mark.parametrize("identity, known, verdict", [
    ("1_5_tab", {"1": True, "1_5": True}, True),
    ("1_5_tab", {"1": True, "1_5": False}, False),
    ("1_5_tab", {"1": False, "1_5": True}, False),
    ("1_5_tab", {"1": True}, None),
    ("1_5_tab", {"1": False}, False),
    ("1_5_tab", {}, False),
    ("1_5_tab", {"1_5": True}, True),
    ("1_tab", {"1": True}, True),
])
def test_one_id_does_not_vouch_for_a_longer_one(named_users, identity, known, verdict):
    from stapel_video.admission import _all_entitled

    assert _all_entitled(MediaGrant("r", identity), known) is verdict
    # Stated, there is nothing to guess.
    assert _all_entitled(MediaGrant("r", identity, "1"), {"1": True}) is True


def test_a_key_that_cannot_contain_the_separator_is_never_ambiguous():
    """The bundled user keys (numbers, UUIDs): a session id may contain one."""
    from stapel_video.admission import _all_entitled

    assert _all_entitled(MediaGrant("r", "1_5_tab"), {1: True}) is True


# ── What the media server would read elsewhere ─────────────────────────────


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete", "head", "options"])
def test_any_other_method_is_refused(client, token, method):
    """The media server reads a token from a form body, which is not seen here."""
    asked = {"HTTP_X_ORIGINAL_URI": f"/rtc?access_token={token}"}
    resp = getattr(client, method)(URL, **asked)
    assert (resp.status_code, resp.content) == (REFUSE, b"")
    assert _ask(
        client, asked["HTTP_X_ORIGINAL_URI"], HTTP_X_ORIGINAL_METHOD=method.upper()
    ) == REFUSE
    assert _ask(
        client, asked["HTTP_X_ORIGINAL_URI"], HTTP_X_ORIGINAL_METHOD="GET"
    ) == ALLOW


@pytest.mark.parametrize("algorithm", ["HS384", "HS512"])
def test_another_algorithm_is_refused(client, token, algorithm):
    claims = jwt.decode(token, options={"verify_signature": False})
    again = {
        name: jwt.encode(claims, SECRET, algorithm=name) for name in (algorithm, "HS256")
    }
    assert _present(client, again["HS256"]) == ALLOW
    assert _present(client, again[algorithm]) == REFUSE


@pytest.mark.parametrize("method, verdict", [
    (None, UNKNOWN), ("", UNKNOWN), ("GET", ALLOW), ("HEAD", REFUSE),
    ("POST", REFUSE), ("PUT", REFUSE),
])
def test_the_proxy_has_to_name_the_method(client, token, caplog, method, verdict):
    """A subrequest is a GET whatever the client sent, so nothing else tells."""
    named = {} if method is None else {"HTTP_X_ORIGINAL_METHOD": method}
    for _ in range(2):
        resp = client.get(URL, HTTP_X_ORIGINAL_URI=f"/rtc?access_token={token}", **named)
        assert (resp.status_code, resp.content) == (verdict, b"")
    said = [r.getMessage() for r in caplog.records if r.name.startswith("stapel_video")]
    assert len(said) == (1 if verdict == UNKNOWN else 0)
    assert all("X-Original-Method" in line and token not in line for line in said)


# The recipe as text. No nginx runs here: these say what the fragment contains, not
# what a proxy does with it.


def _documented(location):
    from pathlib import Path

    text = (Path(__file__).parent.parent / "MODULE.md").read_text()
    lines = text.split(f"\n{location} {{\n")[1].split("\n}")[0].splitlines()
    return [line.partition(" #")[0].strip() for line in lines]


#: Without the header a page on another origin cannot read the probe's answer.
_PROBE = (
    'if ($request_method = HEAD) '
    '{ add_header Access-Control-Allow-Origin "*" always; return 200; }'
)


def test_the_documented_proxy_answers_head_at_the_root_and_passes_nothing_on():
    """A bare-host ``LIVEKIT_CLIENT_URL`` is probed at ``/``."""
    assert [line for line in _documented("location = /") if line not in ("", "}")] == [
        _PROBE, "return 404;",
    ]


def test_the_documented_proxy_answers_head_and_checks_get():
    signalling = _documented("location /rtc")
    # HEAD, with or without a token: 200 from the proxy, by the only rule that
    # answers anything itself.
    assert [line for line in signalling if "return" in line or line.startswith("if")] == [
        _PROBE
    ]
    # GET goes to the check, and any other method is refused before it.
    assert "auth_request /_media_admission;" in signalling
    assert "limit_except GET { deny all; }" in signalling
    assert "access_log off;" in signalling
    check = _documented("location = /_media_admission")
    assert "proxy_set_header X-Original-Method $request_method;" in check
    assert "proxy_set_header X-Original-URI $request_uri;" in check
    assert not any("return" in line for line in check)


def test_a_get_without_a_token_that_reaches_the_check_is_refused(client):
    assert _ask(client, "/rtc") == REFUSE


# ── Rows of the version before ─────────────────────────────────────────────


@pytest.mark.parametrize("status, verdict", [
    ("admitted", ALLOW), ("left", ALLOW), ("waiting", REFUSE), ("denied", REFUSE),
])
def test_a_room_row_of_the_version_before_is_judged_by_its_status(
    client, room, other_user, status, verdict
):
    """It fills in none of the columns added since, and its tokens state no user."""
    RoomParticipant.objects.create(room=room, user=other_user, status=status, left_at=None)
    assert _present(client, _sign(sub=f"{other_user.pk}_tab")) == verdict


def test_a_call_row_of_the_version_before_is_judged_by_its_state(client, user, other_user):
    call = Call.objects.create(
        caller=user, callee=other_user, room_name="call-1", state=CallState.ACCEPTED,
        answered_at=dj_timezone.now(), caller_session=None, answered_session=None,
        media_closed_at=None, media_retry_at=None,
    )
    grant = {"video": {"roomJoin": True, "room": call.room_name}}
    for party in (user, other_user):
        assert _present(client, _sign(sub=f"{party.pk}_tab", **grant)) == ALLOW
