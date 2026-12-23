"""``/calls/{id}/token`` serves the caller's own device, as it does the callee's."""
import pytest
from django.urls import reverse

from stapel_video.calls.models import Call

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _open_gate(settings):
    settings.STAPEL_VIDEO = {
        **settings.STAPEL_VIDEO,
        "CALL_AUTHORIZER": "stapel_video.calls.authorize.allow_any",
        "CALL_THREAD_MESSAGE_FUNCTION": "",
    }


@pytest.fixture
def place(api_client, user, other_user):
    def _place(**body):
        api_client.force_authenticate(user=user)
        resp = api_client.post(
            reverse("video-calls"), {"callee_id": str(other_user.pk), **body}, format="json"
        )
        assert resp.status_code == 201, resp.data
        return resp.data["call"]["id"]

    return _place


@pytest.fixture
def token(api_client, user):
    def _token(call_id, **body):
        api_client.force_authenticate(user=user)
        return api_client.post(
            reverse("video-call-token", args=[call_id]), body, format="json"
        )

    return _token


def test_another_device_of_the_caller_gets_no_token(place, token):
    call_id = place(client_session_id="tab-1")
    resp = token(call_id, client_session_id="tab-2")
    assert resp.status_code == 409
    assert resp.data["localizable_error"] == "error.409.video_call_other_session"
    assert "token" not in resp.data


@pytest.mark.parametrize("body", [{}, {"client_session_id": "tab-1"}])
def test_the_same_device_or_none_named_gets_one(place, token, body):
    assert token(place(client_session_id="tab-1"), **body).status_code == 200


def test_a_caller_that_named_no_device_is_not_held_to_one(place, token):
    call_id = place()
    assert Call.objects.get(pk=call_id).caller_session is None
    assert token(call_id, client_session_id="tab-2").status_code == 200


def test_two_long_ids_never_pass_for_one_another(place, token):
    call_id = place(client_session_id="x" * 300 + "a")
    assert token(call_id, client_session_id="x" * 300 + "b").status_code == 409
    assert token(call_id, client_session_id="x" * 300 + "a").status_code == 200


def test_the_device_that_repeats_a_keyed_create_holds_the_call(place, token):
    """Only the client that placed the call knows its key."""
    call_id = place(client_session_id="tab-1", client_call_id="key")
    assert place(client_session_id="tab-2", client_call_id="key") == call_id
    assert token(call_id, client_session_id="tab-2").status_code == 200
    assert token(call_id, client_session_id="tab-1").status_code == 409
    assert place(client_call_id="key") == call_id
    assert token(call_id, client_session_id="tab-2").status_code == 200
