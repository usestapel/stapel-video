"""Do the media server's webhooks reach this deployment, and would anybody notice?"""
import json
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from stapel_video import services, webhook_health
from stapel_video.models import Room, WebhookHealth
from stapel_video.providers import VideoProviderError

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _run_on_commit(monkeypatch):
    """Commit at once, so that a test reads like a request of its own."""
    monkeypatch.setattr(
        webhook_health.transaction, "on_commit", lambda fn, **kwargs: fn()
    )
    monkeypatch.setattr(webhook_health, "_last_logged", None)


def _configure(settings, **extra):
    settings.STAPEL_VIDEO = {**settings.STAPEL_VIDEO, **extra}


def _webhook(client, auth="signed", event="track_published"):
    return client.post(
        "/video/api/v1/webhook", data=json.dumps({"event": event}),
        content_type="application/json", HTTP_AUTHORIZATION=auth,
    )


def _grant(user):
    room = Room.objects.create(created_by=user)
    return services._mint_token(room, user)


def _shift(**ago):
    """Everything on record happened that much earlier."""
    row = WebhookHealth.objects.get()
    for field in ("last_accepted_at", "last_rejected_at", "waiting_since", "last_grant_at"):
        if getattr(row, field):
            setattr(row, field, getattr(row, field) - timedelta(**ago))
    row.save()


# ── What is recorded ───────────────────────────────────────────────────────


def test_an_accepted_webhook_is_recorded(client):
    before = timezone.now()
    assert _webhook(client).status_code == 200
    row = WebhookHealth.objects.get()
    assert row.last_accepted_at >= before
    assert (row.last_rejected_at, row.rejected_count) == (None, 0)


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(webhook_health, "monotonic", lambda: now[0])
    return now


def test_rejected_webhooks_are_counted_apart(client, clock):
    """Anybody can send one, so they write at most once in ten seconds."""
    for _ in range(3):
        assert _webhook(client, auth="invalid").status_code == 400
    row = WebhookHealth.objects.get()
    assert row.rejected_count == 1 and row.last_rejected_at
    assert row.last_accepted_at is None
    clock[0] += 10
    _webhook(client, auth="invalid")
    assert WebhookHealth.objects.get().rejected_count == 4


def test_a_flood_of_rejected_webhooks_costs_no_queries(clock, django_assert_num_queries):
    webhook_health.record_rejected()
    with django_assert_num_queries(0):
        for _ in range(50):
            webhook_health.record_rejected()


def test_a_count_that_could_not_be_written_is_kept(clock, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(webhook_health, "_write", lambda **values: 1 / 0)
        webhook_health.record_rejected()
    clock[0] += 10
    webhook_health.record_rejected()
    assert WebhookHealth.objects.get().rejected_count == 2


def test_the_providers_own_failure_in_a_handler_is_not_a_rejected_webhook(
    client, settings
):
    def _handler(parsed):
        raise VideoProviderError("roster unavailable")

    _configure(settings, WEBHOOK_HANDLERS={"track_published": _handler})
    _webhook(client)
    row = WebhookHealth.objects.get()
    assert row.rejected_count == 0 and row.last_accepted_at


def test_a_burst_costs_one_read_each(client, django_assert_num_queries):
    webhook_health.record_accepted()
    with django_assert_num_queries(1):
        webhook_health.record_accepted()


@pytest.mark.parametrize("auth,status", [("signed", 200), ("invalid", 400)])
def test_bookkeeping_never_fails_a_webhook(client, monkeypatch, auth, status):
    def _broken(*args, **kwargs):
        raise RuntimeError("no such table")

    monkeypatch.setattr(webhook_health, "_row", _broken)
    assert _webhook(client, auth=auth).status_code == status


def test_bookkeeping_never_fails_a_grant(user, monkeypatch):
    monkeypatch.setattr(webhook_health, "_row", lambda: 1 / 0)
    assert _grant(user)


# ── Silence ────────────────────────────────────────────────────────────────


def test_nothing_is_wrong_while_nobody_is_in_a_call():
    assert webhook_health.silence() is None


def test_a_grant_no_webhook_followed_is_silence(user):
    _grant(user)
    assert webhook_health.silence() is None
    _shift(minutes=11)
    problem = webhook_health.silence()
    assert problem.level == "warning" and "11 min" in problem.message


def test_a_webhook_after_the_grant_ends_it(client, user):
    _grant(user)
    _shift(minutes=11)
    _webhook(client)
    assert webhook_health.silence() is None


def test_a_webhook_right_after_another_still_ends_it(client, user):
    """The write is skipped for a burst, never while a grant is waiting."""
    _webhook(client)
    _grant(user)
    _webhook(client)
    _shift(minutes=11)
    assert webhook_health.silence() is None


def test_a_long_quiet_call_is_not_silence(client, user):
    _grant(user)
    _webhook(client)
    _shift(minutes=50)
    assert webhook_health.silence() is None


def test_the_wait_counts_from_the_first_grant(user):
    _grant(user)
    _shift(minutes=11)
    _grant(user)
    assert webhook_health.silence()


def test_silence_ends_when_no_token_is_left_to_use(user):
    _grant(user)
    _shift(hours=3)
    assert webhook_health.silence() is None


def test_a_call_grant_counts_too(settings, user, other_user, rf):
    _configure(
        settings, CALL_AUTHORIZER="stapel_video.calls.authorize.allow_any",
        CALL_THREAD_MESSAGE_FUNCTION="",
    )
    from stapel_video.calls.services import create_call

    create_call(user, callee_id=other_user.pk, request=rf.post("/"))
    assert WebhookHealth.objects.get().waiting_since


@pytest.mark.parametrize("boundary,level", [
    ("", "warning"), ("proxy", "warning"), ("accepted_none", "warning"), ("webhook", "error"),
])
def test_it_is_an_error_where_the_boundary_depends_on_webhooks(
    settings, user, boundary, level
):
    _configure(settings, MEDIA_BOUNDARY=boundary)
    _grant(user)
    _shift(minutes=11)
    assert webhook_health.silence().level == level


@pytest.mark.parametrize("minutes,silent", [("5", True), (20, False), (0, False)])
def test_the_threshold_is_a_setting(settings, user, minutes, silent):
    _configure(settings, WEBHOOK_SILENCE_MINUTES=minutes)
    _grant(user)
    _shift(minutes=11)
    assert bool(webhook_health.silence()) is silent


def test_rejected_webhooks_name_the_likely_cause(client, user):
    _grant(user)
    _shift(minutes=11)
    _webhook(client, auth="invalid")
    message = webhook_health.silence().message
    assert "LIVEKIT_API_SECRET" in message
    # Anybody can post to the address: a wrong key is one explanation of two.
    assert "not from the media server" in message


def test_a_rejection_right_after_another_is_written_when_its_turn_comes(
    monkeypatch, clock
):
    """Held back in memory it would be missing from the alarm for good."""
    due = []
    monkeypatch.setattr(
        webhook_health, "_later", lambda seconds, work: due.append((seconds, work))
    )
    webhook_health.record_rejected()
    assert WebhookHealth.objects.get().rejected_count == 1 and due == []
    clock[0] += 4
    for _ in range(3):
        webhook_health.record_rejected()
    ((seconds, flush),) = due  # one write, however many are waiting
    assert seconds == pytest.approx(6)
    WebhookHealth.objects.update(last_rejected_at=None)
    clock[0] += 6
    flush()
    row = WebhookHealth.objects.get()
    assert row.rejected_count == 4 and row.last_rejected_at
    clock[0] += 1
    webhook_health.record_rejected()
    assert len(due) == 2  # and the next one waits its turn again


def test_no_webhook_at_all_points_at_the_address(user):
    _grant(user)
    _shift(minutes=11)
    message = webhook_health.silence().message
    assert "No rejected one is on record" in message and "address" in message
    assert "LIVEKIT_API_SECRET" not in message


# ── Where it is seen ───────────────────────────────────────────────────────


def test_the_health_endpoint_names_it(user):
    from stapel_core.django.monitoring import health

    probe = {name: probe for name, probe, _ in health._dependency_checks}["video_webhooks"]
    critical = {name: flag for name, _, flag in health._dependency_checks}["video_webhooks"]
    assert probe() is True and critical is False
    _grant(user)
    _shift(minutes=11)
    assert probe() is False


def test_the_health_endpoint_says_when_it_cannot_tell(monkeypatch):
    monkeypatch.setattr(webhook_health, "silence", lambda: 1 / 0)
    assert webhook_health.probe() is None


@pytest.mark.parametrize("boundary,level", [("", "WARNING"), ("webhook", "ERROR")])
def test_the_sweeper_logs_it_once_in_a_while(settings, user, caplog, boundary, level):
    from stapel_video.calls.sweeper import sweep_calls

    _configure(settings, MEDIA_BOUNDARY=boundary)
    _grant(user)
    _shift(minutes=11)
    for _ in range(3):
        sweep_calls()
    said = [record for record in caplog.records if "webhook" in record.getMessage()]
    assert [record.levelname for record in said] == [level]


def _status(**options):
    out = StringIO()
    call_command("video_webhook_status", stdout=out, **options)
    return out.getvalue()


def test_the_command_prints_the_record(client):
    assert "never" in _status()
    _webhook(client)
    _webhook(client, auth="invalid")
    text = _status()
    assert str(WebhookHealth.objects.get().last_accepted_at.year) in text
    assert "rejected: 1" in text


def test_the_command_fails_on_silence(user):
    _grant(user)
    _shift(minutes=11)
    with pytest.raises(CommandError, match="webhook"):
        _status()


def test_the_command_waits_for_a_webhook(client, monkeypatch):
    """The proof that one arrives and is accepted, for either boundary."""
    from stapel_video.management.commands import video_webhook_status as command

    _webhook(client)
    _shift(minutes=1)
    monkeypatch.setattr(command, "sleep", lambda seconds: _webhook(client))
    assert "accepted" in _status(wait=5)

    monkeypatch.setattr(command, "sleep", lambda seconds: None)
    _shift(minutes=1)
    with pytest.raises(CommandError, match="No webhook was accepted"):
        _status(wait=0.05)


def test_the_command_is_not_put_off_by_a_strangers_post(client, monkeypatch):
    from stapel_video.management.commands import video_webhook_status as command

    sent = iter(["invalid", "signed"])
    monkeypatch.setattr(
        command, "sleep", lambda seconds: _webhook(client, auth=next(sent))
    )
    assert "accepted" in _status(wait=5)


def test_the_command_says_that_one_was_rejected(client, monkeypatch):
    from stapel_video.management.commands import video_webhook_status as command

    monkeypatch.setattr(command, "sleep", lambda seconds: _webhook(client, auth="invalid"))
    with pytest.raises(CommandError, match="rejected"):
        _status(wait=0.05)
    assert "approximate" in _status()
