# CONFIG.MD — stapel-video

Config registry for **stapel-video** (`static-scaffold-and-config.md` §2). One
row per configuration key the module reads, its **source** (`env` = the process
environment / the `STAPEL_VIDEO` settings dict; `vault` = a credential that
belongs in the `stapel_core.secrets` provider seam), what it is for, whether it
is required, and its default.

Every key is read through `video_settings` (`stapel_video.conf.AppSettings`,
namespace `STAPEL_VIDEO`). Resolution order per key: `settings.STAPEL_VIDEO`
dict → a flat Django setting of the same name → environment variable → the
default below. `VIDEO_PROVIDER`, `DEFAULT_ACCESS_LEVEL` and
`DEFAULT_ADMIT_REQUIRED`, `MEDIA_BOUNDARY` — and, since 0.11.0, `CALL_RING_TIMEOUT_SECONDS`,
`CALL_MAX_DURATION_SECONDS`, `CALL_RECONNECT_GRACE_SECONDS`,
`CALL_NOTIFY_ON_RING`, `CALL_NOTIFY_WHEN_LIVE` and `CALL_AUTHORIZER` — are
CTO-facing config axes (capability-config.md §16); the `LIVEKIT_*` / `EGRESS_*`
credentials are tuning knobs for the default provider.

## stapel-video

| Key | Source | Purpose | Required | Default |
|-----|--------|---------|----------|---------|
| VIDEO_PROVIDER | env | axis: dotted path to a VideoProvider — which vendor carries the calls (SDK imported lazily). | no | stapel_video.providers.livekit.LiveKitProvider |
| SCOPE_PROVIDER | env | dotted path to a ScopeProvider (scope membership for the scope_trusted auto-admit). `is_member` admits only with a literal `True` and `resolve` must return a string; both must be plain (not async) methods (`stapel_video.E013`). | no | stapel_video.scope.DefaultScopeProvider |
| LIVE_ROOMS_PROVIDER | env | dotted path to a LiveRoomsProvider — "which calls is this user in right now" for the profile.changed rename. Default reads this module's own tables; a host running its own rooms MUST point this at its adapter (system check stapel_video.E008 refuses to boot otherwise). | no | stapel_video.live_rooms.DefaultLiveRoomsProvider |
| DEFAULT_ACCESS_LEVEL | env | axis: default room access — public \| scope_trusted \| restricted. | no | restricted |
| DEFAULT_ADMIT_REQUIRED | env | axis: whether a fresh room starts with the lobby on. | no | true |
| MEDIA_BOUNDARY | env | axis: what refuses a person who was removed (`services.remove_participant`), or whose call ended, and still holds a valid media token (the media server accepts it until it expires). `proxy`: the reverse proxy asks `GET /video/api/v1/media/admission` before each connection, and the media server's signalling port must not be reachable around it. `webhook`: they are removed after the join is reported. With either, a host with its own rooms sets MEDIA_ADMISSION_RESOLVER first (`stapel_video.W012`). `accepted_none`: nothing does, on purpose. Empty: undeclared, `stapel_video.W011`. Any other value is `stapel_video.E012`. | no | (empty) |
| MEDIA_ADMISSION_RESOLVER | env | dotted path to `(grant: MediaGrant) -> bool \| None` — may this token's holder connect now. `True` lets in, `False` refuses, anything else or an exception is "no verdict" (503). Must be a plain (not async) function (`stapel_video.E013`). The default reads this module's own calls and rooms. | no | stapel_video.admission.admitted_by_rows |
| WEBHOOK_SILENCE_MINUTES | env | how long a handed-out media token may go without any accepted webhook from the media server before that is reported: `video_webhooks` on `/api/health/`, the call sweep's log and the exit code of `video_webhook_status`. A warning, an error with `MEDIA_BOUNDARY=webhook`. `0` = never. | no | 10 |
| LIVEKIT_URL | env | LiveKit server URL **this process** reaches the media server on (twirp admin calls). On a host-networked deployment this is not an address a browser can resolve — see LIVEKIT_CLIENT_URL. | no | (empty) |
| LIVEKIT_CLIENT_URL | env | LiveKit signalling URL handed to the **browser**, resolved per REQUEST (0.11.2) in three forms: an absolute URL (`wss://example.com/rtc`), a path (`/rtc` = the requesting host, `wss`/`ws` by request security), or a `{host: url}` mapping with a `default` (settings only — an env var is a string). One image serving two brand hosts had one global value and sent the second brand's browsers across its own cookie/CSP/TLS boundary. Empty falls back to LIVEKIT_URL; `stapel_video.W007` warns about that fallback, a mapping with no `default`, and a mapped value no browser can open. | no | (empty) |
| LIVEKIT_API_KEY | vault | LiveKit API key (default provider). | no | (empty) |
| LIVEKIT_API_SECRET | vault | LiveKit API secret (default provider). | no | (empty) |
| JOIN_TOKEN_TTL_SECONDS | env | join-token time-to-live (seconds). | no | 3600 |
| RTC_STUN_SERVERS | env | STUN URLs added to `ice_servers` on every media grant, e.g. `["stun:stun.example.com:3478"]` (env: space/comma-separated). Empty by default — no third-party host is a default; `stapel_video.W008` warns when STUN and TURN are both empty outside DEBUG / a prototype posture. | no | (empty) |
| RTC_TURN_SERVERS | env | TURN URLs (`turn:` / `turns:`) added to `ice_servers` with a per-grant time-limited credential. Served only with RTC_TURN_SECRET. | no | (empty) |
| RTC_TURN_SECRET | vault | shared auth secret of the TURN server (coturn `use-auth-secret`); credentials are derived from it per grant, the secret is never sent. | no | (empty) |
| RTC_TURN_CREDENTIAL_TTL_SECONDS | env | lifetime of one TURN credential (seconds). | no | 7200 |
| EGRESS_S3_ENDPOINT | env | recording-egress object-store endpoint (egress seam, off by default). | no | (empty) |
| EGRESS_S3_BUCKET | env | recording-egress bucket. | no | (empty) |
| EGRESS_S3_ACCESS_KEY | vault | recording-egress access key. | no | (empty) |
| EGRESS_S3_SECRET_KEY | vault | recording-egress secret key. | no | (empty) |
| CALL_RING_TIMEOUT_SECONDS | env | axis: how long a 1:1 call rings before it becomes a missed call. Visible to both parties — the caller's screen counts down against this exact deadline (`expires_at`). | no | 45 |
| CALL_TOKEN_TTL_SECONDS | env | TTL of a call's media token. A ceiling on RECONNECTING, not on the credential: the token is presented again on every full reconnect and nothing re-mints it, so a short value produces calls that connect, run and cannot come back from a tunnel. `POST /calls/{id}/token` re-mints. | no | 3600 |
| CALL_SWEEP_INTERVAL_SECONDS | env | cadence of the call reconciler (`video-call-sweep` / `video_sweep_calls`). Bounds how long a caller stares at a ring that is already over. Also closes a call whose departure was ignored because the media server's clock runs behind this service's; keep the two in sync (NTP). | no | 10 |
| CALL_MAX_DURATION_SECONDS | env | axis: hard stop on an accepted call, for the one nobody hangs up. The media server's idle timeout never fires for it — the room is not empty. | no | 7200 |
| CALL_CONNECT_GRACE_SECONDS | env | how long after `accept` the reconciler leaves a call alone. Too low and calls hang up by themselves (the room is still empty while both browsers dial); too high and a genuinely dead call is metered for that long. | no | 30 |
| CALL_RECONNECT_GRACE_SECONDS | env | axis: how long an answered call survives one party's connection dropping. `0` ends the call on the departure itself and deletes its media room, so the other party is disconnected at once (`stapel_video.I002`). Above 0, a room still short of two when the window has passed ends the call as of the departure. Recommended for mobile clients: `20` (longer than a page reload or a network handover). The price: the other party sees a frozen peer, and both read as busy to a third caller, for up to the window plus one CALL_SWEEP_INTERVAL_SECONDS. Needs the call sweeper scheduled more often than the window (`stapel_video.W009`). A hangup never waits. | no | 0 |
| CALL_ROOM_EMPTY_TIMEOUT_SECONDS | env | `empty_timeout` the provider is given for a call room. | no | 60 |
| CALL_AUTHORIZER | env | axis + seam: dotted path to `(request, *, caller, callee_id, thread_key) -> bool` — who may make whose phone ring. Default requires both parties to be participants of the call's thread; fail-closed on every uncertainty. A user id is not a phone number. Must be a plain (not async) function; only a literal `True` allows the call, and `stapel_video.E013` rejects an async function or a class at boot. | no | stapel_video.calls.authorize.thread_participants |
| CALL_PARTICIPANTS_FUNCTION | env | comm Function NAME the default authorizer asks for conversation membership. Empty makes the default authorizer refuse every call rather than allow them. | no | chat.conversation_participants |
| CALL_THREAD_MESSAGE_FUNCTION | env | comm Function NAME a finished call writes its system line through (`video.call.ended:<seconds>` / `.missed` / `.declined`). Empty turns the line off. | no | chat.post_system_message |
| CALL_NOTIFY_ON_RING | env | axis: whether a ring also requests a push notification (`call.incoming`). A missed call is notified either way. Since 0.11.1 the ring push is suppressed for a callee the fleet says is already watching (`CALL_PRESENCE_FUNCTION`), unless CALL_NOTIFY_WHEN_LIVE is on. | no | true |
| CALL_NOTIFY_WHEN_LIVE | env | axis: whether the ring push also goes to a callee with a live realtime session. Off, one open browser keeps that person's phone silent; on, every ring is pushed and CALL_PRESENCE_FUNCTION is not asked. | no | false |
| CALL_INCOMING_URL | env | where the ring push leads, sent as the `push_url` and `url` variables: a format string over `{call_id}`, `{caller_id}`, `{thread_key}`, `{media}` (percent-encoded), or, from settings only, a callable `(call) -> str`. A host with a call screen sets its route, e.g. `/calls/{call_id}`. Empty sends no link; set, it outranks the `link` declared on the notification type. | no | (empty) |
| CALL_PRESENCE_FUNCTION | env | comm Function NAME asked "is this person watching right now" before the ring push while CALL_NOTIFY_WHEN_LIVE is off, so a browser already showing the overlay does not also buzz the phone in the same hand. Provided by stapel-realtime 0.2.0. Unreachable, erroring, or empty means the push goes out unconditionally — an unheard call costs more than a redundant banner. | no | realtime.is_live |
| CALL_USER_LOOKUP_FUNCTION | env | comm Function NAME asked "does the issuer know this user id" when the callee has **no local row yet** — the first-contact race (Д320 class): the first call to a seconds-old account answered `invalid_callee` because the `user.created` projection had not landed. The answer is applied with `get_or_create_user_from_jwt`, the same writer the JWT middleware and the projection use, so tombstones and deactivation still refuse. Empty, unreachable, erroring or unknown = refuse. | no | auth.user_projection |
| WEBHOOK_HANDLERS | env | merge registry over `webhooks.BUILTIN_WEBHOOK_HANDLERS`: `{provider event type: dotted path \| None to remove}`. Never read from the environment — a stray string would be iterated as characters. | no | {} (builtins: egress_ended, egress_updated, participant_joined, participant_left, room_finished) |
| PRESENCE_SWEEP_INTERVAL_SECONDS | env | how often the reconciler compares open presence spans against the media server's roster. Also the worst-case over-count of a lost `participant_left`. | no | 60 |
| PRESENCE_SPAN_RETENTION_DAYS | env | age at which `video_purge_spans` deletes a ParticipantSpan. `None` = keep forever (stated, not drifted into). | no | 400 |
| PRESENCE_PURGE_SCHEDULE | env | crontab kwargs for the retention purge in `get_video_beat_schedule()`. Never read from the environment (a string is not a schedule). | no | {"hour": 4, "minute": 10} |
| USAGE_MANDATE | env | capability a caller must hold **in the scope they ask about** to read `GET /video/api/v1/scopes/{scope_key}/usage/`, resolved through the workspaces access registry (`workspaces.check_capability`). The host registers it on the roles it means to grant it to, next to its own `members.invite`. | no | video.usage.read |
| USAGE_AUTHORIZER | env | dotted path to `(request, scope_key) -> bool`, consulted INSTEAD of the registry in a deployment that cannot ask about mandates at all (no `stapel_workspaces`, no routed seam). The default is staff-only: "nothing here knows who owns this partition" degrades to the operator, not to everyone. Must be a plain (not async) function; only a literal `True` opens the read. System checks `stapel_video.E011` (broken path) and `stapel_video.E013` (async function or class) refuse to boot. | no | stapel_video.usage.staff_only_authorizer |
| USAGE_THROTTLE | env | DRF rate for the `video-scope-usage` throttle scope, read from this namespace — a library does not own the project's `DEFAULT_THROTTLE_RATES`. `None` disables throttling. | no | 60/min |
