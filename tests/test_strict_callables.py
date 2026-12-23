"""Only a literal ``True`` from a host-supplied callable authorizes anything.

One table of answers, put to each place that asks the host a yes/no question.
Everything in it but ``True`` is a refusal: a coroutine and a class are truthy
objects that say nothing about the person asking.
"""
import functools
import gc
import warnings

import pytest
from django.urls import reverse
from rest_framework.exceptions import APIException

from stapel_video import checks
from stapel_video.calls.models import Call
from stapel_video.models import Room, RoomParticipant
from stapel_video.scope import ScopeProvider
from stapel_video.tests.fakeprovider import FakeProvider

FAKE = "stapel_video.tests.fakeprovider.FakeProvider"


async def _async_yes(*args, **kwargs):
    return True


class _AClass:
    def __init__(self, *args, **kwargs):
        pass


class _AsyncCallable:
    async def __call__(self, *args, **kwargs):
        return True


def _generator(*args, **kwargs):
    yield True


def _raises(*args, **kwargs):
    raise RuntimeError("the host's own bug")


def _answers(value):
    return lambda *args, **kwargs: value


#: Everything that must not authorize.
NOT_TRUE = {
    "async function": _async_yes,
    "async partial": functools.partial(_async_yes),
    "async __call__": _AsyncCallable(),
    "class": _AClass,
    "generator": _generator,
    "None": _answers(None),
    "one": _answers(1),
    "yes": _answers("yes"),
    "a row": _answers({"id": 1}),
    "zero": _answers(0),
    "False": _answers(False),
    "exception": _raises,
}

refused = pytest.mark.parametrize("answer", NOT_TRUE.values(), ids=NOT_TRUE.keys())


class _Unavailable(APIException):
    status_code = 503
    default_detail = "could not ask"


def _unavailable(*args, **kwargs):
    raise _Unavailable()


def _configure(settings, **extra):
    settings.STAPEL_VIDEO = {"VIDEO_PROVIDER": FAKE, "CALL_NOTIFY_ON_RING": False, **extra}


def _scope_provider(**methods):
    """A provider class whose methods are the given callables, taken as is."""
    base = {
        "resolve": lambda self, request: "scope-1",
        "filter": lambda self, queryset, request: queryset,
        "is_member": lambda self, request, scope_key: False,
    }
    given = {
        name: staticmethod(fn) if callable(fn) else fn for name, fn in methods.items()
    }
    return type("HostScope", (ScopeProvider,), {**base, **given})


# ── CALL_AUTHORIZER ────────────────────────────────────────────────────────


def _place(api_client, caller, callee):
    api_client.force_authenticate(user=caller)
    return api_client.post(
        reverse("video-calls"),
        {"callee_id": str(callee.pk), "thread_key": "conv-1"},
        format="json",
    )


@refused
@pytest.mark.django_db
def test_a_call_needs_a_literal_true(api_client, user, other_user, settings, answer):
    _configure(settings, CALL_AUTHORIZER=answer)
    resp = _place(api_client, user, other_user)
    assert resp.status_code == 403, resp.data
    assert resp.data["localizable_error"] == "error.403.video_call_not_allowed"
    assert Call.objects.count() == 0


@pytest.mark.django_db
def test_a_literal_true_places_the_call(api_client, user, other_user, settings):
    _configure(settings, CALL_AUTHORIZER=_answers(True))
    assert _place(api_client, user, other_user).status_code == 201


@pytest.mark.django_db
def test_an_authorizer_that_could_not_ask_answers_503(
    api_client, user, other_user, settings
):
    _configure(settings, CALL_AUTHORIZER=_unavailable)
    assert _place(api_client, user, other_user).status_code == 503
    assert Call.objects.count() == 0


@pytest.mark.parametrize("exists", [1, "yes", "false", None, False])
@pytest.mark.django_db
def test_a_thread_exists_only_when_the_peer_says_true(
    api_client, user, other_user, settings, exists
):
    from stapel_core.comm import function, function_registry

    name = "test.loosely_typed_participants"

    @function(name)
    def _participants(payload):
        people = [{"user_id": str(user.pk)}, {"user_id": str(other_user.pk)}]
        return {"conversations": {"conv-1": {"exists": exists, "participants": people}}}

    _configure(settings, CALL_PARTICIPANTS_FUNCTION=name)
    try:
        assert _place(api_client, user, other_user).status_code == 403
    finally:
        function_registry._providers.pop(name, None)


# ── USAGE_AUTHORIZER ───────────────────────────────────────────────────────


@refused
@pytest.mark.django_db
def test_a_usage_read_needs_a_literal_true(auth_client, settings, answer):
    _configure(settings, USAGE_AUTHORIZER=answer)
    assert auth_client.get("/video/api/v1/scopes/a/usage/").status_code == 404


@pytest.mark.django_db
def test_a_literal_true_opens_the_usage_read(auth_client, settings):
    _configure(settings, USAGE_AUTHORIZER=_answers(True))
    assert auth_client.get("/video/api/v1/scopes/a/usage/").status_code == 200


# ── SCOPE_PROVIDER.is_member ───────────────────────────────────────────────


def _trusted_room(user):
    from stapel_video.services import create_room

    return create_room(user, scope_key="scope-1", access_level="scope_trusted")


def _join(api_client, user, room):
    api_client.force_authenticate(user=user)
    return api_client.post(f"/video/api/v1/rooms/{room.join_code}/join", {}, format="json")


@pytest.mark.parametrize(
    "answer", [v for v in NOT_TRUE.values() if v is not _raises],
    ids=[k for k, v in NOT_TRUE.items() if v is not _raises],
)
@pytest.mark.django_db
def test_skipping_the_lobby_needs_a_literal_true(
    api_client, user, other_user, settings, answer
):
    _configure(settings, SCOPE_PROVIDER=_scope_provider(is_member=answer))
    room = _trusted_room(user)
    minted = len(FakeProvider.mints)
    resp = _join(api_client, other_user, room)
    assert (resp.status_code, resp.data["status"]) == (200, "waiting")
    assert not resp.data["token"]
    assert len(FakeProvider.mints) == minted


@pytest.mark.django_db
def test_a_literal_true_skips_the_lobby(api_client, user, other_user, settings):
    _configure(settings, SCOPE_PROVIDER=_scope_provider(is_member=_answers(True)))
    assert _join(api_client, other_user, _trusted_room(user)).data["status"] == "admitted"


@pytest.mark.django_db
def test_a_membership_that_could_not_be_asked_answers_503_and_leaves_no_row(
    api_client, user, other_user, settings
):
    _configure(settings, SCOPE_PROVIDER=_scope_provider(is_member=_unavailable))
    room = _trusted_room(user)
    assert _join(api_client, other_user, room).status_code == 503
    assert not RoomParticipant.objects.filter(room=room, user=other_user).exists()


# ── SCOPE_PROVIDER.resolve ─────────────────────────────────────────────────

NOT_A_KEY = {
    "async function": _async_yes, "class": _AClass, "one": _answers(1),
    "a row": _answers({"id": 1}), "True": _answers(True),
}


@pytest.mark.parametrize("answer", NOT_A_KEY.values(), ids=NOT_A_KEY.keys())
@pytest.mark.django_db
def test_a_scope_key_is_a_string_or_nothing_is_created(
    api_client, user, other_user, settings, answer
):
    """A coroutine's repr would otherwise be stored as a tenant's name."""
    _configure(
        settings, SCOPE_PROVIDER=_scope_provider(resolve=answer),
        CALL_AUTHORIZER=_answers(True),
    )
    assert _place(api_client, user, other_user).status_code == 503
    assert api_client.post("/video/api/v1/rooms", {}, format="json").status_code == 503
    assert not Call.objects.exists() and not Room.objects.exists()


@pytest.mark.django_db
def test_no_scope_is_an_answer_for_a_call_and_not_for_a_room(
    api_client, user, other_user, settings
):
    _configure(
        settings, SCOPE_PROVIDER=_scope_provider(resolve=_answers(None)),
        CALL_AUTHORIZER=_answers(True),
    )
    assert _place(api_client, user, other_user).status_code == 201
    assert Call.objects.get().scope_key == ""
    assert api_client.post("/video/api/v1/rooms", {}, format="json").status_code == 503


# ── The refusal says why ───────────────────────────────────────────────────


def test_a_refused_coroutine_is_logged_and_closed(caplog):
    from stapel_video.strict import allows

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert allows("CALL_AUTHORIZER", _async_yes) is False
        gc.collect()
    assert "CALL_AUTHORIZER" in caplog.text and "coroutine" in caplog.text


def test_a_plain_no_is_not_logged(caplog):
    from stapel_video.strict import allows

    assert allows("CALL_AUTHORIZER", _answers(False)) is False
    assert caplog.text == ""


# ── E013: the same, at boot ────────────────────────────────────────────────

CANNOT_ANSWER = {
    key: NOT_TRUE[key]
    for key in ("async function", "async partial", "async __call__", "class", "generator")
}
at_boot = pytest.mark.parametrize("target", CANNOT_ANSWER.values(), ids=CANNOT_ANSWER.keys())


def _ids():
    return [m.id for m in checks.check_authorization_callables(None)]


@at_boot
@pytest.mark.parametrize("key", ["CALL_AUTHORIZER", "USAGE_AUTHORIZER"])
def test_a_setting_that_can_never_answer_true_is_an_error(settings, key, target):
    _configure(settings, **{key: target})
    (message,) = checks.check_authorization_callables(None)
    assert message.id == "stapel_video.E013" and key in message.msg


@at_boot
@pytest.mark.parametrize("method", ["is_member", "resolve"])
def test_a_provider_method_that_can_never_answer_is_an_error(settings, method, target):
    _configure(settings, SCOPE_PROVIDER=_scope_provider(**{method: target}))
    (message,) = checks.check_authorization_callables(None)
    assert message.id == "stapel_video.E013" and method in message.msg


def test_an_async_method_is_seen_on_a_provider_instance_too(settings):
    class Host(ScopeProvider):
        async def is_member(self, request, scope_key):
            return True

    _configure(settings, SCOPE_PROVIDER=Host())
    assert _ids() == ["stapel_video.E013"]


@pytest.mark.parametrize("target", [None, 1, "stapel_video.calls.authorize.gone"])
def test_a_call_authorizer_that_is_not_a_function_is_an_error(settings, target):
    _configure(settings, CALL_AUTHORIZER=target)
    assert _ids() == ["stapel_video.E013"]


def test_a_method_that_is_not_callable_is_an_error(settings):
    _configure(settings, SCOPE_PROVIDER=_scope_provider(is_member=None))
    assert _ids() == ["stapel_video.E013"]


def test_a_broken_usage_authorizer_stays_with_its_own_check(settings):
    _configure(settings, USAGE_AUTHORIZER="stapel_video.usage.gone")
    assert _ids() == []
    assert [m.id for m in checks.check_usage_authorizer(None)] == ["stapel_video.E011"]


def test_the_shipped_callables_pass(settings):
    _configure(settings)
    assert _ids() == []


def test_plain_functions_partials_and_callable_objects_pass(settings):
    class Rule:
        def __call__(self, *args, **kwargs):
            return True

    _configure(
        settings, CALL_AUTHORIZER=Rule(), USAGE_AUTHORIZER=functools.partial(_answers(True)),
    )
    assert _ids() == []


def test_the_check_is_registered():
    from django.core.checks.registry import registry

    assert checks.check_authorization_callables in registry.registered_checks


# ── A membership question that failed ──────────────────────────────────────


@pytest.fixture
def trusted_room(user):
    return Room.objects.create(
        created_by=user, join_code="aaa-bbbb-ccc", access_level="scope_trusted"
    )


def _knock(api_client, person):
    api_client.force_authenticate(user=person)
    return api_client.post("/video/api/v1/rooms/aaa-bbbb-ccc/join", {}, format="json")


@pytest.mark.django_db
def test_a_membership_check_that_raises_is_503_and_writes_no_row(
    api_client, trusted_room, other_user, settings
):
    _configure(settings, SCOPE_PROVIDER=_scope_provider(is_member=_raises))
    assert _knock(api_client, other_user).status_code == 503
    assert not trusted_room.participants.exists()


@pytest.mark.django_db
def test_a_room_without_a_lobby_does_not_ask_who_is_a_member(
    api_client, trusted_room, other_user, settings
):
    Room.objects.update(admit_required=False)
    _configure(settings, SCOPE_PROVIDER=_scope_provider(is_member=_raises))
    assert _knock(api_client, other_user).data["status"] == "admitted"


def test_the_boot_check_reads_partials_only():
    """An object that answers every attribute, and one that names its target."""
    from unittest.mock import Mock

    from stapel_video.strict import why_never_true

    class Sync:
        func, keywords = staticmethod(_async_yes), {}

        def __call__(self, *args):
            return True

    assert why_never_true(Mock(return_value=True, spec=["func", "keywords", "__call__"])) is None
    assert why_never_true(Sync()) is None
    nested = functools.partial(functools.partial(_AsyncCallable()))
    assert "async" in why_never_true(nested)
