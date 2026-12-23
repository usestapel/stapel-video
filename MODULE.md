# stapel-video — MODULE.md

> Agent-facing map of this module: what it provides, where to extend it without
> forking, and what not to do. Kept in the same PR as any change to a seam. See
> also README.md and CHANGELOG.md.

## What this module provides

- **Room / RoomParticipant** — the generic video-call core. `Room` carries a
  human `join_code` (`abc-defg-hij`), an opaque `scope_key`
  (workspace/org/tenant — the library is scope-agnostic, **no FK to
  Organization/Workspace**), an `access_level`
  (`public`/`scope_trusted`/`restricted`), an `admit_required` lobby switch, a
  `created_by`, and an opaque `provider_room_ref` (the media room on the
  provider). `RoomParticipant` holds an admission `status`
  (`waiting`/`admitted`/`denied`/`left`) and a `role` (`host`/`guest`).
- **Admission model** — `join` resolves the access level: `public` = auto-admit;
  `scope_trusted` = auto-admit members of the scope (via the `SCOPE_PROVIDER`
  seam), others lobby; `restricted` = only the host auto-admits, everyone else
  lobbies. A `denied` guest is sticky (re-join stays denied); a `left` guest asks
  again, unless another connection of theirs is still in the room. A host who drops the lobby (`admit_required=False`) lets
  anyone in.
- **Realtime lobby, on the fleet substrate (0.9.0)** — one ephemeral Signal
  stream, `video:lobby:<join_code>`, carrying `lobby.waiting` /
  `lobby.admitted` / `lobby.denied` on the **v1 wire envelope**. A guest
  watches it for the host's verdict, a host for arrivals. The socket is
  `stapel_realtime.EphemeralStreamConsumer` — one auth stack, one close-code
  table, one envelope for the whole fleet — and this module supplies only the
  stream key, the membership gate and the token redaction. See § Live lobby
  for the wire contract. Serving it is the `[realtime]` extra; emitting is
  free and HTTP-only hosts read the lobby over REST.
- **Recording egress — a SEAM, not a pipeline.** `start_egress`/`stop_egress`
  proxy the provider; the webhook path emits `video.egress_ended` (with the
  storage key) for stapel-recordings to finalize. This library ships no
  recording pipeline and **imports no recordings model** — integration is the
  comm event only.
- **Presence metering — `ParticipantSpan`.** One connection's stay in one room,
  `[joined_at, left_at)`, keyed on an opaque `room_key`, a `user_id` string
  (no FK) and the `connection_id` half of the provider identity. Fed by the
  media server's own `participant_joined` / `participant_left` webhooks —
  the only departure signal that survives a closed laptop — reconciled by a
  **sweeper** so a lost webhook costs one sweep interval instead of an
  unbounded span, and read back through five comm Functions as unioned
  presence time, a co-presence matrix and a per-tenant usage table.
  Append-only: a closed span is never reopened or restated, so a product's
  grace-window policy cannot silently rewrite a billing period. Nothing here
  prices anything.
- **The scope dimension (0.7.0).** A span also carries an opaque
  `scope_key` — the partition a report groups by (for a workspace product, the
  workspace id), set on the **join grant** and echoed back by the provider on
  every event it reports. NULL, never `""`. It is what makes "who in THIS
  workspace talked how much, per month" a question this library answers,
  instead of a join a host writes beside the meter with its own copy of the
  union arithmetic.
- **1:1 calls (0.11.0) — `Call`, a second lifecycle in the same module.** One
  person rings one other person: `Call {thread_key, caller, callee, room_name,
  scope_key, media, state, end_reason, started_at, answered_at, ended_at}`,
  with `ringing → accepted → ended` and the terminal `declined` / `missed` /
  `failed`. **It writes no `Room` row**, deliberately: a `Room` is entered with
  a join code — a shareable secret that admits its holder — and policed by a
  lobby, and a call has neither a third seat nor anything to share. The
  provider room is `call-<id>`, capped at two by the media server
  (`ensure_call_room`) as well as by an explicit grant (`mint_call_token`).
  Duration is derived (`ended_at - answered_at`), never stored: a call has
  several independent witnesses of its end and none of them may restate it.
  Metering comes free — `call-<id>` is an ordinary `room_key`, so every
  existing rollup covers calls with no new code.
- **Ringing (0.11.0) — `video:user:<user_id>`.** A second ephemeral Signal
  stream, this one addressed to a PERSON rather than a room, carrying
  `call.incoming` / `call.accepted` / `call.declined` / `call.ended`. Mounted
  at `ws/video/inbox` with **no id in the path**: the key is built from the
  authenticated scope, so the consumer cannot name somebody else's ring and
  there is no comparison for a future edit to drop. No credential ever rides
  these frames — the callee's token comes back from `POST /calls/{id}/accept`.
  The full contract (states, repeats, glare, the reconnect window, payloads) is
  § 4b-1.
  A push (`call.incoming` / `call.missed`, through
  `stapel_core.notifications.request_notification`) is the other half: the
  socket reaches a browser that is open, a push reaches a phone in a pocket.
- **API** — room create/info/join, participants (anchor-paginated), lobby
  admit/deny (host-only), the call surface (`POST /calls`, `GET
  /calls/active`, `GET /calls/{id}`, `accept` / `decline` / `hangup` /
  `token`), one tenant's per-month usage
  (`GET /video/api/v1/scopes/{scope_key}/usage/`, mandate-gated in that very
  scope), the media admission check a reverse proxy asks
  (`GET /video/api/v1/media/admission`, § 4h), and a signed provider webhook
  ingress. DTO/serializer seams +
  OpenAPI (drf-spectacular).
- **comm surface** — calls `chat.conversation_participants` (call gate) and
  `chat.post_system_message` (thread line) BY NAME through configurable seams,
  and `stapel_core.notifications.request_notification` for the ring/missed
  push; emits `video.egress_ended`, `video.participant.joined`
  and `video.participant.left`; provides `video.presence.aggregate`,
  `video.presence.spans_export`, `video.presence.pairs_export`,
  `video.presence.usage_rollup` and `video.presence.usage_rollup_by_month`;
  consumes
  `user.deleted` (GDPR), `user.merged` (a guest account absorbed into an
  existing one — rooms, admissions, calls and the meter follow the survivor) and
  `profile.changed` (pushes a renamed person's new
  name onto the connections they already hold — the name is a claim frozen
  inside the join token, so a rename otherwise reaches a live call only on
  reconnect).

## Extension points (fork-free)

### 1. Video backend — `VIDEO_PROVIDER` (dotted path, replace)

A `VideoProvider` (ABC, `providers/base.py`) is the one seam a video vendor
plugs into: `create_room` / `mint_join_token` (mandatory core), the
live-connection pair `rename_participant` / `remove_participant`, the room
metadata pair `get_room_metadata` / `update_room_metadata`, the health probe
`probe_reachable`, `list_participants` (the live roster the presence sweeper
reconciles against), and `start_room_egress` / `stop_room_egress` /
`parse_webhook` (recording). Everything but the core defaults to
`NotImplementedError`, so a token-only backend stays valid.

`parse_webhook` returns the **whole** normalized event — `event`, `event_id`,
`event_ts`, `room`, `participant` (with the identity decomposed into
`user_id` + `connection_id` by the provider that invented the convention),
plus the original four egress keys. Before 0.6.0 it returned only those four,
which is why `participant_joined` / `participant_left` / `room_finished`
arrived at the URL, passed the signature check and were dropped: the media
server was telling us who was in the call and the normalizer was throwing it
away. Timestamps are the provider's server clock, never our receipt time.

The optional half is not decoration: every one of those methods addresses a
LIVE connection or the running media room, and only the provider can, because
it invented the identity convention in `mint_join_token`. A capability missing
from this contract is a capability the product reaches the vendor SDK for
directly — which is how a provider layer gets forked. Direct `livekit` imports
outside `stapel_video` are a fleet lint error (SWAP004, `stapel-swap-lint`),
so a new vendor call lands here and every consumer gets it.

The default is
`LiveKitProvider` behind the `[livekit]` extra — its SDK is imported *lazily*
inside each method, so the default dotted path resolves on a plain install and
only calling a method without the extra raises. Resolve with
`stapel_video.providers.get_video_provider()`. Also a CTO-facing **config axis**
(which vendor carries the calls).

### 2. scope_key + membership — `SCOPE_PROVIDER` (dotted path, replace)

A `ScopeProvider` (`resolve(request) -> scope_key`, `filter(qs, request)`,
`is_member(request, scope_key) -> bool`) resolves the opaque scope and answers
the one question `scope_trusted` needs — *is this user a trusted member?*
A True there skips the lobby and mints a live media token, so the shipped
`DefaultScopeProvider` no longer answers it with `is_authenticated`: it
answers with the third principal state (`stapel_core.django.scope`), and an
account holding no mandate in any workspace waits in the lobby like any other
stranger. Where nothing can answer that question at all, the permissive
single-tenant behaviour stands. A lookup that cannot be answered raises 503 —
a token is not the thing to hand out while the question is open.

Guarded by system checks `E003`/`E004` (importable, correctly typed) and
`E009`/`W002` — running the shipped single-scope provider is an ERROR where
this deployment has workspaces, a warning where it is genuinely standalone. A
host returns e.g. the active `workspace_id` (as a string) and real membership.

**Only a literal `True` authorizes.** `is_member`, `CALL_AUTHORIZER` (§ 4b) and
`USAGE_AUTHORIZER` (§ 7) are called through `stapel_video.strict.allows`: any
other return value (`None`, `1`, a model row, a coroutine) and any exception is
a refusal, logged with the setting's name. An exception from `is_member` is 503
instead, so that a join leaves no row behind. A DRF `APIException` passes through,
so a host that could not find out can answer 503. They must be plain functions,
not `async def`; `stapel_video.E013` rejects async functions, classes and
generators at boot. `resolve` must return a string (`""` for no scope); anything
else is 503 and nothing is created, except that `None` means "no scope" when
placing a call.

### 3. Live rooms — `LIVE_ROOMS_PROVIDER` (dotted path, replace)

A `LiveRoomsProvider` (`live_rooms.py`) answers the single question the
`profile.changed` subscriber needs: **`live_rooms_for_user(user_id) -> list of
provider_room_ref`**. One method, deliberately — a second one turns the seam
into a shadow repository over Room/Participant, a fourth abstraction every
host has to implement in full to get one subscriber working. A second
subscriber earns a second method when it exists.

The default reads this module's own tables (admitted, not-left participants),
which is right for a host that mounts this module's URL surface — its join
endpoint is what writes those rows. A host that adopted `VIDEO_PROVIDER` and
kept its own Room model writes a ~20-line adapter and points the path at it.

**That default is guarded, not documented.** A deployment where `stapel_video`
is installed, the seam is at its default, and this module's URLs are not
mounted has nothing that can ever write what the default reads: the subscriber
answers "no live rooms" forever and a rename silently never reaches a call.
Empty-because-unconfigured is indistinguishable from empty-because-nobody-is-
on-a-call, so it is closed as a measurement — `stapel_video.E008`, a hard
system-check error naming both remedies. A correctly adapted host passes
without knowing it exists.

### 4. Recording hook — `video.egress_ended` (comm emit)

When a room recording finishes, the webhook path emits `video.egress_ended`
(`{egress_id, status, storage_key}`); stapel-recordings (or any subscriber)
finalizes the upload the egress wrote. **This module creates no recording
resource itself.** Schema: `schemas/emits/video.egress_ended.json`.

### 4b. Who may ring whom — `CALL_AUTHORIZER` (dotted path, replace)

`(request, *, caller, callee_id, thread_key) -> bool`. The default,
`stapel_video.calls.authorize.thread_participants`, requires both parties to
be participants of the conversation the call hangs off, read through the comm
Function named by `CALL_PARTICIPANTS_FUNCTION` (`chat.conversation_participants`
by default — a NAME, never an import).

**Why it is not optional.** A user id is not a phone number. Without this rule
the id on a public listing page is a ringer, and the first thing that happens
is somebody scripting it. So the seam is **fail-closed** in the substrate's
sense (`stapel_realtime.authorize.deny`): an empty `thread_key`, an
unregistered function, an unreachable peer and a malformed answer are all
refusals. That matters most in the failure nobody would notice — a bus outage
would otherwise turn the gate off for everybody at once, with nothing looking
wrong.

A host callable must answer a literal `True` to allow the call (§ 2).

A deployment with no conversation layer points this at its own callable, or at
the shipped `stapel_video.calls.authorize.allow_any` — which exists so that
"anybody may ring anybody" is a line somebody signed rather than a default
nobody chose.

### 4b-1. The call state machine and its rules

| From | To | By | `end_reason` |
|---|---|---|---|
| — | `ringing` | `POST /calls` | |
| `ringing` | `accepted` | callee, `accept` | |
| `ringing` | `declined` | callee, `decline` | `declined` |
| `ringing` | `missed` | the ring deadline | `ring_timeout` |
| `ringing` | `ended` | a simultaneous call that stands | `glare` |
| `ringing` | `failed` | the provider refusing the room or grant | `provider_error` |
| `accepted` | `failed` | the same, on a `POST /calls` attempt that began while the call rang and had not set `rung_at`: the callee answered meanwhile. Both get `call.ended`, that request 503 | `provider_error` |
| `ringing`, `accepted` | `ended` | either party, `hangup` | `hangup` |
| `ringing`, `accepted` | `ended` | the media server closing the room | `room_finished` |
| `accepted` | `ended` | a departure (one that outlasts the reconnect window, if set) | `remote_left` |
| `accepted` | `ended` | the sweeper: no room, or a party missing | `reconciled` |
| `accepted` | `ended` | the sweeper, `CALL_MAX_DURATION_SECONDS` | `max_duration` |

**Who may hold a token.** The caller from `POST /calls` on. The callee from
`accept` on: `POST /calls/{id}/token` answers a ringing callee 409
`error.409.video_call_not_accepted`, because a token opens the media room.

**Repeats are answered, not refused.** A repeat of a finished step sends no
second frame, push or thread line; the one exception is a ring that was not
recorded as sent (below).

| Request | Repeated |
|---|---|
| `accept` | 200 with a fresh token if it carries the same `client_session_id` as the accept that answered. Any other: 409 `video_call_state` |
| `decline`, `hangup` | 200 with the row, for any call that is over. `decline` of an accepted call: 409 |
| `POST /calls` with a `client_call_id` | 201 with the first call. A live one has a fresh token, and is rung if the first attempt never got that far; a finished one has `token: ""`, `url: ""`. After a 503 the same key places the call anew. A key that lost a glare: 409 busy. Another callee, thread or media under the key: 409 `video_call_key_reused`. At most 64 characters, unique per caller |

**A retry-safe accept requires a session id from the client.** Two accepts
without one may be two devices, and only one may join. A client that sends none
and loses the response recovers by reading the call (`GET /calls/active`) and
posting to `/calls/{id}/token`, which serves the callee of an accepted call.

**The call stays on the device that answered.** When `accept` named a session,
`/calls/{id}/token` answers a callee who names a different one 409
`video_call_other_session`. The call is still on (an ended one is
`video_call_state`). The same session, or none, gets a token; so does any session
when `accept` named none. The caller's side is the same, by the session `POST
/calls` named; a repeat of it with the same `client_call_id` and another session
moves the caller's side there. Limit: a caller that named no session is not held
to one. A client therefore stores its session id per install or tab. One that lost
it, for example in a restart, recovers by asking again without a
`client_session_id`.

**The session id is unique per tab and per device.** Keep it across a reload of
the same tab, and never share it between the tabs of one browser (not in
`localStorage` or a cookie). Two tabs with one id can both accept, since the
second looks like a repeat of the first, and the second then evicts the first
from the media room, whose connection identity is built from the id.

**A key is spent by a call that rang.** The ring is the frame, then the question
to presence, then the push, then `rung_at`; no lock is held meanwhile. Until
`rung_at` is written a repeat runs the ring steps again, so an attempt that died
at any of them is rung by the repeat. That can send the ring twice: both frames
carry the same call id and both pushes carry it as `dedup_key`, so the double
collapses at the receiver. Once `rung_at` is written a repeat sends no ring
frame and no push. A repeat rings only while the call still rings and its
deadline has not passed.

The push is deduplicated by the consumer of `notification.requested` on the bus,
which must be stapel-notifications 0.29.0 or later; 0.36.1 is recommended, as the
version that also keeps two notification types of one event apart. That is not a
dependency of this package; `stapel_video.W010` warns where one older than 0.29.0 is
installed alongside, unless no call can be placed because the default
`CALL_AUTHORIZER` has nobody to ask. One case is left: for a callee whose push was
suppressed the frame is the whole ring, and a frame is best effort. If the channel
layer loses it, or a host with `ATOMIC_REQUESTS` dies between its commit and the
send, no repeat rings again and `GET /calls/active` is what shows the call.

**A provider failure** on `POST /calls`, `accept` or `token` is 503
`video_call_provider_unavailable`. On `POST /calls` the call becomes `failed` and
both parties get `call.ended`, since the callee may already see it. On `accept` the grant is minted before the
call is answered, so the call is still ringing, nobody was told, and accepting
again works.

**Glare.** Two creates at the same instant can both pass the busy gate, since
neither sees the other's row. Of two live calls sharing a person the one that
stands is the answered one, else the earlier `started_at`, else the lower id.
The other is closed as `ended` / `glare`, both its parties get `call.ended`, it
leaves no thread line and no missed-call push, and its placer is answered 409
busy (or, if already answered 201, learns it from the frame). Decided after the
insert commits and again on `accept`, with the rows locked in primary-key order.

**A departure, and the reconnect window.** By default `participant_left` ends
an answered call at once, and with the call goes its media room: the other party is
disconnected too (`stapel_video.I002` says so at boot). Only people count, not
recorders, agents or other participants of the media server. A page reload and a network handover send the same
event, so a host can give the party time to return with
`CALL_RECONNECT_GRACE_SECONDS` (20 is recommended for mobile clients: longer
than either, shorter than `CALL_CONNECT_GRACE_SECONDS`). The departure then
opens a window. It closes when both people are in the room again, on
`participant_joined` or at the next sweep; two connections of one person are one
person. Still short when it has passed ends the call with `ended_at` set to the
departure, so the wait is not counted as conversation. Without a sweeper the
next read of the call, or the next attempt to call either party, closes it. No
call is ended on a recorded departure without reading the roster first. For a provider with no `list_participants` the
presence meter's open spans stand in for the roster.

What a window costs: for up to the window plus one
`CALL_SWEEP_INTERVAL_SECONDS` the remaining party sees a frozen peer, and both
parties read as busy to a third caller. For a departure right after `accept`
the wait lasts at least until `CALL_CONNECT_GRACE_SECONDS` have passed.

Never waiting, whatever the setting: `hangup`; `room_finished` (when both have
left, the media server's own empty-room timeout can end the call first); and
either party placing a new call, which ends the abandoned one if the roster is
still short and the new call can be placed.

**The window needs the sweeper**, on a cadence shorter than the window:
`get_video_beat_schedule()`, or `manage.py video_sweep_calls` from cron.
`stapel_video.W009` warns when the window is on and `CELERY_BEAT_SCHEDULE` has no
such entry or a slower one. A host with no beat schedule is not checked, because
its cron is not visible from here.

A departure while the call **rings** never ends it, whatever the setting: the
ring has its own deadline. A `participant_left` or `room_finished` stamped before
the answer and delivered after it is ignored too. The media server's stamps are
whole seconds, so one from the second of the answer counts as after it.

**The media server's clock must be kept in sync with this service's (NTP).** If
it runs N behind, every departure (and `room_finished`) in about the first N
after the answer looks like one from the ring and is ignored. The sweep then
ends the call at its first pass after the departure, though not before
`CALL_CONNECT_GRACE_SECONDS` from the answer (plus the reconnect window, if
set), and the time until then counts as duration. With no sweeper nothing closes
it until a party hangs up or a later event stamped after the answer arrives.
This affects availability (both read as busy) and metering, not access.

**The media room goes with the call.** Every end above deletes the media room
once it is committed and both `call.ended` frames are sent, so whoever is still
connected is disconnected by the media server. Neither the end nor the request that
caused it waits for that: the deletion runs in a thread of its own (3 s timeout, at
most four at once in a process). One that failed or found no thread free leaves
`Call.media_closed_at` NULL, and the call sweep repeats it
(`calls/media_room.py`). One sweep asks for at most 50 rooms and stops after 3
failures or 10 s; a room that failed is left alone for 30 s, growing to 10 min. The
rooms of calls that the sweep ends itself go the same way. A reported join into a finished call's
room deletes it again, at every `MEDIA_BOUNDARY`. A provider without `delete_room`
keeps the old behaviour and says so in the log.

**Frames** on `video:user:<user_id>`:

| Type | To | Payload |
|---|---|---|
| `call.incoming` | callee | `call_id`, `caller_id`, `thread_key`, `media`, `started_at`, `expires_at` |
| `call.accepted` | caller | `call_id`, `answered_at` |
| `call.accepted` | callee, every device | the same + `answered_by_session` |
| `call.declined` | caller | `call_id` |
| `call.declined` | callee, every device | the same + `answered_by_session` |
| `call.ended` | both | `call_id`, `state`, `end_reason`, `duration_seconds` |

`answered_by_session` is the `client_session_id` sent with `accept` / `decline`,
or null. A callee's device with a different session of its own stops ringing.
The caller's frame does not carry it.

**Notifications** (`call.incoming`, `call.missed`, both to the callee).
`call.missed` goes out for every ring that ended unanswered without the callee
refusing it: a timeout, the caller hanging up, the room closing. Variables:
`call_id`, `caller_id`, `caller_name`, `thread_key`, `media`, `expires_at` (the
ring's deadline); `call.incoming` adds `push_url` and `url` when the host set
`CALL_INCOMING_URL`; `call.missed` adds `state` and `end_reason`.

**The host declares both types, with their channels.** stapel-notifications sends an
undeclared type nowhere, and one without `channels` nowhere either; there is no
error on this side, so a missed call simply is not notified. Ready to paste:

```python
STAPEL_NOTIFICATIONS = {
    "CATEGORIES": {
        "calls": {
            "title_key": "notifications.category.calls",
            "default_channels": ["push"],
        },
    },
    "TYPES": {
        "call.incoming": {
            "channels": ["push"], "group": "system", "category": "calls",
            "inbox": False,
        },
        "call.missed": {
            "channels": ["push"], "group": "system", "category": "calls",
        },
    },
}
```

The category gives calls a switch of their own; `group` is a closed list
(`stapel_notifications.E001`) without one for calls. Categories need
stapel-notifications 0.32.0; with an older one leave out `CATEGORIES`, `category` and
`inbox`. Merge the entries into the dicts the host already has. The variables above
are what the copy of the two pushes can use.

**`caller_name` can be empty**, and the copy has to read well then ("Incoming call"
rather than a sentence that starts with the name). What people are called, here, in the lobby's `user_name` and on
the media token, is `get_full_name()` of the host's user model, which is the seam for
another source of names. Where it gives nothing, something with an e-mail address or a
UUID in it, a phone number and nothing else, or the bare user id, the name is `""`. Digits
beside letters are kept ("Unit 20251234 Support"), a number written after a name included. The `display_name` of
`profile.changed` goes through the same rule (`services.presentable_name`) before it is
pushed into a live room. `caller_id` stays in the variables for the client; it is not text.

**Known gap:** a push already delivered cannot be withdrawn, because
stapel-notifications has no cancel, and its push channel forwards a fixed set
of keys, so `call_id` and `expires_at` reach templates and not the device's
`data`. `data.url` does reach it.

### 4c. The thread line — `CALL_THREAD_MESSAGE_FUNCTION` (comm Function name)

A finished call writes one system line into its thread through this Function
(`chat.post_system_message`). The body is a marker with its one argument —
`video.call.ended:188`, `video.call.missed`, `video.call.declined` — not
rendered text. A call that ended before it was answered is `missed`, whoever gave up,
as in the `call.missed` notification; `ended` is always a call that was answered. A rendered string freezes one language and one duration format
into a row that outlives both. Empty turns the line off. Failure is logged and
never raised: by the time it runs the call is over and the `Call` row is the
truth.

**Known gap:** a chat message has no structured-parameter field, so the
duration rides in the body string. The marker keeps its meaning if such a
field ever arrives.

### 4d. The push suppressor — `CALL_PRESENCE_FUNCTION` (comm Function name)

With `CALL_NOTIFY_WHEN_LIVE` off (the default), before the `call.incoming` push
goes out this Function is asked whether the
callee has a live realtime session (`realtime.is_live`, stapel-realtime 0.2.0).
`{"live": true}` skips the push: the person is looking at a browser that is
already drawing the ring overlay, and a banner beside it is the same call
arriving twice. Asked with no `family`, because any open page of the app draws
that overlay.

The answer covers all of a person's devices together, so one open desktop tab
also keeps their phone silent. `CALL_NOTIFY_WHEN_LIVE = True` pushes on every
ring and asks nobody.

It is a Function and not an import for the reason the whole seam exists: only
the process holding the socket knows, and an import would answer from whichever
service happened to ask.

**Fail-OPEN, and deliberately the opposite of 4b.** No such Function, no route
to it, an exception, an answer with no `live` key, or an empty setting all
push. The authorizer refuses on uncertainty because an unauthorized ring is a
stranger reaching a phone; this one pushes on uncertainty because a suppressed
push is a call nobody hears. `call.missed` is never gated — by then the ring
has timed out, which disproves "watching" on its own.

### 4e. First contact — `CALL_USER_LOOKUP_FUNCTION` (comm Function name)

This service holds a *shadow* `users` table. Rows arrive two ways: the JWT
middleware materialises whoever is holding the token, and the identity owner's
`user.created` projection materialises everybody else — asynchronously. The
callee of a call is named by a bare id, so a call placed in the seconds before
that projection lands found no row and answered `400 invalid_callee`. A retry
worked. Measured on the fleet; the Д320 class, where a service refuses a person
its neighbour already knows.

So a local miss asks this Function before refusing, and mirrors the answer on
the spot. The claim set is applied with
`stapel_core.django.jwt.utils.get_or_create_user_from_jwt` — the writer the
middleware and the projection consumer both use — so a mirrored callee passes
the same deletion-tombstone and deactivation gates an authenticated caller
does, and a service in authoritative mode (`JWT_CREATE_USERS_FROM_TOKEN=False`)
mirrors nothing.

**Fail-CLOSED, like 4b.** No name, no route, an exception, an answer with no
id: all refuse. The lookup widens who can be rung by nobody; it only stops a
race being reported as a bad request.

**Upstream ask:** the default name `auth.user_projection` is the shape
stapel-auth's `user_projection` payload already has (`serialize_user_to_jwt_data`
verbatim) but no service publishes it as a Function yet. Until one does, this
seam degrades to exactly the pre-0.11.2 refusal — a deployment points the
setting at whatever its identity owner exposes.

### 4f. Where the browser dials — `LIVEKIT_CLIENT_URL` (per request)

`LIVEKIT_URL` is where *this process* reaches the media server; the `url` field
on every call and token response is where the *browser* does. They are
different addresses on any host-networked deployment, which is what
`stapel_video.W007` has warned about since 0.11.0.

0.11.2 makes the browser-facing half a per-REQUEST answer, because one global
string is wrong the moment one image serves two brand hosts: a page on the
secondary brand was handed the primary brand's socket, across the cookie, CSP
and TLS boundary it was scoped to — and the call minted a valid token, named a
real room, and never connected. Three forms
(`stapel_video.client_url.resolve_client_url`):

| Form | Value | Answer |
|------|-------|--------|
| absolute | `"wss://media.example.com"` | the same for every host (what 0.11.0 had) |
| path | `"/rtc"` | the request's own host, `wss` when the request was secure, `ws` when not |
| mapping | `{"primary.example": "...", "default": "/rtc"}` | per host, with `default` answering an unlisted one |

A mapping value may itself be a path. An unlisted host with no `default` is
answered `""` — silence, never another brand's address, which is the defect
this closes. A mint with no request in hand (a management command) answers the
absolute form and a mapping's `default`, and `""` for a path: there is no host
to build one from.

The seam is `VideoProvider.client_url_for(request)`, whose default delegates to
`client_url()` — an out-of-tree provider written against 0.11.0 keeps working
and keeps answering one address.

### 4g. ICE servers for the browser — `RTC_STUN_SERVERS` / `RTC_TURN_*`

Every media grant (`POST /rooms`, an admitted `POST /rooms/{code}/join`,
`POST /calls`, `/calls/{id}/accept`, `/calls/{id}/token`) carries
`ice_servers`, a list shaped exactly like `RTCIceServer`
(`{urls, username, credential}`), which a client passes to the media SDK's
`rtcConfig.iceServers`. Built by `stapel_video.ice.ice_servers_for(user_id)`:

| Source | Setting | Entry |
|--------|---------|-------|
| STUN | `RTC_STUN_SERVERS = ["stun:stun.example.com:3478"]` | `{urls, username: "", credential: ""}` |
| TURN | `RTC_TURN_SERVERS` + `RTC_TURN_SECRET` | `{urls, username: "<expiry>:<user id>", credential: base64(HMAC-SHA1(secret, username))}` |

Both are empty by default — no third-party host is shipped as a default. TURN
URLs without a secret are not served (a credential-less TURN entry makes the
browser reject the whole list). `stapel_video.W008` warns when the list would
be empty outside DEBUG or a `prototype` posture stage, and when TURN URLs are
set without a secret. It cannot see ICE servers the media server announces in
its own handshake.

### 4h. Media boundary — `MEDIA_BOUNDARY` / `MEDIA_ADMISSION_RESOLVER`

**The gap.** The media server accepts an issued token until it expires. Measured
on self-hosted LiveKit 1.10.0 and 1.13.6: removing a participant or deleting a
room disconnects people and revokes no token, `revoke_token_ts` had no effect,
and joining re-creates a deleted room. So a person who was removed, or whose call
ended, can come back with the token they hold. `MEDIA_BOUNDARY` declares what
stops them:

| Value | What refuses them |
|---|---|
| `""` (default) | nothing; `stapel_video.W011` says so at boot |
| `proxy` | the reverse proxy asks the admission endpoint before every media connection. Also removes a refused join, as `webhook` does |
| `webhook` | they are removed when `participant_joined` is reported. A mitigation: a client that keeps rejoining gets moments of media each time |
| `accepted_none` | nothing, and that is accepted (`stapel_video.I001`) |

Any other value is `stapel_video.E012`.

#### Setting up `proxy`

**The media server's signalling port must not be reachable from outside.** This
comes first: a client that reaches the port directly is never checked, and nothing
in this package can see that. Bind it to loopback or a private network, and check
from a machine outside, with the server's public address and every signalling port
it listens on (7880 is LiveKit's default):

```bash
curl -sS -o /dev/null -w '%{http_code}\n' --max-time 5 http://media.example.com:7880/
```

It has to fail to connect and print `000`. Any HTTP status means the port is open.

**The proxy** asks before every request to the media server's signalling paths. For
nginx, with `http_auth_request_module`:

```nginx
location /rtc {
    # the client's "am I online" probe
    if ($request_method = HEAD) { add_header Access-Control-Allow-Origin "*" always; return 200; }
    limit_except GET { deny all; }        # a token in a form body is not checked
    auth_request /_media_admission;
    proxy_pass http://127.0.0.1:7880;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_read_timeout 3600s;
    access_log off;                       # the query holds the token
    error_log /dev/null crit;             # a failed request is logged with its query
}

location = /_media_admission {
    internal;
    proxy_pass http://backend/video/api/v1/media/admission;
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header Host $host;                    # ALLOWED_HOSTS
    proxy_set_header X-Forwarded-Proto $scheme;     # or a redirect to https answers
    proxy_set_header X-Original-URI $request_uri;
    proxy_set_header X-Original-Authorization $http_authorization;
    proxy_set_header X-Original-Method $request_method;
    proxy_set_header Authorization "";
    error_log /dev/null crit;             # so is a failed subrequest
}
```

The `HEAD` rule must sit on the path of `LIVEKIT_CLIENT_URL` itself, and `location /rtc`
sees the probe only when that path begins with `/rtc`. A bare-host URL
(`wss://media.example.com`) sends the probe to `/`, which needs a location of its own
that passes nothing on (with a path in the URL, name that path instead):

```nginx
location = / {
    if ($request_method = HEAD) { add_header Access-Control-Allow-Origin "*" always; return 200; }
    return 404;
}
```

On a host that serves the page itself at `/`, leave that location to the page: its
answer to `HEAD /` serves the probe. A page on the same origin does not need the
`Access-Control-Allow-Origin` header, and it does no harm there.

`error_log /dev/null crit;` has a cost: for these locations nginx no longer logs
failures to connect to the admission backend or the media server, `limit_except`
refusals or "auth request unexpected status". A `limit_except` refusal and a failure to
reach the admission backend show up in neither the endpoint's log nor the media
server's. What is left to watch:

- the proxy's status codes, in whatever metrics it exports: 403 is a refusal
  (`limit_except` or the check), 500 means the check gave no verdict or was not reached,
  502 or 504 on `/rtc` that the media server was not. `access_log off` keeps these
  requests out of the access log too; a `log_format` with `$status` and `$uri`, and
  without the query, keeps them countable;
- the admission endpoint's own log, for requests that reached it. It names each kind of
  problem once per ten minutes and process, not each request.

The line was verified on a live nginx: without it a failed request left one to
three lines carrying the token, with it none.

- **Expose nothing else of the media server.** The proxy forwards the signalling
  path that goes through `auth_request`, and no other: the media server's HTTP port
  also serves its administrative API, which no check here covers. No `location /`
  may lead to it, and no second signalling path that skips the subrequest.
- `auth_request` passes a 403 on. It turns every other refusal, a 503 included,
  into a 500, and so it does when the backend is down: nobody new gets in, and
  running calls go on.
- The whole join URL travels in one header, and it is long: the token alone is
  several hundred bytes and a client adds its own parameters. The limits to look at
  are nginx `large_client_header_buffers` (8k a line), gunicorn
  `--limit-request-field_size` (8190) and uWSGI `buffer-size` (4096 for all headers,
  usually too small). A header over the limit is refused by the server in front of
  Django, so the client sees a 500 and this package logs nothing. Measured: a real join
  URL had 3329 characters; nginx with its default buffers took 8150 and refused 8300
  (414). It refuses a request with two `Authorization` headers itself (400).
- **Methods.** On any but GET and HEAD the media server also reads a token from the form
  body, which the subrequest does not carry.

  | Method | Answer |
  |---|---|
  | GET | checked, then passed on |
  | HEAD | 200 from the proxy, not checked and not passed on |
  | any other | 403 |

  The client's reachability probe is a `HEAD` to the URL given in `LIVEKIT_CLIENT_URL`
  itself, not to the signalling path: the proxy must answer `HEAD` at the path of
  `LIVEKIT_CLIENT_URL`, with an `Access-Control-Allow-Origin` header for a page on
  another origin, as the blocks above send it; without it the client skips its immediate
  reconnect when the network returns. Answering it is safe: nothing
  reaches the media server, and the answer says nothing about the token. The two lines
  do not collide: nginx counts HEAD as GET in `limit_except`, and answers it before.
- **`X-Original-Method` is mandatory.** `auth_request` always asks with GET, so without
  the header the endpoint cannot tell a POST from a GET. It answers 503 then and logs
  why, and nobody gets in. With it, any method but GET is a 403. `limit_except` is a
  second layer and does not replace the header. The proxy must overwrite the header with
  its own `$request_method`: one that merely fails to set it passes a client's own copy
  through, and the check then trusts the client.
- **Keep the join URL out of the logs.** It carries the token, and nginx's default access
  log stores the whole request line. Turn it off for this location, as above, or use a
  `log_format` with `$uri` and without `$request`, `$request_uri` and `$args`. The same
  goes for a load balancer in front. `access_log off` is not enough: nginx's error log
  also quotes the request line of a request that failed, token included, and cannot
  leave it out. So both locations above send their error log nowhere. Error logs written
  so far may already hold tokens, which live 3600 seconds unless configured otherwise:
  delete or redact those lines, and restrict who reads the logs.
- A rate limit on this path (`limit_req`) has to key on the real client address, not on
  that of a load balancer in front. Many people share one address behind a NAT, so allow
  a burst of the people expected there times the two requests of one connection attempt.

The check was run behind nginx 1.31 with LiveKit 1.10.0 on a release candidate, before
its final commits, which do not touch the proxy or webhooks. The commands below prove
your own setup.

**Prove that it is asked.** Through the public address, with a token that is none:

```bash
curl -s -o /dev/null -w '%{http_code}\n' 'https://example.com/rtc?access_token=x'
```

403 is this check's answer. 401 is the media server's own: the request went past the
check. 500 means that the check gave no verdict or was not reached. With `-X POST` it is
403 too, and with `-I` (HEAD) 200. A join that
succeeds afterwards shows that valid tokens still pass.

**Prove that webhooks arrive**, for `webhook` and `proxy` alike (both remove a
refused join on the webhook):

```bash
python manage.py video_webhook_status --wait 60   # join any room meanwhile
```

`A webhook was accepted.` and exit code 0 is the proof. It fails when none arrived,
and says so when one arrived and its signature was refused.

**The endpoint.** `GET /video/api/v1/media/admission` is always mounted. The
proxy sends `X-Original-URI` (the raw request target, with its query),
`X-Original-Authorization` and `X-Original-Method`, and gets an empty 204 (let in), 403 (refuse) or 503
(no verdict). A web client stops retrying on a 403, so everything that could not
be found out is 503. A request that presents no token is refused without a query
or a log line. A request without the method header is answered 503 and logged as one
ERROR per ten minutes per process; anyone can cause that line.

**The proxy must send all three headers.** The third is `X-Original-Method` (above). The media server reads the token from
`Authorization` before the one in the query, so a proxy that leaves
`X-Original-Authorization` out would let one token be judged and another be used.
The endpoint refuses two tokens that differ. It gives no verdict, and logs why,
when the subrequest itself carries an `Authorization` and no
`X-Original-Authorization`, or a token and no `X-Original-URI`. If the proxy drops
both `Authorization` and its copy, nothing here can see it.

**What it logs.** Never the token or the query, and each kind of problem once per
ten minutes and process. Django's own report of a 4xx or 5xx (`django.request`, the
mail to `ADMINS`) is off for this endpoint, because it carries the request headers.
An error tracker that attaches request headers has to mask `X-Original-URI` and
`X-Original-Authorization`. It answers under `ATOMIC_REQUESTS` with the database
down too.

The token is the only credential: its signature, issuer and validity period are
checked before any query. A request that carries two tokens, or spells
`access_token` another way, is refused, because the media server might read the
other one. The endpoint is not throttled here, since all its requests come from the
proxy's address.

#### Who may connect

**The default rule** (`stapel_video.admission.admitted_by_rows`): in a live call,
the caller, and the callee once they accepted; in a room, a participant who is
`admitted` or `left`. `waiting` and `denied` are refused, and so is, by the proxy
check, a room name this module does not know. `left` is let in because the row is
one per person while tabs are many, and a token exists only for somebody who was
admitted. For the same reason somebody who left and waits to be let in again
(`waiting` with `left_at` set) is let in with the token they hold: a knock from a
second device takes nothing from the first.

**Turning down a knock** (`deny`) keeps the person out: the row becomes `denied`, a
token they still hold is refused, and a join is too, until the denial is taken back
(`services.clear_denials`, see below). If they were let in before and another device of
theirs is in the room by the presence meter, that device stays and the row goes back to
`left`; `remove_participant` takes both away. A refusal that lands while a person's only
device is reconnecting keeps them out the same way.

**A host with its own rooms must set `MEDIA_ADMISSION_RESOLVER` before it turns
`proxy` or `webhook` on.**
With the default one, `proxy` refuses everybody in those rooms. The webhook line
leaves them alone and logs a warning, so they are not protected; that includes a
room of this module whose row was deleted. `stapel_video.W012` says so at boot when
`LIVE_ROOMS_PROVIDER` shows that there are such rooms; a host that only calls the
provider has to know it. A resolver of the host's own is taken at its word:
**whoever it answers `False` for would be removed** from the running room, so it
returns `None` for a room it does not know.

`MEDIA_ADMISSION_RESOLVER` is `(grant: MediaGrant) -> bool | None`:

```python
def may_connect(grant):
    members = Membership.objects.filter(room__name=grant.room)
    mine = [m for m in members if grant.belongs_to(m.user_id)]
    return bool(mine) and all(not m.removed for m in mine)
```

Only a literal `True` lets in and only a literal `False` refuses; `None`, any
other value and an exception are no verdict. It must be a plain function (`E013`).
`grant.room` is the media room name, `grant.user_id` the person and
`grant.connection_id` the session. `user_id` is read from the token's metadata
(`providers.base.METADATA_USER_ID`), never cut out of the identity. It is `None`
for a token minted before 0.16.0 or one whose metadata was overwritten:
`belongs_to` compares the identity with a known id then, and works for both.
Where user ids are free text that may contain `_`, such a token can fit two people:
every known one must be let in, and an id that is only the beginning of a longer
possible one gives no verdict. Such a client asks for a new token.

**A deactivated account** (`is_active=False`) is not looked at: its token works until it
expires or the person is removed from the room.

**After `user.merged`** a token minted for the absorbed account still names it. A
connection that is open stays, but reconnecting with that token is refused, and
under `webhook` removed. The client asks for a new token after signing in (`/join`,
or `/calls/{id}/token`).

**Participants without a join token** (egress, ingress, agents, and people who dial
in over SIP) are never judged, on either path. (Not verified against a real media server.) They are told apart by the token's signed kind and grant,
not by their name; the `webhook` line also leaves alone a participant whose kind
the provider does not report.

**Removing somebody** is `services.remove_participant(room, user_id)`: it stores
`denied`, also for somebody who had no row, then disconnects all their connections
once that is committed. A connection that does not state its user is disconnected
too, unless user ids are free text and it could be somebody else's. The
provider's own `remove_participant` only disconnects, and the check would let them
back in. A provider failure is raised after the refusal was stored; call again to
repeat the disconnect.

What it answers:

| Result | Meaning | What to do |
|---|---|---|
| a row | the person who held a place in the room is out. After a merge that ran at the same moment it is the row of the surviving account, and both were disconnected | nothing |
| `None` | this id held no place here. The refusal is stored (unless there is no such user) and the id is disconnected, but the person may still be in the room: an account merge that was over before may have moved them to another id, for instance when the connection was opened before signing in | read the participants again and remove whoever is there |
| `services.RemovalNotStored` | the row went away meanwhile and no refusal is stored (the account was deleted, or merged where its user row goes with it). The id is disconnected and may return | read the participants again and retry |

There is no way back in the API. For a mistake, the admin
action "Take back a removal or denial" on `RoomParticipant`
(`services.clear_denials`) turns the row into `left`: the token they hold works
again, and the room's rules decide the next join.

**Coming back after leaving** goes through the room's rules again, and may end in
the lobby. The row is one per person, so a page left in one browser marks somebody
as gone who is still in the call in another. A join from `left` therefore first
asks the media server who is connected (the presence meter where it cannot be
asked): with another connection there, the person was never gone and is let in.

**Are the webhooks arriving?** The `webhook` value, presence and dropped calls all
depend on them, and nothing fails when they stop. The time of the last accepted
webhook and the number of rejected ones are recorded
(`stapel_video.webhook_health`, one database row, so all workers see it).
(The number is approximate, and a rejection can take ten seconds to show: each process
writes at most once in that time.) When a
media token was handed out `WEBHOOK_SILENCE_MINUTES` (10) ago and no webhook has
been accepted since, that is a warning, and an error with `MEDIA_BOUNDARY=webhook`:
the `video_webhooks` check on `/api/health/` reads `error` (the status stays 200),
the call sweep logs it, and `manage.py video_webhook_status` exits non-zero. It is
not a Django system check, because an error there would block `migrate`.
`manage.py video_webhook_status --wait 60` proves that one arrives: start it, join
a room, and it succeeds on the first accepted webhook.
Anybody can post to the address, so a rejected request proves nothing about the key;
the message says whether any are on record.

A host that receives provider webhooks in its own view calls
`stapel_video.admission.enforce_on_join(parsed)`,
`calls.media_room.close_if_rejoined(parsed)` and `webhook_health.record_accepted()`
there. Without the last one the silence alarm fires although webhooks arrive.
`RemovalFailed` has to become a 5xx, so that the event comes again; answer it
rather than raise it under `ATOMIC_REQUESTS`, or the presence span is rolled back
with it. An out-of-tree provider
implements `read_token` for the endpoint, and puts `kind` and `stated_user_id` on
webhook participants for the removal; without them the answers are 503 and
"remove nobody".

### 5. Webhook dispatch — `WEBHOOK_HANDLERS` (**merge** registry)

Which provider event runs which handler, in the fleet's standard three-layer
merge shape (`webhooks.py`): `BUILTIN_WEBHOOK_HANDLERS` ← the settings overlay
`STAPEL_VIDEO["WEBHOOK_HANDLERS"]` (`{event: dotted-path | None to remove}`)
← runtime `register_webhook_handler(event, handler)`.

```python
STAPEL_VIDEO = {
    "WEBHOOK_HANDLERS": {
        "room_finished": "myproject.video.on_room_finished",  # add
        "egress_ended": None,                                  # remove
    },
}
```

A handler takes the normalized event dict and returns nothing; it runs inside
the ingress request and owns its own idempotency. This replaced a hardcoded
`if egress_ended`, which meant the only way to react to a second event was to
fork the ingress or terminate the webhook in product code — and re-implement
signature verification there. An event nothing handles is a quiet 200: a 4xx
would make the provider retry a delivery that was perfectly correct. A broken
overlay entry is `stapel_video.E010` at boot (and skipped-with-a-log at
runtime, so a typo cannot 500 a live webhook).

### 6. Presence metering — spans, the sweeper, and five Query-Functions

`ParticipantSpan` is the unit of truth and everything else is derived. The
three writers, in descending order of trust: the provider's webhooks, the
sweeper, and the host's explicit `presence.close_spans_explicitly` (a leave
button). Ingest is idempotent on `(connection_id, joined_at)` — the provider's
own join timestamp — so at-least-once, out-of-order delivery cannot
double-count anybody, and a `participant_left` that overtakes its
`participant_joined` materializes the whole closed span by itself.

**Schedule both jobs.** A meter without the sweeper is metering an upper
bound, not a duration:

```python
from stapel_video.tasks import get_video_beat_schedule

CELERY_BEAT_SCHEDULE = {**get_video_beat_schedule(), ...}
```

Celery is optional — `stapel_video.tasks.sweep_presence` and
`purge_presence_spans` are plain callables, and `manage.py
video_sweep_presence` / `video_purge_spans` are the cron form.
`stapel_video.W003` / `W004` fire when a host drives a beat schedule with no
entry for either.

The read side (`schemas/functions/`):

| Function | Payload | Answer |
|---|---|---|
| `video.presence.aggregate` | `{user_id\|room_key, period}` | `{presence_seconds, rooms_count, users_count, spans_count, …}` |
| `video.presence.spans_export` | `{cursor, limit, period?}` | `{rows, cursor, total}` — raw spans |
| `video.presence.pairs_export` | `{period, cursor, limit}` | `{rows, cursor, total}` — `(user_a, user_b, room_key, co_presence_seconds)` |
| `video.presence.usage_rollup` | `{scope_key, period\|period_start/end, tz?}` | `{rows}` — one row per person in that partition: `presence_seconds`, `rooms`, `connections`, `first_seen`, `last_seen` |
| `video.presence.usage_rollup_by_month` | `{scope_key, months, tz}` | `{months: [{month, users: [...]}]}` — newest first, buckets cut at LOCAL midnight |

Three rules the numbers depend on:

- **Union, never sum.** A person on a laptop and a phone was present once.
  Summing connection durations bills a second device as a second human.
- **No threshold, anywhere.** "More than 15 minutes counts" is the consumer's
  policy, revised per customer; an export that had already dropped the short
  overlaps could not answer the revised question. Everything is raw seconds.
- **`{rows, cursor, total}`, never `{items}`.** Core's snapshot reader looks
  for `rows` by name — an items-shaped answer rebuilds a consumer's projection
  to EMPTY and reports success doing it.

`pairs_export` is **quadratic in a room's distinct attendees** (a co-presence
matrix has N²/2 cells; a 30-person meeting is 435 pair evaluations, a
500-person webinar ~125k). Rooms are the batch boundary, so memory stays
proportional to one room. That is the shape of the question, not of the
implementation — the mitigation for a broadcast-shaped room is to stop asking
it, not to rewrite the loop.

Retention: `PRESENCE_SPAN_RETENTION_DAYS` (400) deletes spans by `joined_at`.
This module keeps **no rollup table** — the aggregate is computed from spans
every time, which is the only way it stays correct while the sweeper is still
closing yesterday's zombies. A host needing numbers older than the window
snapshots them through `spans_export`.

GDPR: `ParticipantSpan.user_id` is a `CharField`, not a FK, so erasure is a
decision rather than a cascade. `VideoGDPRProvider.delete` **pseudonymizes**
it (a keyed digest) instead of deleting the rows: the person goes, the
counters, distinct counts and pair overlaps do not move, and closed reporting
periods are not silently restated. `connection_id`, which names one of the person's
devices, is rewritten the same way; a webhook that arrives later still finds the row.

### 7. The scope dimension + the per-tenant usage read — `USAGE_MANDATE` / `USAGE_AUTHORIZER`

`ParticipantSpan.scope_key` is the partition a report groups by. Three rules:

- **It is set on the GRANT, not on the event.** A `participant_joined` webhook
  names a room and a person and never a tenant; the process that minted the
  token is the one that knew. So `mint_join_token(..., scope_key=...)` puts it
  in the provider's per-connection metadata
  (`providers.base.METADATA_SCOPE_KEY`), the provider echoes it back on every
  webhook and every roster read, and the presence writer copies it onto the
  span. An out-of-tree `VideoProvider` **must accept the kwarg** (0.7.0's
  breaking change) and should echo it, or its spans are unscoped.
- **NULL, never `""`.** `presence.normalize_scope_key` is the one funnel. A
  host that partitions nothing writes no scope; an empty-string scope would be
  a tenant the report invented.
- **History is the host's to place.** Only the host knows which partition a
  `room_key` belonged to, so the backfill takes the host's resolver:

  ```bash
  manage.py video_backfill_scope --resolver myapp.reporting.scope_for_room
  ```

  Idempotent because the population is defined as `scope_key IS NULL` — a
  crashed run resumes, a second run is a no-op. It is stamped only on rows the
  ingest CREATES, too: a redelivery carrying a different scope must not move a
  recorded stay from one tenant's invoice to another's.

`GET /video/api/v1/scopes/{scope_key}/usage/?months=6&tz=Europe/Berlin` is the
HTTP face of `usage_rollup_by_month`. **Two gates, in order** (`usage.py`):

1. `HasWorkspaceMandateIfScoped` — the same core gate stapel-calendar 0.5.0
   put on its by-id reads. Refuses anonymous everywhere, refuses the guest
   state where that state exists, admits everyone in a genuinely standalone
   deployment, and turns "could not ask" into **503** rather than a verdict.
2. `usage.may_read_scope` — the caller must hold `USAGE_MANDATE` (default
   `video.usage.read`) **in the scope named in the URL**, via the workspaces
   access registry (`workspaces.check_capability`). Holding a mandate
   *somewhere* is not authority over a workspace id somebody typed.

A scope the caller may not read answers **404**, identically to one that does
not exist. 403 would confirm a guessed tenant id is real, which is precisely
the fact the key protects. A scope the caller MAY read with no calls in it is
a 200 with empty months — once the registry has said yes, "no calls" is a real
answer and must not look like a permissions bug.

Where nothing can answer the mandate question at all, `USAGE_AUTHORIZER`
decides — staff-only by default, because that degradation is the operator, not
everyone. Only a literal `True` opens the read (§ 2). `stapel_video.E011` refuses
to boot on a broken path, `E013` on an async function or a class.

Rows carry user **ids**. This library never learns anybody's display name; the
host resolves it from the roster it already has (the profiles pair, the
workspaces member list).

### Settings — `STAPEL_VIDEO` namespace (`conf.py`)

Resolution order per key: `settings.STAPEL_VIDEO[key]` -> flat Django setting ->
environment variable -> default. Read lazily at call time.

| Key | Default | Semantics |
|---|---|---|
| `VIDEO_PROVIDER` | `…livekit.LiveKitProvider` | **axis** + seam (dotted path) |
| `SCOPE_PROVIDER` | `…scope.DefaultScopeProvider` | seam (dotted path) |
| `LIVE_ROOMS_PROVIDER` | `…live_rooms.DefaultLiveRoomsProvider` | seam (dotted path), guarded by E008 |
| `DEFAULT_ACCESS_LEVEL` | `restricted` | **axis** (public\|scope_trusted\|restricted) |
| `DEFAULT_ADMIT_REQUIRED` | `True` | **axis** (bool) |
| `MEDIA_BOUNDARY` | `""` | **axis** (`proxy`\|`webhook`\|`accepted_none`) — what refuses a token holder who was removed (§ 4h), guarded by W011/W012/E012 |
| `MEDIA_ADMISSION_RESOLVER` | `…admission.admitted_by_rows` | seam (dotted path) — who may open a media connection (§ 4h), guarded by E013 |
| `WEBHOOK_SILENCE_MINUTES` | `10` | tuning — when missing webhooks are reported (§ 4h); `0` = never |
| `LIVEKIT_URL` / `LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET` | `""` | tuning (default provider) |
| `JOIN_TOKEN_TTL_SECONDS` | `3600` | tuning |
| `EGRESS_S3_*` | `""` | tuning (default-provider egress store) |
| `CALL_RING_TIMEOUT_SECONDS` | `45` | **axis** — how long a call rings |
| `CALL_MAX_DURATION_SECONDS` | `7200` | **axis** — the longest an answered call may run |
| `CALL_CONNECT_GRACE_SECONDS` | `30` | tuning — how long after `accept` the sweeper leaves a call alone |
| `CALL_RECONNECT_GRACE_SECONDS` | `0` | **axis** — how long a dropped connection has to come back; `0` ends the call on the departure, `20` is recommended for mobile clients |
| `CALL_NOTIFY_ON_RING` | `True` | **axis** — master switch of the ring push |
| `CALL_NOTIFY_WHEN_LIVE` | `False` | **axis** — push the ring to a callee with a live session too |
| `CALL_INCOMING_URL` | `""` | where the ring push leads: a format string over `call_id`, `caller_id`, `thread_key`, `media` (e.g. `/calls/{call_id}`), or a callable `(call) -> str`. Empty sends no link; set, it outranks the `link` declared on the notification type |
| `WEBHOOK_HANDLERS` | `{}` | **merge** over the builtins (`None` removes), guarded by E010; never read from env |
| `PRESENCE_SWEEP_INTERVAL_SECONDS` | `60` | tuning — also the worst-case over-count of a lost departure |
| `PRESENCE_SPAN_RETENTION_DAYS` | `400` | tuning (`None` = keep forever), guarded by W004 |
| `PRESENCE_PURGE_SCHEDULE` | `{"hour": 4, "minute": 10}` | tuning (crontab kwargs); never read from env |
| `USAGE_MANDATE` | `video.usage.read` | the capability the usage read requires **in the scope asked about** |
| `USAGE_AUTHORIZER` | `…usage.staff_only_authorizer` | seam (dotted path), the no-workspaces fallback gate, guarded by E011 |
| `USAGE_THROTTLE` | `60/min` | tuning — rate for this module's own `video-scope-usage` throttle scope |

The rows marked **axis**, and `CALL_AUTHORIZER` (§ 4b), are the CTO-facing
**config axes** (capability-config.md §16), surfaced in
`docs/capabilities.json`. They are behavioral, not gating: they change what a
room or a call does, not which endpoints exist.

### Serializer seams (`views.py`)

`SerializerSeamMixin` — subclass a view, set `request_serializer_class` /
`response_serializer_class`, remount the URL.

### Pagination

The participants listing uses stapel-core's `AnchorPagination`
(`anchor`/`limit`/`direction`, FIFO by `joined_at`) — **limit/offset is
forbidden shelf-wide.**

### Erasure (GDPR Art. 17) — this module is a data owner

`stapel_video.erasure.erase_subject(subject_type, subject_key,
workspace_id=None)` is the whole erasure, and everything else is a caller:

| Caller | Reached how |
|---|---|
| `VideoGDPRProvider.delete()` | the in-process registry the orchestrator walks in a monolith |
| `gdpr.erasure.requested` subscriber | `stapel_core.gdpr.register_gdpr_owner("video", ["account"], erase_subject)` in `apps.ready()` |
| `gdpr.owner.probe` subscriber | same registration — it answers `gdpr.owner.alive {owner: "video", subject_types: ["account"]}` |
| `user.deleted` subscriber | same registration (deprecated; stapel-gdpr drops it in 0.6.0) |

The protocol is **not** written here: core owns the deterministic
`receipt_id`, the receipt inside the erase's transaction, the silence for an
unclaimed subject and the logged drop for a malformed payload. This library
owns only what is its own — the rows, idempotently, counted.

**Owner name** `video` (= `VideoGDPRProvider.section`; a host lists it in
`STAPEL_GDPR["DATA_OWNERS"]`). **Subject types** `["account"]` only:
`scope_key` and `room_key` are opaque strings a host's scope provider
computes, not workspace or meeting ids a scoped erasure could match on —
claiming those types would mint a receipt for work nobody could have done.

**Counts** `{rooms, participations, presence_spans, calls}`.

- `rooms` — rooms the subject hosted, hard-deleted (cascading to their
  participant rows).
- `participations` — the subject's admissions to *other* people's rooms;
  those rooms survive for their hosts.
- `presence_spans` — rows **pseudonymized, not removed**. This module carries
  a ledger and the fleet's rule for one is scrub the person, keep the
  counters: `presence.pseudonymize_user` rewrites `ParticipantSpan.user_id`
  to a stable keyed digest (`erased:…`), so a closed reporting period counts
  the same seconds, one subject stays one subject (distinct counts and pair
  overlaps do not move), and nothing reversible is left. Deleting the rows
  would silently restate invoices. This is why `ParticipantSpan.user_id` is a
  `CharField` and not an FK — see §6. `connection_id` gets a digest too. **The count is rows touched**, and the
  receipt means "made unattributable", not "deleted".
- `calls` — 1:1 calls the subject was in. A call is two people's record, so only
  the subject's side goes (`calls/parties.py`): their user reference and, for the
  caller, `caller_session` and `client_call_id`, for the callee `answered_session`.
  A live call is ended first. A call with neither side left is emptied (conversation
  and scope too) and deleted once its media room is: until the media server confirms
  that, the row is all that says the room is there, and the call sweep needs it. It
  names nobody, and no export or erasure finds it.

**What the other party keeps** is the call's id, room name, conversation
(`thread_key`), scope, media, state, end reason, the three timestamps and their own
session id. The API answers `""` for the erased party's id, and the other party's
export says `deleted user`. Deleting the user row without an erasure does the same
(a `pre_delete` receiver, `calls.parties.forget_deleted_user`, also for a proxy of
the user model; raw SQL and
`_raw_delete` pass it by). What other services hold is theirs to erase: the thread
line in the conversation and a `call.missed` already delivered with a name in it.

**The export** (`VideoGDPRProvider.export`) lists `calls` from the subject's side:
the other party's device session is left out, and so is the caller's
`client_call_id` for the callee.

**Why the probe matters.** Before 0.8.0 this module registered a
`GDPRProvider` and shipped no probe subscriber, so an owners-health board
reported `video: alive=false` forever and a fleet's erasure waited on this
owner until it timed out — while the monolith path erased perfectly well.
Liveness is answered by the subscriber that erases or it is evidence of
nothing.

**Comm surface of the protocol.** Consumes `gdpr.erasure.requested`,
`gdpr.owner.probe`, `user.deleted` (deprecated); emits `gdpr.section.erased`,
`gdpr.owner.alive`. Contracts in `schemas/consumes/` and `schemas/emits/`.

### A merge is not a delete — `user.merged` (`actions.py`)

The other half of an account's life cycle, and the one an app that only
knows `user.deleted` gets silently wrong. stapel-auth folds an anonymous
guest into an existing account on sign-in and then deletes the guest row;
`Room.created_by` and `RoomParticipant.user` are `CASCADE`, so the room the
visitor opened before signing in goes with them and no erasure is ever
requested for it. `ParticipantSpan` has no FK and survives — and keeps
metering one human as two billable people, which is the same defect wearing
a different face. `stapel_video.actions.handle_user_merged` re-points all
of them onto the survivor in one transaction:

| Model | Column | Rule |
|---|---|---|
| `Room` | `created_by` | plain rewrite; no constraint is scoped to the creator |
| `RoomParticipant` | `user` | deduplicated against `video_participant_uniq` — where both accounts hold a row in one room the survivor's own admission stays and the guest's is dropped (the row that is left has the guest's `id` and the survivor's values), except that a guest's `denied` makes the survivor's `denied`: signing in does not undo a removal, under the condition below. It does not disconnect them. The host of the room is never denied in it this way, also where the guest's row is the one that moves |
| `Call` | `caller`, `callee` | re-pointed. A call between the two accounts is deleted. If the survivor is in a live call, the guest's live call ends. A `client_call_id` both used stays with the survivor's call |
| `ParticipantSpan` | `user_id` | re-keyed, see below |

**The condition: the guest's user row still exists when the event is handled.** Where it
is deleted in the same transaction that emits `user.merged`, the event arrives too late:
the guest's rooms, their admissions and their `denied` rows are gone by cascade, and their
side of their calls is empty. Then nothing is carried over but the meter, and somebody who
was removed as a guest is not refused after signing in. That is so in a monolith where
stapel-auth and this module share one `users` table and events go through the outbox, and
not in a fleet where this service has a `users` table of its own.

**Why the meter is re-keyed here, when erasure refuses to touch it.** The
ledger rule is *scrub the person, keep the counters*, and a merge serves it
rather than breaking it: every span keeps its room, its scope, its instants
and its duration, so total metered time does not move by a second and no
per-room or per-scope rollup changes. Only the figures counted *per person*
move, and they move toward the truth — time is unioned per user precisely so
that two devices are not two billable people, and a guest promoted into an
account was never two people either. Leaving the spans behind would bill one
human twice and double-count the wall-clock overlap of the very call they
signed in during. A span already pseudonymized by an erasure carries no
original id, so the exact-id filter never matches it and it stays erased.

A guest who owns nothing here is a quiet no-op (also the at-least-once
idempotency path). A guest who owns rooms, admissions or calls while the survivor
has no user row here yet raises `MergeTargetNotReady` so the outbox
redelivers. A guest whose only trace is metered time needs no survivor row
at all — the meter is a `CharField` with nothing to point at — and is merged
immediately. A malformed id is logged and dropped: no redelivery can fix a
typo.

`stapel_core.lifecycle.E001` (tag `stapel_lifecycle`, stapel-core 0.52.1)
is the fleet-wide gate on that pair, and `tests/test_user_merged.py` asserts
it green in this repo.

### Admin categories — `@access` declarations (admin-suite AS-5)

`Room` and `RoomParticipant` are `business` (visible, staff-manageable) and
stay undecorated. `provider_room_ref` is an opaque provider room name, not a
credential — neither model is `secret` or `ops`.

`WebhookHealth` is not registered; `video_webhook_status` prints it.

`ParticipantSpan` is registered **read-only** (no add, no change, no delete):
it is a meter written by the ingest and the sweeper and summed into somebody's
invoice, so a staffer editing a row by hand is a silent restatement of a
closed period. Retention deletes spans; a person does not.

### Contract emission — the `schema` + `flows` + `errors` + `capabilities` quartet

This module emits its **own** machine-readable API contract, per-module, from a
single-module `{video + core}` Django instance mounted at the canonical
`/video/api/` prefix (`_codegen.py` / `_codegen_settings.py` /
`codegen_urls.py` / `_capabilities.py`; `make contract` / `make
contract-check`). video is **not yet mounted in stapel-example-monolith**, so
standalone validation substitutes (contract-pipeline.md §9): determinism,
self-contained `$ref` closure, JWT security on protected endpoints (the webhook
is deliberately unauthenticated — provider-signed), canonical-prefix paths.
Regenerate after any serializer/view/url/error change:

    make contract        # or: python -m stapel_video._codegen --out docs

then commit `docs/{schema,flows,errors,capabilities}.json`.

## Live lobby — the stream, the frames, and what to do without it

Since 0.9.0 the lobby is delivered on the fleet's realtime substrate. Nothing
about its wire shape is this module's invention any more.

| | |
|---|---|
| Stream | `video:lobby:<join_code>` — one room's lobby, ephemeral |
| Socket | `ws/video/lobby/<join_code>`, read-only for the client |
| Envelope | v1: `{"v":1,"type":…,"stream":…,"payload":{…}}`. **No `seq`** — this is a Signal, not a journal, and frame kind is structural |
| Types | `lobby.waiting`, `lobby.admitted`, `lobby.denied` (`stapel_video.realtime.LOBBY_SIGNAL_TYPES`) |
| Gate | `authorize()` = membership of that room (host, or a participant row that is not `denied`) — fail-closed on an unknown room or an unparseable key |
| Close codes | The substrate's table: 4401 unauthenticated, 4403 forbidden *or unlisted origin*, 4404 unknown stream, 4410 revoked, 4413 overflow |

Payloads, exactly as the browser reads them:

    lobby.waiting   {participant_id, user_id, user_name}
    lobby.admitted  {participant_id, user_id, token?}
    lobby.denied    {participant_id, user_id}

**`token` is addressed, not broadcast.** Every member of the room is on this
stream, and the admit token is a media credential for exactly one of them. The
consumer sends it to the socket whose authenticated user matches
`payload.user_id` and strips it for everyone else — a waiting guest learns
that a row changed, never how to walk into the call as somebody else. A client
that missed its own frame re-`POST`s the join and is re-admitted with a fresh
token; the credential is always recoverable over REST, which is why it may be
withheld here.

**A browser authenticates this socket with its cookie.** `new WebSocket()`
takes no headers, so the handshake carries the httpOnly JWT cookie and nothing
else — the branch that lands in **stapel-core 0.44.2**, which is why that is
this module's floor and not a preference. A cookie is ambient authority, so
the origin allowlist ships with it: declare it once in
`STAPEL_REALTIME["ALLOWED_ORIGINS"]` (or `STAPEL_WS_ALLOWED_ORIGINS`) and both
the substrate's `OriginGuard` and core's cookie gate read the same list. An
empty list is a misconfiguration, not a wildcard: cookie handshakes are
refused 4403 and `stapel_core.jwt.E001` says so at boot.

Assemble the host's socket stack the canonical way — routes are discovered
from `INSTALLED_APPS`, so nothing names this module:

    # asgi.py — the whole file
    from django.core.asgi import get_asgi_application
    from stapel_realtime.asgi import build_websocket_application

    application = build_websocket_application(
        http_application=get_asgi_application()
    )

**Without the socket the product still works**, and that is deliberate:
`stapel_core.comm.signal()` is a silent no-op with no
`STAPEL_COMM["SIGNAL_TRANSPORT"]`, the lobby is readable at
`GET /rooms/{join_code}/lobby`, and a guest's own status comes back from the
join. What is *not* supported is the half-configured middle — the substrate
installed and the transport unset, where the socket accepts clients and
delivers nothing. That is `stapel_video.W005` at boot rather than a lobby that
looks live and is not.

## Verified against

The library's tests use a stand-in for the media server. Real-deployment checks of
0.16.0 were made with LiveKit server 1.10.0 and 1.14.1 and livekit-client 2.22.2:

- `proxy` mode: join, calls, the signal socket renewed after a network drop, and an old
  token refused with 403.
- `webhook` mode: an old token can connect and is removed 48–119 ms later, having
  received 239–8263 bytes of media before the removal; after the call ended, 0 bytes.
- Default mode: a call with media both ways.

Not checked on a real deployment: SIP, egress and agent participants, and a late join
through the API after the end of a call in `webhook` mode.

Two observations about the media server, not about this library: LiveKit 1.10.0 kept
UDP sockets and CPU in use after rooms closed; 1.14.1 releases the sockets but stays
busy for about four minutes after a call.

## Anti-patterns

- **Don't build a recording pipeline in this module or import a recordings
  model.** Subscribe to `video.egress_ended` — that boundary is the point.
- **Don't hand-write an `asgi.py` for this socket** or wrap the router in your
  own `ProtocolTypeRouter`. That is how the fleet ended up with three auth
  stacks and three close-code sets — and, in the deployment that prompted
  0.9.0, with a lobby the client could not decode.
- **Don't put a credential on the stream and trust the client to ignore it.**
  A frame reaches every subscriber the gate admits; anything narrower than the
  gate is redacted in the consumer.
- **Don't call a provider SDK directly.** Everything vendor-specific is behind
  the `VideoProvider` seam; the LiveKit SDK is imported lazily so the default
  path resolves without the extra.
- **Don't put workspace/org FKs on `Room`.** The scope is the opaque
  `scope_key`; resolution + membership is the `SCOPE_PROVIDER` seam.
- **Don't add limit/offset pagination.** Use the core `AnchorPagination`.
- **Don't import other stapel modules** — cross-module is comm by string name.
- **Don't bypass the settings namespace** with `os.getenv` at import time.

## App-layer override vs upstream contribution — rule of thumb

**App-layer** (host project, no fork) if the change fits a seam above: a
settings key, a subclass + URL remount, a comm subscriber, a custom provider.

**Upstream contribution** if it needs new model fields/migrations, new
endpoints, a new settings key or seam, or changes a committed schema.
