## What this is

- **Rooms** with human-shareable join codes (`abc-defg-hij`).
- **Admission model** — `public` (anyone with the code joins), `scope_trusted`
  (members of the room's scope join instantly, others wait), `restricted`
  (everyone but the host waits in a lobby).
- **Realtime lobby** on the fleet substrate
  ([stapel-realtime](https://github.com/usestapel/stapel-realtime)) — one
  ephemeral stream `video:lobby:<join_code>` carrying `lobby.waiting` /
  `lobby.admitted` / `lobby.denied` on the v1 wire envelope, gated on room
  membership. A browser opens it with its JWT cookie (no header a browser
  cannot send), behind the origin guard that ambient credential requires.
- **Host controls** — admit / deny waiting guests.
- **Provider seam** — one `VideoProvider` ABC (mint join token, create room,
  start/stop recording egress, verify webhook). Swap vendors without forking.
- **Recording** is a *seam*, not a pipeline: `start`/`stop_egress` proxy the
  provider and a `video.egress_ended` comm event carries the storage key to
  [stapel-recordings](https://github.com/usestapel/stapel-recordings) — by
  event, never by import.
- **Presence metering** — per-connection spans fed by the media server's own
  join/leave webhooks (the only departure signal that survives a closed
  laptop), reconciled by a sweeper so a lost webhook cannot bill forever, and
  read back as unioned presence time and a co-presence matrix. Raw seconds, no
  threshold: this instance meters, whatever prices it decides what counts.
- **Per-tenant usage** — spans carry an opaque `scope_key` set on the join
  grant, so "who in THIS workspace talked how much, per month" is a read this
  library answers, gated on the caller's mandate in that very scope. A foreign
  key answers 404, never 403.

Alpha. See [MODULE.md](https://github.com/usestapel/stapel-video/blob/main/MODULE.md) for the agent-facing map of seams.

## Quick start

```bash
pip install stapel-video            # core library
pip install 'stapel-video[livekit]' # + the default LiveKit backend
pip install 'stapel-video[realtime]'# + serving the lobby socket
```

```python
# urls.py
path("video/", include("stapel_video.urls"))

# settings.py — deliver the lobby signals, and say which pages may open a socket
INSTALLED_APPS = [..., "stapel_realtime", "stapel_video"]
STAPEL_COMM = {"SIGNAL_TRANSPORT": "channels"}
STAPEL_REALTIME = {"ALLOWED_ORIGINS": ["https://app.example.com"]}

# asgi.py (realtime lobby) — routes discovered from INSTALLED_APPS
from django.core.asgi import get_asgi_application
from stapel_realtime.asgi import build_websocket_application

application = build_websocket_application(
    http_application=get_asgi_application()
)
```

## API

| Method | Path | What |
|---|---|---|
| POST | `/video/api/rooms` | Create a room (creator auto-admitted host, with a token) |
| GET | `/video/api/rooms/{join_code}` | Room info |
| POST | `/video/api/rooms/{join_code}/join` | Join → admitted / waiting / denied |
| GET | `/video/api/rooms/{join_code}/participants` | Participants (anchor-paginated) |
| POST | `/video/api/rooms/{join_code}/lobby/admit` | Admit a waiting guest (host-only) |
| POST | `/video/api/rooms/{join_code}/lobby/deny` | Deny a waiting guest (host-only) |
| GET | `/video/api/v1/scopes/{scope_key}/usage/` | One tenant's per-month, per-person call time (`?months=`/`?month=`, `?tz=`) — mandate-gated in that scope |
| POST | `/video/api/webhook` | Provider webhook ingress (signed, unauthenticated) |
| WS | `ws/video/lobby/{join_code}` | The room's lobby stream — `lobby.waiting` / `lobby.admitted` / `lobby.denied`, read-only (see MODULE.md § Live lobby) |

## Configuration (`STAPEL_VIDEO`)

| Key | Default | What |
|---|---|---|
| `VIDEO_PROVIDER` | `…livekit.LiveKitProvider` | Video backend (dotted path) |
| `SCOPE_PROVIDER` | `…scope.DefaultScopeProvider` | scope_key resolution + membership |
| `DEFAULT_ACCESS_LEVEL` | `restricted` | Access level for a room created without one |
| `DEFAULT_ADMIT_REQUIRED` | `True` | Whether new rooms start with the lobby on |
| `MEDIA_BOUNDARY` | `""` | What refuses a removed person who still holds a media token: `proxy`, `webhook` or `accepted_none` |
| `LIVEKIT_URL` / `LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET` | `""` | Default-provider credentials |
| `WEBHOOK_HANDLERS` | `{}` | Provider-event → handler, merged over the builtins |
| `PRESENCE_SWEEP_INTERVAL_SECONDS` | `60` | How often open presence spans are reconciled |
| `PRESENCE_SPAN_RETENTION_DAYS` | `400` | When a span is purged (`None` = never) |
| `USAGE_MANDATE` | `video.usage.read` | Capability a caller must hold **in the scope** to read its usage |
| `USAGE_AUTHORIZER` | `…usage.staff_only_authorizer` | Fallback gate where there are no workspaces to ask |
| `USAGE_THROTTLE` | `60/min` | Rate for the `video-scope-usage` throttle scope |

`VIDEO_PROVIDER`, `DEFAULT_ACCESS_LEVEL`, `DEFAULT_ADMIT_REQUIRED`,
`MEDIA_BOUNDARY` and the call settings are CTO-facing config axes, surfaced in
`docs/capabilities.json`.

## Presence metering

Turn the provider's webhooks on (they point at `POST /video/api/webhook`), and
schedule the two jobs — a meter without the sweeper measures an upper bound,
not a duration:

```python
from stapel_video.tasks import get_video_beat_schedule

CELERY_BEAT_SCHEDULE = {**get_video_beat_schedule(), ...}
```

Celery is optional: `manage.py video_sweep_presence` and `manage.py
video_purge_spans` are the cron form. Then read the numbers by comm Function:

```python
from stapel_core.comm import call

call("video.presence.aggregate", {"user_id": uid, "period": "2026-08"})
# {"presence_seconds": 5400, "rooms_count": 3, ...} — unioned, so a laptop
# and a phone are one person present, not two.

call("video.presence.pairs_export", {"period": "2026-08", "limit": 500})
# {"rows": [{"room_key", "user_a", "user_b", "co_presence_seconds"}, ...],
#  "cursor": ..., "total": None} — raw overlaps; the "counts as a real
#  conversation" threshold belongs to whoever asks, not to the meter.
```

## Per-tenant usage

Pass the partition on the grant and the provider echoes it back onto every
span it reports:

```python
provider.mint_join_token(room_ref, user.pk, name, scope_key=str(workspace_id))
```

Spans recorded before you did that are the host's to place — only you know
which tenant a `room_key` belonged to:

```bash
manage.py video_backfill_scope --resolver myapp.reporting.scope_for_room
```

Then read a workspace's own numbers, over the bus or over HTTP:

```python
call("video.presence.usage_rollup_by_month",
     {"scope_key": str(workspace_id), "months": 6, "tz": "Europe/Berlin"})
# {"months": [{"month": "2026-08", "users": [{"user_id", "presence_seconds",
#  "rooms", "connections", ...}]}]} — newest month first, buckets cut at LOCAL
#  midnight, so a DST month is genuinely an hour short.
```

`GET /video/api/v1/scopes/{scope_key}/usage/?months=6&tz=Europe/Berlin` is the
same answer for a workspace-administration screen. It is not staff-gated: the
caller must hold `STAPEL_VIDEO["USAGE_MANDATE"]` (default `video.usage.read`)
**in the workspace they are asking about**, resolved through the workspaces
access registry — register it on the roles you mean to grant it to. Asking
about somebody else's workspace answers 404, identically to a workspace that
does not exist: a 403 would confirm the id is real. Without workspaces in the
picture, `USAGE_AUTHORIZER` decides (staff-only unless you replace it).

Rows carry user **ids**. This library never learns anybody's name; the host
resolves it from the roster it already has.
