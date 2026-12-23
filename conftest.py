def pytest_configure(config):
    from django.conf import settings
    if not settings.configured:
        # Single source of truth for this block lives in _codegen_settings.py so
        # the test harness and the contract-emission harness (make contract) can
        # never drift (contract-pipeline.md §3).
        from stapel_video._codegen_settings import settings_kwargs

        settings.configure(**settings_kwargs())
        import django
        django.setup()

        from stapel_core.comm.schemas import autoload_schemas
        autoload_schemas()


import pytest  # noqa: E402

#: The skip reason of every test that needs row locks and concurrent writers.
#: The same rule and the same words as stapel-core's own suite.
POSTGRES_ONLY_REASON = "needs a real Postgres"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """With STAPEL_TEST_DATABASE_URL set, a PostgreSQL-only test that skips
    is an error: the PostgreSQL job cannot go green by not running them."""
    import os

    outcome = yield
    report = outcome.get_result()
    if not report.skipped or not os.environ.get("STAPEL_TEST_DATABASE_URL"):
        return
    longrepr = report.longrepr
    reason = longrepr[2] if isinstance(longrepr, tuple) and len(longrepr) == 3 else str(longrepr)
    if POSTGRES_ONLY_REASON in str(reason):
        report.outcome = "failed"
        report.longrepr = (
            "a PostgreSQL-only test was skipped although STAPEL_TEST_DATABASE_URL "
            f"is set: {reason}"
        )


@pytest.fixture
def api_client():
    from rest_framework.test import APIClient
    return APIClient()


@pytest.fixture
def user(db):
    from django.contrib.auth import get_user_model
    return get_user_model().objects.create_user(
        username="alice", email="alice@example.com", password="x"
    )


@pytest.fixture
def other_user(db):
    from django.contrib.auth import get_user_model
    return get_user_model().objects.create_user(
        username="bob", email="bob@example.com", password="x"
    )


@pytest.fixture
def auth_client(api_client, user):
    api_client.force_authenticate(user=user)
    return api_client


def _collect(topics):
    """Subscribe to *topics* (in-process) and collect the Event envelopes.
    Delivery is synchronous with OUTBOX disabled, so the list is populated by
    the time emit() returns."""
    from stapel_core.comm import action_registry, subscribe_action

    collected = []

    def _handler(event):
        collected.append(event)

    for topic in topics:
        subscribe_action(topic, _handler)
    try:
        yield collected
    finally:
        for topic in topics:
            handlers = action_registry._subscribers.get(topic, [])
            if _handler in handlers:
                handlers.remove(_handler)


@pytest.fixture
def captured_events():
    yield from _collect(["video.egress_ended"])


@pytest.fixture
def presence_events():
    """Every presence fact this module emits, in order."""
    yield from _collect(["video.participant.joined", "video.participant.left"])


@pytest.fixture(autouse=True)
def _clean_provider_state():
    """The FakeProvider keeps its call log and its fake roster on the CLASS
    (tests read it without owning the instance the seam built), so a leftover
    room roster would make the sweeper's behaviour depend on test order."""
    from stapel_video.tests.fakeprovider import FakeProvider

    from stapel_video import admission

    admission._logged.clear()
    FakeProvider.live = {}
    FakeProvider.call_mints = []
    FakeProvider.call_rooms = []
    FakeProvider.deletions = []
    FakeProvider.mints = []
    FakeProvider.client_url_value = "wss://fake.example/rtc"
    yield
    FakeProvider.live = {}
    FakeProvider.call_mints = []
    FakeProvider.call_rooms = []
    FakeProvider.deletions = []
