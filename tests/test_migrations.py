"""The migrations that build an index beside a running service.

On SQLite they run forwards and back in a process of their own, because the suite
creates its tables from the models. On PostgreSQL they also run over what an
interrupted ``CONCURRENTLY`` build leaves behind: an INVALID index.
"""
import subprocess
import sys

import pytest
from django.db import DatabaseError, connection

CLIENT_ID = "video_call_uniq_client_id"
ROOM_REF = "video_room_provider_ref"

BACK_AND_FORTH = """
import sys
from stapel_video._codegen_settings import settings_kwargs
from django.conf import settings
kwargs = settings_kwargs()
kwargs["MIGRATION_MODULES"] = {}
kwargs["DATABASES"] = {
    "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": sys.argv[1]}
}
settings.configure(**kwargs)
import django
django.setup()
from django.core.management import call_command
from django.db import connection

def names():
    with connection.cursor() as cursor:
        cursor.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        return {row[0] for row in cursor.fetchall()}

for target in (None, "0005", None):
    call_command("migrate", "video", *([target] if target else []), verbosity=0)
    print(sorted(names() & {"%s", "%s"}))
""" % (CLIENT_ID, ROOM_REF)


def test_the_index_migrations_run_forwards_and_back_on_sqlite(tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", BACK_AND_FORTH, str(tmp_path / "db.sqlite3")],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    both = str(sorted([CLIENT_ID, ROOM_REF]))
    assert result.stdout.splitlines() == [both, "[]", both]


# ── PostgreSQL ─────────────────────────────────────────────────────────────


def _migrate(target):
    from django.db.migrations.executor import MigrationExecutor

    executor = MigrationExecutor(connection)
    targets = [("video", target)] if target else [
        key for key in executor.loader.graph.leaf_nodes() if key[0] == "video"
    ]
    return executor.migrate(targets).apps


def _valid(name):
    """True, False for an INVALID index, None for none."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT i.indisvalid FROM pg_index i JOIN pg_class c "
            "ON c.oid = i.indexrelid WHERE c.relname = %s", [name],
        )
        row = cursor.fetchone()
    return row[0] if row else None


@pytest.fixture
def migrated_back():
    """Whatever a test does to the schema, the next one finds it complete."""
    yield
    from stapel_video.models import Call

    Call.objects.all().delete()
    _migrate(None)


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_an_interrupted_unique_build_is_replaced(migrated_back, user, other_user):
    """The way it really breaks: duplicates make the build fail halfway."""
    old = _migrate("0005_call_signalling").get_model("video", "Call")
    twins = [
        old.objects.create(
            caller_id=user.pk, callee_id=other_user.pk, room_name=name,
            state="ended", client_call_id="key",
        ) for name in ("one", "two")
    ]
    with pytest.raises(DatabaseError):
        _migrate("0006_call_client_id_unique")
    assert _valid(CLIENT_ID) is False
    twins[1].delete()
    _migrate("0006_call_client_id_unique")
    assert _valid(CLIENT_ID) is True
    _migrate("0005_call_signalling")
    assert _valid(CLIENT_ID) is None


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_an_interrupted_room_index_is_replaced(migrated_back):
    _migrate("0008_webhook_health")
    assert _valid(ROOM_REF) is None
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE INDEX {ROOM_REF} ON video_room (provider_room_ref)")
        cursor.execute(
            "UPDATE pg_index SET indisvalid = false WHERE indexrelid = %s::regclass",
            [ROOM_REF],
        )
    assert _valid(ROOM_REF) is False
    _migrate(None)
    assert _valid(ROOM_REF) is True
    _migrate("0008_webhook_health")
    assert _valid(ROOM_REF) is None


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_the_nullable_parties_lock_only_the_calls_table(migrated_back):
    """The locks the migration holds at its end, which are all it took."""
    from django.contrib.auth import get_user_model
    from django.db.migrations.executor import MigrationExecutor

    from stapel_video.calls.models import Call

    calls, users = Call._meta.db_table, get_user_model()._meta.db_table
    held = {}

    def _wrapper(execute, sql, params, many, context):
        if sql.startswith('INSERT INTO "django_migrations"'):
            with connection.connection.cursor() as cursor:
                cursor.execute(
                    "SELECT c.relname, l.mode FROM pg_locks l "
                    "JOIN pg_class c ON c.oid = l.relation "
                    "WHERE l.pid = pg_backend_pid() AND c.relkind = 'r' "
                    "AND c.relnamespace = 'public'::regnamespace"
                )
                for table, mode in cursor.fetchall():
                    held.setdefault(table, set()).add(mode)
        return execute(sql, params, many, context)

    def _run(target):
        held.clear()
        with connection.execute_wrapper(_wrapper):
            _migrate(target)
        return dict(held)

    _migrate("0009_room_provider_ref_index")
    foreign_keys = _party_columns()
    assert foreign_keys == [("callee_id", True, True), ("caller_id", True, True)]
    forwards = _run("0010_call_party_nullable")
    print("pg_locks held by 0010:", forwards)
    assert forwards.get(calls) == {"AccessExclusiveLock"}
    assert users not in forwards
    assert _party_columns() == [("callee_id", False, True), ("caller_id", False, True)]
    executor = MigrationExecutor(connection)
    assert executor.loader.applied_migrations.keys() >= {("video", "0010_call_party_nullable")}
    _migrate("0009_room_provider_ref_index")
    assert _party_columns() == foreign_keys


def _party_columns():
    """Per party column: its name, NOT NULL, whether it has a foreign key."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT a.attname, a.attnotnull, EXISTS (SELECT 1 FROM pg_constraint k "
            "WHERE k.conrelid = a.attrelid AND k.contype = 'f' "
            "AND k.convalidated AND a.attnum = ANY (k.conkey)) "
            "FROM pg_attribute a WHERE a.attrelid = 'video_call'::regclass "
            "AND a.attname IN ('caller_id', 'callee_id') ORDER BY 1"
        )
        return cursor.fetchall()
