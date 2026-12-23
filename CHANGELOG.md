# Changelog

## [0.16.1] — 2026-12-24

Access control is unchanged.

### Fixed

- **MODULE.md § 4h: the nginx recipe answered the reachability probe without
  `Access-Control-Allow-Origin`.** Copied as written, it failed for a page on another
  origin: `fetch` reports "Failed to fetch" and the client skips its immediate
  reconnect. **If you copied it, add the header** to your `HEAD` answer. The recipe
  now also shows the location a bare-host `LIVEKIT_CLIENT_URL` needs (`/`), and says
  what `error_log /dev/null crit;` costs.
- **`services.presentable_name` blanked names with seven or more digits in them**,
  such as "Unit 20251234 Support". A phone number is now suppressed only when it is
  the whole name, so a number written after a name ("Ann +44 20 7946 0958") is shown.
  E-mail addresses and UUIDs are still suppressed wherever they stand. This decides
  only what is displayed.

### Documentation

- MODULE.md has a "Verified against" section: the media server and client versions that
  0.16.0 was checked with on a real deployment, and what was not checked.

## [0.16.0] — 2026-12-23

### Upgrade

**The default closes nothing.** With `MEDIA_BOUNDARY` empty, a media token issued before
a removal or the end of a call keeps full media access until it expires.
`MEDIA_BOUNDARY=proxy` closes that; the last two steps lead there.

**Rollout, in this order:**

1. **Migrate**, before the new code serves requests; 0.15.0 keeps running meanwhile.
   On PostgreSQL `0010` takes an `ACCESS EXCLUSIVE` lock on `video_call` for the
   milliseconds of a catalogue change. The users table is not locked, no row is read
   and nothing is rewritten. `0007` and `0011` lock `video_call` the same way. Such a
   lock first waits for the transactions that are using the table, and every later
   query on it queues behind that wait. So pick a quiet moment and set a limit, for
   example `PGOPTIONS='-c lock_timeout=5s' python manage.py migrate video`: a
   migration that hits it changes nothing and is run again. The limit also applies to
   `0009`, which waits for open transactions without blocking anybody and is not
   atomic, like `0006`; running it again replaces an index it left unfinished.
   **There is no way back past `0010` once an account has been erased or deleted that
   was in a call:** the reverse migration fails on the empty column.
2. **Replace all web and worker processes.** Until the last one is gone, some still
   mint tokens, end calls and erase accounts the old way.
3. **Repeat the erasures that 0.15.0 workers processed during the rollout.** Their
   receipt has no `calls` count, and their calls may still name the person.
   Repeating one is safe.
4. **Schedule the call sweep** (`video-call-sweep` / `video_sweep_calls`). Without it,
   a media room whose deletion failed is never asked for again.
5. **Configure the proxy and prove it** with the commands of MODULE.md § 4h: the media
   server's signalling port is closed to the outside, and all three `X-Original-*`
   headers are forwarded. **A host with its own rooms** sets `MEDIA_ADMISSION_RESOLVER`
   first. The proxy also has to
   - answer `HEAD` at the path of `LIVEKIT_CLIENT_URL` with 200 itself. The client's
     reachability probe goes to that URL, not to the signalling path. Add an
     `Access-Control-Allow-Origin` header if the page is on another origin. Without the
     answer the client skips its immediate reconnect when the network returns;
   - forward `X-Original-Method`. The proxy must **overwrite** it with its own
     `$request_method`: `proxy_set_header X-Original-Method $request_method;`. A proxy
     that merely fails to set it passes a client's own copy through, and the check then
     trusts the client (measured). **A proxy already wired to the endpoint that does not
     overwrite it gets 503 only for requests without the header, so "nobody new gets in"
     holds only for clients that do not send it.** Refusing other methods with
     `limit_except` is a second layer and no replacement;
   - keep the join URL out of its access log.
     **Logs written so far hold join tokens**, in the query string of `/rtc` requests
     (`access_token=`). Each one opens its room until it expires: `JOIN_TOKEN_TTL_SECONDS`
     for a room and `CALL_TOKEN_TTL_SECONDS` for a call after it was issued, 3600 seconds
     each unless configured otherwise. It also shows the user id and name for as long as
     the log exists. Delete or redact those lines, in backups and log collectors too;
   - keep the join URL out of its error log as well: `access_log off` is not enough. A
     request that fails there is written with its request line, token included. For
     nginx, `error_log /dev/null crit;` in both locations of MODULE.md § 4h. Existing
     error logs may already hold tokens, with the same lifetimes (3600 seconds by
     default): delete or redact those lines too;
   - accept a request line of 4 KB and more, and pass it on in a header.
6. **Only then set `MEDIA_BOUNDARY=proxy`.**

**Also check:**

- **Check your authorisation callables.** `CALL_AUTHORIZER`, `USAGE_AUTHORIZER`
  and the `is_member` / `resolve` methods of `SCOPE_PROVIDER` must be plain
  (non-async) functions. A yes must be a literal `True`: wrap a truthy result in
  `bool(...)`. `resolve` must return a string, so wrap a UUID in `str(...)`.
- **Declare `MEDIA_BOUNDARY`**, or `stapel_video.W011` warns at boot. MODULE.md
  § 4h says what each value needs. Tokens minted by 0.15.0 are accepted by the
  new check, so it can be switched on while they are in use.
- **A dropped connection now cuts both parties off at the default
  `CALL_RECONNECT_GRACE_SECONDS=0`.** Before: the call was marked ended and the media
  room lived until the media server emptied it; now: the room is deleted at once, so
  the remaining party is disconnected immediately. A page reload sends the same
  event. Set 20, with the call sweep scheduled more often than that.
  `stapel_video.I002` (information) names it at boot.
- **A host with its own webhook view** calls `webhook_health.record_accepted()` for
  each webhook it accepted, or the silence alarm fires although they arrive. The same
  view calls `admission.enforce_on_join` and `calls.media_room.close_if_rejoined`.
- **A host with its own rooms** sets `MEDIA_ADMISSION_RESOLVER` before `webhook` too.
- **Web clients** see `ROOM_DELETED` when a call ends, after `call.ended`. A client
  that treats every disconnect as a failure to reconnect from has to treat this one
  as the end. A client keeps its `client_session_id` across restarts.
- **Declare `call.incoming` and `call.missed` with channels** in
  `STAPEL_NOTIFICATIONS`; without them nobody is notified and nothing says so.
  MODULE.md has the block. stapel-notifications 0.36.1 or later is recommended
  wherever it runs: it keeps two notification types of one event apart. 0.29.0
  remains the version below which `stapel_video.W010` warns. No dependency changed.
- **A client that joins rooms** can get 409 `error.409.video_join_interrupted` and
  repeats the join.
- **A client that keeps participant ids** reads the participants again after an account
  merge: in a room where both accounts had a row, the surviving account's participant
  `id` changes (to that of the absorbed one).
- **Python callers of `services.join_room`** handle `services.JoinInterrupted`.
- **Python callers of `services.remove_participant`** handle `None`: that id held no place
  in the room, and nobody is reported as removed. A host that takes everything but an
  exception for "removed" is wrong then: it reads the participants again and removes
  whoever is there.
- **A client or a report that reads calls** has to accept `""` for `caller_id` or
  `callee_id`, and Python code `None`.
- **An out-of-tree `VideoProvider`** keeps working. Without `read_token` the
  admission endpoint answers 503, and without `kind` on webhook participants the
  `webhook` boundary removes nobody.

### Behaviour changes

All of these apply at default settings.

- **Only a literal `True` authorizes.** From `CALL_AUTHORIZER`,
  `USAGE_AUTHORIZER` and `SCOPE_PROVIDER.is_member`, any other value (a
  coroutine, a class instance, `None`, `1`, `"yes"`) and any exception is
  a refusal, logged with the setting's name (an exception from `is_member`: 503,
  see below). Truthy values used to allow, and an exception was a 500. A DRF
  `APIException` still passes through, so a host can answer 503. The default call
  authorizer reads `exists` from the conversation service the same way.
- **`SCOPE_PROVIDER.resolve` must return a string.** Anything else answers 503
  and creates nothing. `None` still means "no scope" when placing a call.
- **`POST /calls/{id}/token` from another device of the callee answers 409**
  `error.409.video_call_other_session`, when `accept` named a `client_session_id`
  and the request names a different one. It minted a token, which moved the call. The
  same session, or none, gets a token as before.
- **The media room is deleted when a call ends**, whoever or whatever ended it.
  Before: the room lived until its people left, and a remaining party stayed
  connected; now: the media server disconnects them (`ROOM_DELETED`) after
  `call.ended` is sent. Nobody waits for the deletion: it runs in a thread, at most
  four at a time in a process. One that fails, or finds no thread free, is left to
  the call sweep, which asks for at most 50 rooms, stops after 3 failures or 10
  seconds, and leaves a room that failed alone for 30 seconds to 10 minutes. The first sweep after the upgrade also asks for the rooms of the last
  day's calls.
- **`POST /calls/{id}/token` holds the caller to one device too.** Before: any
  session of the caller got a token; now: 409 `error.409.video_call_other_session`
  when `POST /calls` named a `client_session_id` and the request names another. A
  client keeps its id across restarts, or asks without one.
- **A `SCOPE_PROVIDER.is_member` that raises answers 503** to a join and writes no
  participant. It is not asked for a room whose lobby is off.
- **`remove_participant` and `rename_participant` of the LiveKit provider match the
  user a connection states.** Before: any identity that began with `{user_id}_`,
  so user `1` took user `1_5` along; now: a connection without a stated user (a
  token minted before this release) matches only as `{user_id}_{session}` with no
  underscore in the session, unless user ids cannot contain one (numbers, UUIDs);
  otherwise it is left alone and logged.
- **A join after leaving asks the room's rules again.** Before: a participant with
  status `left` was let straight back in; now: they may wait in the lobby, unless
  another connection of theirs is still in the room. This module never writes
  `left` itself, so only a host that does is affected.
- **A lobby decision or a join no longer overwrites a denial** that was stored a
  moment earlier.
- **Erasing an account anonymizes its 1:1 calls.** Before: deleting the user deleted
  the calls, for the other party as well; now: the erased side is emptied and the
  other party keeps the call, with `""` for the erased party's id. A live call ends
  first, and a call with neither side left is deleted as soon as its media room is;
  until then an empty row stays for the call sweep. Presence spans lose
  the connection id as well as the user id.
- **Deleting a user row** ends their live call and runs the same anonymization.
- **An empty field is `null` in the personal data export.** Before: the string
  `"None"`; now: `null`.
- **Recorders, agents and other participants of the media server are not people.**
  Before: one that left ended the call, and each had a presence span; now: they end
  nothing, are not metered, and an open span of theirs is closed by the next presence
  sweep. Somebody who dials in over SIP is a person and counts as before.
- **A name never contains an e-mail address, a phone number or an id.** Before:
  `caller_name` in the pushes, `user_name` in the lobby and the name on a media token
  fell back to them, and `profile.changed` pushed any `display_name` into a live room;
  now: a name with something like `a@b`, seven or more digits in a row (phone
  punctuation aside) or a UUID in it, or that is the user's id, is `""`, and so is that
  of a user whose `get_full_name()` gives none. Check that the texts of
  `call.incoming` and `call.missed`, and the client's tiles, read well without one.
- **A call that ended before it was answered is `video.call.missed` in the thread.**
  Before: `video.call.ended:0` when the caller gave up; now: the line agrees with the
  `call.missed` notification.
- **Declining a second device does not shut out the first.** Before: a person who had
  left and knocked again was `denied`, also with another device still in the room; now:
  they are `left` again if the presence meter has them in the room, and `denied`
  otherwise. `services.remove_participant` keeps them out in both cases.
- **A refused person no longer reads the room.** Before: any row let them list its
  participants and open the lobby socket; now: a `denied` row does not. A socket that
  is already open still gets the verdict. Somebody refused who never was in the room is
  not listed.
- **`user.merged` moves the guest's calls** to the surviving account; they were
  deleted with the guest. A guest who was refused in a room leaves the survivor
  refused there; before, the survivor's own row stood. Both hold only where the guest's
  user row still exists when the event is handled (see Known limits).
- **Where both merged accounts have a row in one room**, the row that stays has the
  guest's participant `id` and the survivor's values. It was the survivor's row.
- **A join during a merge or an erasure answers 409**
  `error.409.video_join_interrupted` when the person's row goes away under it, and
  grants nothing. It was a 500, or could admit the account the row had gone to.
- **Refused media tokens are logged once in ten minutes** per process, like every other
  line of the admission endpoint.
- **Media tokens state their user** in the metadata, as `stapel_user_id`. The
  connection identity is unchanged.

### Known limits

- **With `MEDIA_BOUNDARY` empty, the default, a token issued before a removal or the end
  of a call keeps full media access until it expires; `proxy` closes that.** So it is
  with `accepted_none`. Measured on LiveKit 1.10.0 and 1.13.6. With `webhook` such a
  person gets in and is removed about 0.1 seconds after joining; with `proxy` they are
  refused before.
- How SIP, egress and agent participants are treated was not verified against a real
  media server.
- **Only `services.remove_participant` makes a removal stick.** The provider's
  `remove_participant` disconnects and stores nothing, so the check lets the person
  in again. A removal is per person, not per device.
- **Signing in undoes a removal, and does not carry the guest's calls over, where the
  guest's user row is deleted in the transaction that emits `user.merged`.** That is the case in a
  monolith where stapel-auth and this module share one `users` table and events go
  through the outbox: the deletion takes the guest's `denied` row and their side of the
  calls with it before the event is handled, so nothing is left to carry over. It is not
  the case in a fleet where this service has a `users` table of its own.
- **A removal follows a merge that runs at the same moment, not one that is over.** It
  then ends with the surviving account refused. But an id that was absorbed earlier,
  for instance that of a connection opened before signing in, refuses only itself, and
  the person stays under the surviving account. The signal is the return value `None`:
  read the participants again and remove the id listed there.
- **A removal can fail with `services.RemovalNotStored`** when the person's row goes
  away meanwhile and no refusal could be stored: the account was deleted, or merged in
  the topology above. They are disconnected and may return; read the participants again
  and repeat it.
- **Two account merges in a chain, handled at the same time, can leave a row under the
  middle account.** A removal may then report success while another account of the same
  person stays admitted. Handle the merges of one person serially.
- A deactivated account (`is_active=False`) with a valid media token is let in by the
  admission check until the token expires. Remove them from the room.
- A long number that is no phone number, or a name with a full date in it, is not shown
  either.
- Where user ids are free text, a connection whose token does not state its user
  (minted by 0.15.0 or by the host itself) and whose session id contains `_` is not
  disconnected by a removal, only logged. The boundary refuses it when it reconnects.
  With numeric or UUID user ids it is disconnected.
- `services.clear_denials` makes the media token the person still holds work again,
  until it expires.
- Erasing the host of a room deletes the room and its denials. The proxy check still
  refuses everybody there; the webhook line leaves the unknown room alone.
- The number of rejected webhooks is approximate, and one can take ten seconds to show.
- Once both accounts of a call are gone and its media room is deleted, the call has no
  row. A later join with an old token is then refused by the proxy check only.
- Where user ids are free text containing `_`, a valid token minted by 0.15.0 whose
  session id contains `_` too may get no verdict (503) until it expires.
- After `user.merged`, a media token minted for the absorbed account is refused on a
  reconnect (403). The client asks for a new one: `/join`, or `/calls/{id}/token`.
- A caller that sent no `client_session_id` is not held to one device.
- A proxy that forwards neither `Authorization` nor `X-Original-Authorization`
  cannot be told from a client that sent none.
- The webhook line leaves a room without a row alone, also one whose row was deleted.
- Whether the signalling port is closed cannot be seen from here.

### Added

- `GET /video/api/v1/media/admission`: whether the holder of a media token may
  open a connection now, for a reverse proxy to ask before each one. 204, 403, or
  503 when there is no verdict. Any method but GET is refused, also of the original
  request, which the proxy has to name in `X-Original-Method`: without it, 503.
- `MEDIA_BOUNDARY` (empty): what refuses somebody who still holds a media token
  after a removal or the end of a call: `proxy`, `webhook` or `accepted_none`.
  `stapel_video.W011` while undeclared, `I001` for `accepted_none`, `E012` for an
  unknown value, `W012` when the host has its own rooms and the default resolver.
- `MEDIA_ADMISSION_RESOLVER`: the rule itself, answering yes, no or no verdict.
  The default reads this module's calls and rooms.
- `services.remove_participant`: refuse a person for a room and disconnect them. It
  returns their row, or `None` for an id that held no place there.
  `services.clear_denials` and an admin action on `RoomParticipant` take a mistake
  back.
- `services.presentable_name(name, user_id)`: the rule for what may be shown as a name.
- `WEBHOOK_SILENCE_MINUTES` (10), the `video_webhooks` health check and
  `manage.py video_webhook_status [--wait SECONDS]`: whether the media server's
  webhooks arrive and are accepted. Rejected ones are counted.
- `VideoProvider.delete_room`. Without it media rooms are not deleted.
- `calls` in the personal data export and in the erasure receipt's counts.
- `stapel_video.W010` is silent on a host where no call can be placed because the
  default `CALL_AUTHORIZER` has no Function to ask.
- Migrations, all safe while 0.15.0 is still running:
  `0007` adds two nullable columns to `video_call`, `0008` creates the one-row
  table `video_webhookhealth`, `0009` indexes `video_room.provider_room_ref`
  (`CONCURRENTLY` on PostgreSQL, not atomic; see 0006 below), `0010` lets the two
  parties of a call be NULL, `0011` adds a nullable column to `video_call`. All are
  reversible, `0010` only while no call has lost a party. Upgrade says what they lock.
- `VideoProvider.read_token`, and `kind` and `stated_user_id` on the participants
  of `parse_webhook` and `list_participants`.
- `stapel_video.E013`: an authorisation callable is an async function, a class, a
  generator or (for `CALL_AUTHORIZER`) missing, so it would refuse everybody.
  It covers `MEDIA_ADMISSION_RESOLVER` too.

### Fixed

- `client_session_id` of `JoinRequest` and `RoomCreateRequest` is described as
  what it is: an id per tab and device, not per browser.

## [0.15.0] — 2026-12-23

Minor. 1:1 call signalling: repeats, simultaneous calls, several devices and
dropped connections. Migrations, both reversible and safe while the previous
release is still running: `0005_call_signalling` adds five nullable columns (a
brief exclusive lock, no rewrite) and `0006_call_client_id_unique` a partial
unique index (see Upgrade). The provider seam, the presence meter and the egress
path are unchanged.
Contract: `docs/schema.json` gains `client_call_id` on `CallCreateRequest` and an
optional body on `decline`; `errors.json` gains
`error.409.video_call_not_accepted` and `error.409.video_call_key_reused`.

### Upgrade

- **Migration 0006 is not atomic.** On PostgreSQL it builds the index
  `CONCURRENTLY`: reads and writes continue, and it waits for open transactions.
  An interrupted build leaves an INVALID index, which re-running the migration
  replaces; `\d video_call` marks it `INVALID`, and so does
  `SELECT indisvalid FROM pg_index WHERE indexrelid = 'video_call_uniq_client_id'::regclass`
  (`f`).
- **The consumer of `notification.requested` on the bus must be
  stapel-notifications 0.29.0 or later**, wherever it runs, if clients send
  `client_call_id`: an older one ignores the `dedup_key` of the ring push, and a
  retried call can notify a phone twice. This package only publishes to the bus
  and cannot require it; `stapel_video.W010` warns where an older one is
  installed in the same environment.
- **`CALL_RECONNECT_GRACE_SECONDS` above 0 requires the call sweep to be
  scheduled**, more often than the window. `stapel_video.W009` checks
  `CELERY_BEAT_SCHEDULE` where there is one.
- **The released web client (`@stapel/video-react` 0.4.1).** A host that sets
  `clientSessionId` on the client runtime gets a retry-safe accept; give each
  tab its own id. A host that leaves it unset keeps the 0.14.2 behaviour: a
  repeated accept is 409.
- **Python callers.** `accept_call` and `mint_token_for` raise
  `CallProviderUnavailable` where the provider's exception used to escape, and
  `mint_token_for` now raises `CallNotAccepted` / `InvalidCallState`.

### Behaviour changes

All of these apply at default settings.

- **The callee gets no media token before accepting.** `POST /calls/{id}/token`
  answers a ringing callee 409 `error.409.video_call_not_accepted`. The caller
  may still renew theirs.
- **A repeated `accept` with the same `client_session_id` answers 200** with a
  fresh token. Every other second accept is 409, as before. A retry-safe accept
  requires a session id from the client.
- **`decline` and `hangup` of a call that is already over answer 200** with the
  row, whoever or whatever ended it. They were 409. `decline` of an accepted
  call still is.
- **A provider failure on `accept` or `/token` answers 503**
  `error.503.video_call_provider_unavailable` instead of 500, and a call whose
  accept failed is still ringing rather than answered without a token.
- **A provider failure on `POST /calls` sends `call.ended`** (`failed` /
  `provider_error`) to both parties, who may already have seen the call ring. It
  sent nothing. There is still no thread line.
- **The ring push carries the call id as `dedup_key`**, and is not sent for a call
  that was answered or ended while presence was being asked.
- **A connection dropping while the call rings no longer ends it.** The ring
  runs to its own deadline. A `participant_left` or `room_finished` from before
  the answer that arrives after it is ignored, and `ended_at` is never earlier
  than `answered_at`.
- **`accept` and `decline` also reach the callee's own stream**, as
  `call.accepted` / `call.declined` with `answered_by_session`, so the callee's
  other devices stop ringing.
- **A caller who hangs up while it rings now causes a `call.missed`
  notification**, of the same type and shape as a ring that timed out. The
  state stays `ended` / `hangup`. So does a room the media server closes while
  the call rings.
- **New `end_reason` `glare`.** Two calls placed at the same instant used to
  leave two rings neither of which could be answered; the earlier one now
  stands. The other is closed for both parties, writes no thread line and causes
  no missed-call notification, and its placer is answered 409 busy.
- **A ring past its deadline keeps nobody busy**, swept or not: `POST /calls`
  and `accept` expire it and go on. They answered 409 busy.
- **A call that ended while its room was being provisioned does not ring**, and
  `POST /calls` answers it with an empty `token` and `url`. It rang, and came
  with a token.
- **The sweeper counts people, not connections.** A call with one person in it
  on two devices is closed as `reconciled`.
- **The built-in `participant_joined` handler is
  `stapel_video.webhooks.handle_participant_joined`**, which wraps the presence
  one. A host that replaced the entry keeps its own; with a reconnect window it
  should call `calls.services.note_return` too.

### Added

- `client_call_id` on `POST /calls`: an optional idempotency key per caller. It
  is spent only by a call that rang: a repeat finishes an attempt that died
  halfway, and after a 503 it places the call anew. Reused for another callee,
  thread or media it is refused with 409 `error.409.video_call_key_reused`.
- `CALL_RECONNECT_GRACE_SECONDS` (0): how long an answered call waits for a
  dropped party to come back. 0 ends it at once, as before; 20 is recommended
  for mobile clients. MODULE.md § 4b-1 states what a window costs.
- `stapel_video.W009`: a reconnect window is set and the beat schedule does not
  run the call sweep, or runs it less often than the window.
- `CALL_NOTIFY_WHEN_LIVE` (off): push the ring to a callee who has a live
  session on some device. Off keeps the previous behaviour.
- `CALL_INCOMING_URL` (empty): the link of the ring push, sent as `push_url` and
  `url`. Set it to the host's call screen, e.g. `/calls/{call_id}`; it then
  outranks the `link` declared on the notification type.
- `expires_at` on both call notifications; `state` and `end_reason` on
  `call.missed`.
- `tests/test_call_client_compat.py`: the released web client's flows, replayed
  against this server.
- CI job `postgres`: the suite on PostgreSQL, where the simultaneous-call tests
  run for real.

### Fixed

- `duration_seconds` on the end frame when the hangup's own copy of the call
  predated the accept.

### Known limits

- There is no push-cancel: a ringing notification already delivered to a device
  is not withdrawn when the call ends.
- `call_id` and `expires_at` are sent as notification variables but do not reach
  the device payload until stapel-notifications forwards them.
- Ending a call or removing a participant does not revoke a media token already
  issued, and the room is not deleted: the token stays valid at the media server
  for its room name until it expires (`CALL_TOKEN_TTL_SECONDS` for a call,
  `JOIN_TOKEN_TTL_SECONDS` for a room). Present in 0.14.2 as well.
- Host-supplied authorisation callables (`CALL_AUTHORIZER`, `USAGE_AUTHORIZER`
  and `is_member` of `SCOPE_PROVIDER`) must be plain (non-async) functions that
  return a literal `bool`: any truthy return value is treated as "allowed", so
  an async function or a class would count as allowed. A strict check arrives in
  the next release. Present in 0.14.2 as well.
- `stapel_video.W010` also fires on a host that uses only rooms, when an older
  stapel-notifications than 0.29.0 is installed alongside. Silence it with
  `SILENCED_SYSTEM_CHECKS = ["stapel_video.W010"]`.
- On a database without partial indexes the database does not enforce the
  uniqueness of `client_call_id`.

## [0.14.2] — 2026-12-02

Contract artifacts regenerated under stapel-core 0.100.0; floor raised. The
participants list reads the pagination page state through core's public
`has_next` / `has_prev` instead of the private attributes.

## [0.14.1] — 2026-11-20

Patch. No migration. Requires stapel-core 0.99.3.

- **Contract profile 2:** `docs/schema.v2.json` beside the unchanged-profile
  `docs/schema.json`, for a native client generator; `make contract-check`
  runs in CI.
- `errors.json` regenerated under stapel-core 0.99.3 (`error.429.rate_limit`
  text and params, `param_types`, core's `error.400.too_many_ids`).
- Gates: `tests/test_contract_profile2.py` on stapel-tools 0.84.0's
  `contract_gates` (profile 2 of the same surface, bound codes from
  `errors.json`, every example valid, no dead `@action` declaration).
- Fixed: `POST /webhook` declared `200` with no body while it answers
  `{event, ok}`; it now declares `WebhookAck`, driven by the wire gate.

## [0.14.0] — 2026-11-13

### Added — `ice_servers` on every media grant; `RTC_STUN_SERVERS` / `RTC_TURN_*`

Minor, no migration. **Response bodies gain a field** (`ice_servers`, a list
of `{urls, username, credential}`) on `POST /rooms`, `POST /rooms/{code}/join`,
`POST /calls`, `POST /calls/{id}/accept` and `POST /calls/{id}/token`;
regenerate the frontend pair and pass the list to the media SDK's
`rtcConfig.iceServers`.

Without TURN on the media server a browser had no ICE servers beyond what the
media server announced, and calls between peers behind NAT never connected.
New settings, all empty by default: `RTC_STUN_SERVERS` (STUN URLs),
`RTC_TURN_SERVERS` + `RTC_TURN_SECRET` (TURN with a per-grant time-limited
credential, coturn `use-auth-secret` scheme; the secret is never sent),
`RTC_TURN_CREDENTIAL_TTL_SECONDS` (7200). New system check
`stapel_video.W008`: both empty outside DEBUG / a `prototype` posture, or TURN
URLs without a secret. Tests: `tests/test_ice_servers.py`.

## [0.13.0] — 2026-09-18

### Fixed — `POST /rooms/{join_code}/lobby/deny` declared its own REQUEST body as its answer

Minor, no migration. **The response body changes**, so a client of this
endpoint must be updated and the frontend pair regenerated.

`LobbyDenyView` declared `LobbyActionRequestSerializer` — the serializer of
its own request, one property, `participant_id` — as its 200 response, in
both `@extend_schema` and `response_serializer_class`. The method ignored
that serializer and returned a hand-built dict:

```json
{"status": "denied", "participant_id": "…"}
```

`status`, the only thing the answer was for, appeared nowhere in the
contract. A generated client's `deny()` was typed `LobbyActionRequest` and
reading `.status` off it was `undefined`. Its sibling `LobbyAdmitView` had a
real response DTO all along, which is what made this a slip rather than a
design. Note that plain schema validation PASSED the old body — the declared
`participant_id` was there, and OpenAPI allows unmentioned keys — so only a
gate that checks the contract ENUMERATES the body could see it.

Deny now answers the same shape admit does: the lobby entry's state after
the decision.

```
DenyResponse { participant: ParticipantResponse }
```

The participant's own `status` reads `denied`, so nothing the old body said
is lost — `participant_id` is `participant.id` — and a host screen
re-renders the row it just acted on from the response whichever decision it
made. The one difference from `AdmitResponse` is the token, and it is the
point: a denied participant is minted none.

**Migrating.** `body.status === "denied"` becomes
`body.participant.status === "denied"`; `body.participant_id` becomes
`body.participant.id`. The endpoint's request, permissions, refusals and the
`lobby.denied` signal are unchanged.

## [0.12.1] — 2026-09-17

Patch: delete this module's copies of `gdpr.section.erased` and
`gdpr.owner.alive`.

`stapel-core` owns both facts and has shipped schemas for them since 0.81.0.
These copies validated identically to core's — they differed only in prose —
so nothing was being refused here. They go because identical copies are how
divergent ones start: two sibling modules had already drifted theirs into
pinning `owner` to their own name, which rejects every other owner's receipt
inside the erasure's own transaction, rolling the erasure back while the
orchestrator counts a success.

Floor moves to `stapel-core>=0.81.0`, the release that ships the two schemas.

All notable changes to stapel-video are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/); this project adheres to
[Semantic Versioning](https://semver.org/).

## [0.12.0] — 2026-09-11

Two findings from a consumer fleet's security audit of 2026-09-11 (I-1 /
§7 item 2, and L-8).

### An authorization rule nobody wrote — the join grant was the SDK's defaults

`mint_join_token` built `VideoGrants(room_join=True, room=…)` and let the
vendor dataclass decide the rest. Those defaults — publish, subscribe, data
channel, every source — happen to be this product's intent, which is not the
same as this product having decided: the rule was ungreppable, unstated in any
review, and the vendor is free to change it in a minor release.

The five permissions are stated in the grant and taken as keyword-only
parameters, exactly as `mint_call_token` has done since 0.9.0:

| parameter | default | why |
|---|---|---|
| `can_publish` | `True` | a meeting seat |
| `can_subscribe` | `True` | a meeting seat |
| `can_publish_data` | `True` | the in-call chat rides the data channel |
| `can_publish_sources` | `None` | every source the provider allows |
| `can_update_own_metadata` | **`False`** | **new** |

`can_update_own_metadata=False` is the one behaviour change, and it closes a
real hole: the metadata blob carries the avatar other clients render and,
since 0.7.0, the `scope_key` the usage meter partitions on. A participant that
may rewrite its own metadata can re-tag its own airtime onto another tenant.
No shipped client writes participant metadata.

Everything else mints byte-for-byte what it did before, and
`tests/test_join_grant_claims.py` proves it against the REAL livekit SDK by
decoding the signed token and reading the `video` claim — the only thing the
media server acts on. `VideoProvider.mint_join_token` carries the same
keyword-only parameters, with the same defaults, so an out-of-tree provider
that ignores them keeps working.

Minor, not patch: the abstract method's signature grew.

### `?period=9999-12` was a 500 (L-8)

`presence.period_bounds` and `presence.month_bounds` guarded parsing the month
and not computing the month after it, so the last month the calendar has —
whose successor is year 10000 — raised a bare `ValueError` out of the function
that exists to raise `InvalidPeriod`. A malformed query parameter on a
staff/service surface answered 500 instead of 400. The successor is inside the
`try` now, and `OverflowError` joins the caught set.

## [0.11.2] — 2026-09-06

### Fixed — the browser is told its OWN brand's socket

`LIVEKIT_CLIENT_URL` was one global string, so a fleet serving two brand hosts
from one image handed every browser the primary brand's address and a page on
the secondary brand opened a socket across the cookie, CSP and TLS boundary it
was scoped to — a call that minted a valid token, named a real room, and never
connected. The value is now resolved per REQUEST in three forms — an absolute
URL (what every deployment has today), a path like `/rtc` meaning the
requesting host with `wss`/`ws` by request security, or a `{host: url}` mapping
with a `default` — and the `url` field of `POST /calls`, `POST
/calls/{id}/accept` and `POST /calls/{id}/token` answers with the request in
hand.

The seam is the new `VideoProvider.client_url_for(request)`, whose default
delegates to `client_url()`, so an out-of-tree provider written against 0.11.0
keeps working and keeps answering one address. `stapel_video.W007` now also
warns about a mapping with no `default` (an unlisted host is answered `""` —
silence, never another brand's address) and about a mapped value no browser can
open.

### Fixed — a callee this service has not met yet is a question, not a refusal

The first call to a seconds-old account answered `400 invalid_callee` and a
retry succeeded: this service holds a shadow `users` table whose rows arrive
with the owner's asynchronous `user.created` projection, and the callee's had
not landed when the caller dialled — a race reported as a bad request (the Д320
class, a service refusing a person its neighbour already knows). A callee id
with no local row is now looked up at the issuer through the comm Function
named by the new `CALL_USER_LOOKUP_FUNCTION` and mirrored on first contact;
only an id the issuer does not know either is refused.

The mirror writes through `stapel_core.django.jwt.utils.get_or_create_user_from_jwt`
— the same function the JWT middleware and `stapel_auth.projection` write shadow
rows with — so a mirrored callee passes the same deletion-tombstone and
deactivation gates an authenticated caller does, a service in authoritative mode
(`JWT_CREATE_USERS_FROM_TOKEN=False`) mirrors nothing, and every uncertainty (no
name, no route, an exception, an answer with no id) still refuses. No service
publishes `auth.user_projection` yet, so until one does the default degrades to
exactly the pre-0.11.2 refusal.

No schema change, no migration, no new dependency floor.

## [0.11.1] — 2026-09-06

### Changed — the ring push asks whether the phone is already in the hand

0.11.0 shipped the incoming-call push with a gap named in its own docstring:
nothing in the fleet could answer "does this user have a live realtime session
right now", so the push went out on every ring and every client carried the
workaround of suppressing a banner for a call it was already showing an
overlay for. stapel-realtime 0.2.0 closed that with `realtime.is_live`, and
this release asks it.

`notify_incoming` now consults the comm Function named by the new
`CALL_PRESENCE_FUNCTION` setting (default `realtime.is_live`) and skips the
push when the answer is `{"live": true}`. It is a Function and not an import
on purpose: only the process holding the socket knows, and an import would
answer from whichever service happened to ask.

The question is asked with no `family` — "is this person watching anything at
all" — because any open page of the app is a page that draws the overlay.

**Every uncertainty still pushes.** A deployment without stapel-realtime
installed, a transport with no route to the name, an exception, an answer
with no `live` key, or `CALL_PRESENCE_FUNCTION = ""` all fall through to the
unconditional push 0.11.0 had. The two failure modes are not symmetric: a
redundant banner beside a ringing overlay is noise, while a suppressed push is
a call that never reached a phone in a pocket — the case the push exists for.
Reachability is checked before the call rather than caught after it, so a
deployment that simply does not run presence pays no exception per ring.

`call.missed` is never gated. By the time a call is missed, "watching" has
already been disproved by the ring timing out, and that durable message is the
one notification the feature is for.

No wire change, no migration, no new dependency floor: stapel-realtime is
already a hard dependency at `>=0.1.2`, and 0.2.0 is an upgrade a deployment
takes to get the oracle, not one this module requires to boot.

## [0.11.0] — 2026-09-05

### Added — a call is not a conference with two people in it

A buyer and a seller need to talk. This module could already put two people in
a room, and doing it that way would have been wrong in a specific way: a
`Room` is entered with a `join_code` — a shareable secret that admits whoever
holds it — and policed afterwards by a lobby. A private call has no third
seat, nothing to share and nobody to admit. Sharing the tables would also have
meant two state machines answering "is this person in this call", `Call.state`
and `RoomParticipant.status`, which is one more than can ever be right.

So `stapel_video.calls` is a second lifecycle in the same module, and it
writes no `Room` row. `Call {thread_key, caller, callee, room_name, scope_key,
media, state, end_reason, started_at, answered_at, ended_at}` moves
`ringing → accepted → ended`, with the terminal `declined`, `missed` and
`failed`. The provider room is `call-<id>`, handed straight to the
`VideoProvider` seam.

**Duration is derived, never stored.** `ended_at - answered_at`, computed on
read, and zero for a call nobody answered. A call has several independent
witnesses of its end — the person who pressed the button, a `participant_left`
webhook, a `room_finished` webhook, the reconciler — arriving out of order and
more than once. Every terminal transition is a conditional UPDATE filtered on
the state it is leaving, so the first witness wins outright and the rest are
no-ops. The only way to guarantee two of them cannot persist two different
answers is to have nowhere to put the second one.

**Metering came free**, and that is the whole argument for the module
boundary: `call-<id>` is an ordinary `room_key`, so `participant_joined` /
`participant_left` open and close `ParticipantSpan` rows with the `scope_key`
echoed off the grant, and every existing rollup covers calls with no new code.

### Added — ringing, in two transports, because they answer different questions

`video:user:<user_id>` is a second ephemeral Signal stream, addressed to a
PERSON rather than to a room, carrying `call.incoming` / `call.accepted` /
`call.declined` / `call.ended`. It is mounted at `ws/video/inbox` with **no id
in the path**: the key is built from the authenticated scope, so the consumer
physically cannot name somebody else's ring. That is the authorization, not a
check around it — a path parameter would make "is this your inbox?" a
comparison a future edit can drop. The shape is copied verbatim from
`ws/notifications/inbox` and `ws/chat/inbox`.

**No credential ever rides these frames.** The lobby stream has to redact a
media token for every socket its frame does not name; a ring carries none,
because the callee's grant comes back from `POST /calls/{id}/accept` — an
authenticated request by the person it belongs to. A rule nobody has to obey
is a rule nobody can break.

The socket reaches a browser that is open. A phone in a pocket is the case a
calling feature exists for, so a ring also asks
`stapel_core.notifications.request_notification` for a `call.incoming` push,
and a timeout for `call.missed`. The two notification types are the host's to
register in `STAPEL_NOTIFICATIONS["TYPES"]`.

**Named gap, not worked around:** nothing in the fleet answers "does this user
have a live realtime session" — stapel-realtime has no presence at all, and
stapel-chat's counts chat sockets and is module-private. So the ring push is
NOT gated on the callee being offline; it is sent every time and the client
suppresses the banner for a call it is already ringing in-app. Gate it when a
fleet-level liveness Function exists; do not build a fourth private one.

### Added — three provider methods, and why each is separate

All three are optional (`NotImplementedError` default), so an out-of-tree
provider stays valid. `mint_join_token` is untouched.

- **`ensure_call_room`** — a room the media server caps at two. The grant
  already names one room, but a grant is a signed string and a signed string
  can be copied out of a browser; a server that refuses the third connection
  cannot be talked out of it. This is why it costs a round trip where
  `create_room` costs none.
- **`mint_call_token`** — the grant with its permissions written down instead
  of inherited. `room_join` + `can_publish` + `can_subscribe`, and
  **`can_publish_data=False`**: messaging in this fleet is stapel-chat, and a
  LiveKit data channel would be a second message store — unpersisted,
  unmoderated, invisible to erasure — living inside the media session.
  Denying it in the grant makes that a property rather than a convention some
  future front-end code can quietly break.
- **`client_url`** — where the BROWSER connects, which is not where we
  connect. `LIVEKIT_URL` is this process's twirp upstream, which on a
  host-networked deployment is `http://host.docker.internal:7880` — an address
  no browser can resolve. The two were never distinguished because until now
  no endpoint of this module ever told a client where to dial.
  `LIVEKIT_CLIENT_URL` is the new name, and `stapel_video.W007` warns at boot
  when the fallback would hand out an unreachable one.

### Added — `POST /calls/{id}/token`, and the reason it is not a nicety

A media token is presented **again** on every full reconnect and nothing
re-mints it automatically. A meeting app raised its own join TTL from one hour to
six for exactly this, with the comment "the TTL is a hard ceiling on
reconnecting in a long meeting". So a short-lived call token would have
produced calls that connect, run perfectly, and then cannot come back from a
tunnel — a failure that reads as a network fault and is an expiry.
`CALL_TOKEN_TTL_SECONDS` is therefore 3600, and this endpoint lets a client's
Reconnect re-mint rather than replay. The credential's safety comes from what
it grants — one room, publish/subscribe, a room capped at two that ends — not
from a short clock.

### Changed — `participant_left` is now a composite builtin

`BUILTIN_WEBHOOK_HANDLERS["participant_left"]` points at
`stapel_video.webhooks.handle_participant_left`, which runs the presence write
and then ends the call. Composed inside the builtin rather than by
`register_webhook_handler`, deliberately: runtime registration outranks a
host's `WEBHOOK_HANDLERS` overlay, and a library must not win that argument
with its own host. A host replacing the entry replaces both behaviours, which
is the same bargain it always had.

`room_finished` gains a builtin too. It has arrived, passed the signature
check and been dropped on the floor since 0.6.0; a call needs it, because a
room the media server closes is a call that is over whether or not anybody's
`participant_left` survived.

### Changed — `DefaultLiveRoomsProvider` finds calls

It read `Room` rows, and a `Call` writes none — so it would have answered an
empty list for somebody who is on a call right now, and a `profile.changed`
rename would have reached every conference tile and no call tile, with nothing
raised and nothing logged. Exactly the symptomless wrongness that seam exists
to prevent, arriving through the default implementation.

### Added — the reconciler, and the grace window that keeps it from eating calls

`stapel_video.tasks.sweep_calls` (`video-call-sweep` in the beat schedule,
`manage.py video_sweep_calls` for cron, `stapel_video.W006` when a host drives
a schedule without it) does three things: expires rings past their deadline,
caps calls past `CALL_MAX_DURATION_SECONDS`, and closes accepted calls whose
room the media server reports as gone or short of two connections.

Correctness of the *answer* does not depend on it — any read of an overdue
ring transitions it first — so a misconfigured schedule means late thread
lines and late pushes, not calls that ring forever.

`CALL_CONNECT_GRACE_SECONDS` (30) exists because an accepted call is a promise
about two browsers that have not dialled yet: the token was handed over
milliseconds ago and the room is still empty, so a roster read at that instant
says "fewer than two" about a call that is starting normally. Without the
window the reconciler kills every call within one interval of it being
answered — a defect that presents as "calls hang up by themselves", with a
healthy webhook path and a green everything.

### Added — one live call per user, and an honest account of the race

The gate is a query over both parties inside the create transaction. The two
partial unique constraints on the model are a **backstop**: they cannot
express the cross-role case, because being the caller of one call and the
callee of another violates neither. The residual race — A rings B in the same
instant somebody rings A — leaves two rings, and `accept` re-runs the check so
at most one of them is ever answered. Written down here rather than implied,
so the next reader does not delete the query as redundant with the index.

### Added — the thread line

A finished call writes one system line into its conversation through
`CALL_THREAD_MESSAGE_FUNCTION` (`chat.post_system_message`), by name and never
by import. The body is a marker with its one argument —
`video.call.ended:188`, `video.call.missed`, `video.call.declined` — not
rendered text: a rendered string freezes one language and one duration format
into a row that outlives both. `client_msg_id` is the call's own id, so an
at-least-once redelivery writes one line.

**Named gap:** a chat message has no structured-parameter field, so the
duration rides in the body string. The marker keeps its meaning if such a
field arrives.

### Notes

- Six new error keys, and every refusal about a call the caller is not party
  to is **404** — on `accept`, `decline`, `hangup` and the token re-mint as
  well as on the read. A call id names two people and the conversation they
  are having; a 403 would confirm that a guessed id is a real one.
- Contract: 15 paths (was 8), 7 axes (was 3), 57 error keys. The `llms.txt`
  budget is raised to 8500 deliberately, with the argument in the Makefile.
- Migration `0004_call` is pure expand: one new table, nothing touched.
- Minor, not patch: new models, a new URL block, a new socket route and three
  new methods on the provider ABC.

## [0.10.0] — 2026-08-30

### Fixed — a merge is not a delete: the guest's call, and the meter, follow the survivor

This module knew half of an account's life cycle. `user.deleted` was answered
from the erasure protocol; `user.merged` — stapel-auth folding an anonymous
guest into an existing account when the guest signs in — was not answered at
all, and silence there is not neutrality, it is a wrong answer given quietly.

Two failures, one cause. `Room.created_by` and `RoomParticipant.user` are
`CASCADE`, so when auth deleted the absorbed guest row the call that visitor
had opened before signing in went with it — nothing raised, nothing retried,
and no erasure was ever requested for the rows. `ParticipantSpan` holds no FK
and so survived, which was worse: the meter kept counting one human as two
billable people, and double-counted the wall-clock overlap of the very call
they signed in during.

`stapel_video.actions.handle_user_merged` now carries all three onto the
survivor in one transaction:

- **`Room.created_by`** — plain rewrite; no constraint is scoped to the
  creator.
- **`RoomParticipant.user`** — deduplicated against `video_participant_uniq`
  first. Where both accounts hold a row in one room the survivor's own
  admission stays, with its status and role, and the guest's is dropped
  rather than reassigned into a constraint violation. Nobody is ejected by
  that drop: an admission is state, re-derivable by knocking again, while a
  live connection lives on the provider and in the meter — and the meter
  moves.
- **`ParticipantSpan.user_id`** — re-keyed.

**On re-keying the ledger,** which erasure deliberately refuses to delete.
The rule for this table is *scrub the person, keep the counters*, and a merge
serves that rule rather than breaking it. Every span keeps its room, its
scope, its instants and its duration: total metered time does not move by a
second, and no per-room or per-scope rollup changes. The only figures that
change are the ones counted *per person*, and they change toward the truth —
time is unioned per user precisely so that two devices are not two billable
people, and a guest promoted into an account was never two people either.
Refusing the re-key would not protect a closed period, it would knowingly
keep billing one person twice. A span already pseudonymized by an erasure
carries no original id, so the exact-id filter never matches it and it stays
erased; `video_span_uniq` is `(connection_id, joined_at)` and not
user-scoped, so no re-key can collide.

A guest who owns nothing here is a quiet no-op — the common case, and also
the at-least-once idempotency path. A guest whose only trace is metered time
is merged immediately without waiting on a user projection, because the meter
is a `CharField` with nothing to point at. A guest who owns rooms or
admissions while the survivor has no user row here yet raises
`MergeTargetNotReady`, which the comm layer turns into a redelivery:
returning success would let the outbox mark the event delivered and lose the
rooms for good. A malformed id is neither — it names no row and no
redelivery can fix it, so it is logged and dropped instead of replayed as a
poison pill (`UUIDField` raises `ValidationError`, which is not a
`ValueError`; both are caught).

### Changed — `stapel-core>=0.52.1`

Core 0.52.1 adds the `stapel_core.lifecycle.E001` system check (tag
`stapel_lifecycle`): an app that subscribes `user.deleted` and not
`user.merged` is a boot-time ERROR. This module's `user.deleted` subscriber
is a closure core registers on its behalf from `register_gdpr_owner`, and
core stamps it with this module's name so the pair is charged here rather
than to core — which is exactly what `tests/test_user_merged.py::
TestSubscription::test_the_lifecycle_pair_check_is_green` asserts. The floor
is raised so that gate can never be skipped for want of the check.

## [0.9.0] — 2026-08-26

### Fixed — the lobby socket speaks the fleet's wire, so the browser can hear it

The lobby was built, mounted, authenticated and **silent**. `consumers.py`
relayed bare `{"type": "lobby.waiting", …}` dicts; the browser client is built
on `@stapel/realtime`, whose `decodeFrame` requires the v1 envelope
`{v,type,stream,payload}` and **drops** anything else. So the shipped, tested
React lobby panel sat in its honest `offline` state while this module believed
it was announcing arrivals. Two halves of one seam, each green in its own test
suite — the defect lived in the gap, as they do.

Since 0.9.0 there is one wire shape in the fleet and this module does not own
any of it:

- **Stream** `video:lobby:<join_code>` — one room's lobby, ephemeral. The
  scope id is the join code because that is the only identifier this API
  addresses a room by; a stream keyed on the row id would make a browser
  holding a join code fetch the room to learn which socket to open.
- **Emitter** `stapel_core.comm.signal()`. The core builds the envelope, the
  substrate's transport forwards it verbatim, delivery is scheduled on commit.
- **Consumer** `stapel_realtime.EphemeralStreamConsumer`. Gone with the old
  implementation: this module's private close codes, its own membership guard
  wiring, its own fan-out. What is left is genuinely video's — the stream key,
  the `authorize()` gate (host or participant row, fail-closed on an unknown
  room), and the redaction below.
- **Signal types** `lobby.waiting` / `lobby.admitted` / `lobby.denied`,
  exported as `LOBBY_SIGNAL_TYPES`. Payload keys are unchanged
  (`participant_id`, `user_id`, `user_name`, `token`).

### Fixed — one guest's admit token no longer reaches every other guest

`lobby.admitted` carries a media credential for one person, and **every**
member of the room is on the lobby stream: the old group fan-out handed a
waiting stranger somebody else's token, which is a join to a call they were
never admitted to. The consumer now sends the token only to the socket whose
authenticated user the frame names, and strips it for everyone else — they
still learn the row changed. A client that missed its own frame re-`POST`s the
join and is re-admitted with a fresh token, so the credential stays
recoverable over REST, which is what makes withholding it safe.

### Changed — `stapel-core` floor raised to 0.44.2 (**the browser handshake**)

0.8.0 floored at `>=0.35.0`, and the WebSocket **cookie** branch lands in
0.44.2. A deployment could satisfy video's floor with a core that closes every
real browser handshake 4401 — a browser cannot set an `Authorization` header
on `new WebSocket()` — while a smoke test that sends one passes. That is the
chat incident verbatim, and this module's socket is on the same stack.

The origin guard ships with the cookie branch, because a cookie is ambient
authority and reading it without checking `Origin` is Cross-Site WebSocket
Hijacking. Declare the allowlist once in `STAPEL_REALTIME["ALLOWED_ORIGINS"]`
(or `STAPEL_WS_ALLOWED_ORIGINS`): core's cookie gate and the substrate's
`OriginGuard` read the same list, so the two guards cannot disagree.

### Changed — `stapel-realtime` is a base dependency; the extra is `[realtime]`

`stapel-realtime>=0.1.2,<1.0` — the stream keys, the envelope and the consumer
are all its. Importing it costs nothing without Channels. **Serving** the
socket is `pip install 'stapel-video[realtime]'`; `[channels]` remains as a
deprecated alias for one release. New `[test]` extra declares what the suite
needs (it drives a real `WebsocketCommunicator`).

### Added — `stapel_video.W005`: the half-configured lobby

`stapel_realtime` installed and `STAPEL_COMM["SIGNAL_TRANSPORT"]` unset means
the socket accepts clients and delivers nothing — a lobby that looks live from
every side but the guest's. A boot warning now, not a silence. Not having the
substrate at all is not reported: the lobby is complete over REST.

### Changed — the tests authenticate as a browser

`tests/test_consumer.py` was rewritten. It used to inject `scope["user"]` with
a stand-in middleware, which proved the membership guard and nothing about the
handshake that actually happens. It now drives the real stack —
`build_websocket_application()`, i.e. `OriginGuard` → `JWTAuthMiddlewareStack`
→ `URLRouter` — with a real minted JWT in a **cookie**, an `Origin`, and an
assertion that no `Authorization` header is present. Nothing is monkeypatched.
Arms: the browser handshake admitted; no cookie → 4401; a cookie from an
unlisted origin → 4403; an authenticated stranger → 4403; an unknown room →
4403; the exact v1 envelope key-by-key; cross-room isolation; token redaction
across two sockets; the socket refusing a client write; `hello` → `welcome`.
228 → **240 tests**.

### Breaking (pre-1.0: minor)

- `realtime.notify_lobby(join_code, message)` → `notify_lobby(join_code, type,
  payload)`; the type is validated against `LOBBY_SIGNAL_TYPES`.
- `realtime.lobby_group()` now returns the substrate's group name
  (`video.lobby.<code>`, derived from the stream key) rather than
  `video_lobby_<code>`. Reach for `lobby_stream()` unless you are writing a
  consumer.
- `consumers.LobbyConsumer` is an `EphemeralStreamConsumer`; a host that
  subclassed it for the old `_fanout` hook has none.
- Hosts must add `stapel_realtime` to `INSTALLED_APPS` and set
  `STAPEL_COMM["SIGNAL_TRANSPORT"] = "channels"` to keep a live lobby, and
  should replace a hand-written `ProtocolTypeRouter` with
  `build_websocket_application()`.

## [0.8.0] — 2026-08-24

### Fixed — the erasure answers its probe: stapel-video registers as a GDPR data owner

Found on a live stand: this module was a **declared** data owner that
answered no `gdpr.owner.probe`. Its `VideoGDPRProvider` was registered
in-process and its `user.deleted` handler really did erase, so a monolith
looked fine — and a fleet's owners-health said `video: alive=false` forever,
and every erasure request waited on this owner until it timed out. Liveness
is answered by the subscriber that erases, and there was none to answer.

`apps.ready()` now hands one callable to `stapel_core.gdpr.register_gdpr_owner`
and core subscribes the whole protocol: `gdpr.erasure.requested` ->
`gdpr.section.erased` (deterministic `receipt_id`, receipt emitted inside the
erase's transaction), `gdpr.owner.probe` -> `gdpr.owner.alive` from the same
module, and the deprecated `user.deleted`. **No protocol code is written
here.**

- **Owner** `video` (= `VideoGDPRProvider.section`), **subject types**
  `["account"]` — `scope_key` and `room_key` are opaque host-computed
  strings, not workspace or meeting ids a scoped erasure could match on.
- **Counts** `{rooms, participations, presence_spans}`. **The erasure
  discipline is unchanged**: rooms the subject hosted are hard-deleted
  (cascading to their participant rows), their admissions to other people's
  rooms are removed, and the meter is **pseudonymized, not deleted** —
  `presence.pseudonymize_user` rewrites `ParticipantSpan.user_id` to the
  stable keyed digest it always did, so a closed reporting period counts the
  same seconds and one subject stays one subject. `presence_spans` counts
  rows **touched**: the receipt means "made unattributable", not "deleted".
  `ParticipantSpan` semantics are untouched by this release.
- Idempotent — a redelivery receipts its zeroes (a span already carrying an
  `erased:` id is never pseudonymized twice) and mints the same `receipt_id`.
- New `stapel_video/erasure.py`: `OWNER`, `SUBJECT_TYPES`,
  `erase_subject(subject_type, subject_key, workspace_id=None)`. The
  in-process provider and all three subscribers reach this one counted
  function, so a monolith and a fleet erase the same rows the same way.

### Removed — `stapel_video.actions.handle_user_deleted`

**Breaking** (pre-1.0: minor = breaking) for anyone importing that handler
directly. The signal is still consumed — by the subscriber
`register_gdpr_owner` installs, running the same `erase_subject("account",
…)` — and it now also emits the `gdpr.section.erased` receipt the old handler
never sent. Two handlers for one signal is two erasures to keep in step.
`handle_profile_changed` is untouched.

### Changed — `stapel-core` floor raised to 0.35.0

`stapel_core.gdpr.register_gdpr_owner` exists only in 0.35.0.

### Added — comm contracts for the protocol

`schemas/consumes/gdpr.erasure.requested.json`,
`schemas/consumes/gdpr.owner.probe.json`, `schemas/emits/gdpr.owner.alive.json`,
`schemas/emits/gdpr.section.erased.json`. `schemas/consumes/user.deleted.json`
loses its `format: uuid` on `user_id` — a host's user pk is an integer as
often as a UUID, and the erasure takes both spellings as they come.

No new settings; `CONFIG.MD` is unchanged.

## [0.7.0] — 2026-08-23

### Added — the dimension the meter did not have: `scope_key`

0.6.0 could answer "how long was this person in calls" and "how long was this
room in use". It could not answer **"how long did the people in THIS workspace
talk"** — there was no tenant on a span, so a host wanting that number had two
choices, and both were bad: join the span table to its own rooms and
re-implement the union arithmetic beside the table that already owns it, or
read the instance-wide export and filter. The first produces a second answer
to "how long was this person present" that nobody reconciles against the
invoice until a customer disputes it; the second cannot be shown to a
customer at all.

**`ParticipantSpan.scope_key`** is that dimension: an opaque, host-chosen
partition key (`null`, never `""` — a host that partitions nothing writes no
scope, and an empty-string scope would be a tenant the report invented).
Migration `0003` is pure expand — one nullable column and one
`(scope_key, joined_at)` index, no data touched.

It arrives on the **join grant**, because that is the only moment the answer
is in the process: a `participant_joined` webhook names a room and a person
and never says which tenant the room belongs to, and the code that minted the
token is the one that knew. `mint_join_token(..., scope_key=...)` puts it in
the provider's per-connection metadata, the provider echoes it back on every
webhook and every roster read, and the presence writer copies it onto the
span. The sweeper's repair path reads the same echo, so a span it opens for a
lost `participant_joined` is not the one unscoped row in a tenant's month.

Only rows the ingest **creates** are stamped. The span is append-only, and a
redelivery carrying a different scope must not silently move a recorded stay
from one tenant's invoice to another's.

### Added — `manage.py video_backfill_scope --resolver <dotted path>`

History is the host's to place: a span holds an opaque `room_key`, and which
partition that room belonged to is a fact this library has never been told. So
the backfill takes the host's callable (`room_key -> scope_key | None`) and
runs it over the spans that have no scope, batched.

Idempotent and resumable by construction rather than by bookkeeping — the
population is *defined* as `scope_key IS NULL`, so every stamped row leaves
it: a crashed run resumes exactly where it stopped and a second full run does
nothing. A resolver answering `None` leaves those spans unscoped (some rooms
genuinely belong to no tenant) and the count is reported, because a resolver
pointed at the wrong table answers `None` for everything too.

### Added — `video.presence.usage_rollup` / `usage_rollup_by_month`

One partition's window, one row per person: `presence_seconds`, `rooms`,
`connections`, `first_seen`, `last_seen`. Deliberately the **same code path**
as `presence.aggregate` (`_clip` / `_merge_intervals`), because two
implementations of "how long was this person present" is two numbers.
`rooms` counts distinct `room_key`s, not spans — somebody who reconnected nine
times to one call attended one call, and the reconnects are reported
separately as `connections` so a support question has an answer in the data.

`usage_rollup_by_month(scope_key, months, tz)` cuts that into calendar months
**in the caller's zone**, newest first. Boundaries are LOCAL midnight, so a
month crossing a daylight-saving change is genuinely 743 or 745 hours: a
report titled "March" must neither swallow the hour that belongs to April nor
drop the one that belongs to March. The stored instants never move, so the
same spans re-cut into another zone's calendar without a migration. An empty
month is present with `users: []` — "no calls" and "this row failed to load"
must not look the same. `months` is clamped to 36, because the walk is linear
in every bucket and the parameter is reachable from a query string.

### Added — `GET /video/api/v1/scopes/{scope_key}/usage/`, gated on a mandate in that scope

`?months=6&tz=Europe/Berlin`, or `?month=YYYY-MM` for one. **Not `IsStaff`**:
the audience is a workspace's own owner or admin reading their own people's
minutes, and a staff gate would mean the only accounts able to see a
customer's numbers belong to the vendor.

Two gates, in order. First `HasWorkspaceMandateIfScoped` — the same core gate
stapel-calendar 0.5.0 put on its by-id reads: anonymous refused everywhere,
the guest state refused where it exists, a standalone deployment admitted, and
"could not ask" answered **503** rather than as a verdict about the caller.
Then the per-scope question, which nothing in core can answer: the caller must
hold `STAPEL_VIDEO["USAGE_MANDATE"]` (default `video.usage.read`) **in the
scope named in the URL**, resolved through the workspaces access registry.
Holding a mandate *somewhere* is not authority over a workspace id somebody
typed into a URL.

The refusal is **404, uniformly** — the same answer for a scope that does not
exist, one that belongs to somebody else, and one with no calls the caller may
not see. A 403 would confirm that a guessed tenant id is real, and the key
here *is* the host's tenant id. A scope the caller may read with no calls in
it is a 200 with empty months: once the registry has said yes, "no calls" is a
real answer and must not read as a permissions bug.

Declared `stapel_anonymous_access = ANONYMOUS_DENIED`; throttled from this
module's own namespace (`USAGE_THROTTLE`, `60/min`, scope
`video-scope-usage`) rather than by writing into the project's
`DEFAULT_THROTTLE_RATES`. Rows carry user **ids** — this library never learns
anybody's display name, and the host resolves it from the roster it has.

### Breaking (pre-1.0: minor = breaking)

- **`VideoProvider.mint_join_token` gains a `scope_key` kwarg.** An
  out-of-tree provider must accept it — the library's own call site passes it
  — and should echo it back in `parse_webhook` / `list_participants`, or every
  span that provider produces is unscoped and the usage read reports an empty
  workspace. The shipped LiveKit provider and the test fake carry it.
- **`ParticipantSpan` gains a column** (migration `0003`, additive) and
  `video.presence.spans_export` rows gain `scope_key`. A reader keyed on the
  existing fields is unaffected.
- New system check **`stapel_video.E011`**: `USAGE_AUTHORIZER` unimportable or
  not callable.

### Configuration

| Key | Default | What |
|---|---|---|
| `USAGE_MANDATE` | `video.usage.read` | capability required **in the scope asked about** |
| `USAGE_AUTHORIZER` | `…usage.staff_only_authorizer` | the gate where there are no workspaces to ask |
| `USAGE_THROTTLE` | `60/min` | rate for the `video-scope-usage` throttle scope |

The llms.txt budget rises 5000 → 6000: six new surface entries, two new comm
Functions and a new seam, raised deliberately rather than by compressing the
intent lines an agent reads to avoid rebuilding a mechanism that exists.

## [0.6.0] — 2026-08-22

### Added — presence metering: the media server stops being the only one who knows

A room was joinable, recordable and observable, and how long anybody spent in
one was recorded nowhere. Not lost — never measured. `RoomParticipant` looks
like it holds the answer and does not: it is unique per (room, user) forever,
its `joined_at` is the first knock of a lifetime, and a grace-window return
sets `left_at` back to NULL, physically destroying the interval that just
ended. State and history are different tables, and only one of them can be
summed.

**`ParticipantSpan`** is the new one: `(room_key, user_id, connection_id,
joined_at, left_at, close_reason)`, one row per connection's stay, append-only
— a closed span is never reopened or restated, so a product's grace-window
policy cannot silently rewrite a billing period. No ForeignKeys: `room_key` is
opaque (a host that kept its own Room model meters through the same table) and
`user_id` is a `CharField`, so erasure is a decision rather than a cascade.

Three writers, in descending order of trust: the provider's
`participant_joined` / `participant_left` webhooks, the sweeper, and the
host's explicit `presence.close_spans_explicitly` (a leave button). Ingest is
idempotent on `(connection_id, joined_at)` — **the provider's own join
timestamp, never our receipt time** — so at-least-once, out-of-order delivery
cannot double-count anybody, and a `participant_left` that overtakes its
`participant_joined` materializes the whole closed span by itself.

### Fixed — `parse_webhook` was throwing away everything that was not a recording

It collapsed EVERY event into four egress keys, so `participant_joined`,
`participant_left` and `room_finished` arrived at the URL, passed the
signature check, and were dropped on the floor. The media server is the only
witness of a departure that survives a closed laptop, a killed tab or a dead
network — a browser sends nothing in exactly the cases a naive meter bills
forever — and the normalizer was discarding it.

`parse_webhook` now returns the whole normalized event: `event`, `event_id`,
`event_ts`, `room`, `participant` (with the identity decomposed into
`user_id` + `connection_id` by the provider that invented the convention in
`mint_join_token`), plus the original four keys unchanged. Additive: the
recording path is byte-identical and its tests were not touched.

### Added — `WEBHOOK_HANDLERS`, a merge registry, replacing `if egress_ended`

Dispatch was a hardcoded branch, so the only way to react to a second event
was to fork the ingress or terminate the webhook in product code and
re-implement signature verification there — the same fork by two routes. It is
now the fleet's standard three-layer merge (`BUILTIN_WEBHOOK_HANDLERS` ←
`STAPEL_VIDEO["WEBHOOK_HANDLERS"]` ← `register_webhook_handler`), `None`
tombstones a builtin, and a broken entry is `stapel_video.E010` at boot rather
than a 500 on a live webhook. An event nothing handles stays a quiet 200: a
4xx would make the provider retry a delivery that was perfectly correct.

### Added — `list_participants` on the provider contract, and a sweeper that uses it

A webhook stream is at-least-once, which also means at-most-eventually: one
dropped `participant_left` is a span with no end and a number that grows
without bound, and no care in the ingest path can see a missing event. The
repair needs a second, independent reading of the room, so the reading is a
capability of the seam — a private method on one vendor's class is how a host
ends up importing the vendor SDK (SWAP004).

`presence.sweep_open_spans` confirms the connections the provider still
reports, closes the zombies **at their last confirmed moment** (bounding the
error to one sweep interval, not to however long until somebody looked), and
opens spans for live connections whose join webhook never arrived — the one
failure mode that is otherwise completely silent. `stapel_video.W003` fires
when a host drives a beat schedule with no entry for it.

### Added — three Query-Functions, raw seconds only

| Function | Answer |
|---|---|
| `video.presence.aggregate` | unioned presence seconds for one person or one room over a period |
| `video.presence.spans_export` | `{rows, cursor, total}` — the raw spans |
| `video.presence.pairs_export` | `{rows, cursor, total}` — `(user_a, user_b, room_key, co_presence_seconds)` |

- **Union, never sum.** A person on a laptop and a phone was present once.
  Billing a second device as a second human is not a number anybody can
  defend to the customer holding the invoice.
- **No threshold, anywhere.** "More than 15 minutes counts" is the consumer's
  policy and is revised per customer; an export that had already dropped the
  short overlaps could not answer the revised question. Anonymous guests are
  ordinary people here for the same reason — excluding them would price a
  product by how few accounts a customer bothers to create.
- **`{rows, cursor, total}`, never `{items}`.** Core's snapshot reader looks
  for `rows` by name; an items-shaped answer rebuilds a consumer's projection
  to EMPTY and reports success doing it.

`pairs_export` is quadratic in a room's distinct attendees (a co-presence
matrix has N²/2 cells: 435 pair evaluations for a 30-person meeting, ~125k for
a 500-person webinar). Rooms are the batch boundary, so memory stays
proportional to one room.

### Added — retention, GDPR, and the jobs that make them real

- `PRESENCE_SPAN_RETENTION_DAYS` (400 — a year of reporting plus slack),
  `manage.py video_purge_spans`, and `stapel_video.W004` when a beat schedule
  has no entry for it. Keyed on `joined_at`, so a span still open past the
  horizon goes too: that is a row the reconciler never reached, not a very
  long call. This module keeps no rollup table on purpose — the aggregate is
  computed from spans every time, which is the only way it stays correct
  while the sweeper is still closing yesterday's zombies.
- `get_video_beat_schedule()` wires both jobs; celery stays optional, and both
  are plain callables with management-command forms.
- **Erasure pseudonymizes the meter instead of deleting it.** A span holds no
  text to scrub, so what is personal about it is the `user_id` column; it
  becomes a keyed digest, which removes the person and leaves the counters,
  distinct counts and pair overlaps exactly where they were. Deleting the rows
  would silently restate closed reporting periods — and the question the
  export answers is "who was in a call during the period", not "whose account
  still exists".
- `ParticipantSpan` is read-only in the admin: a meter summed into an invoice
  is not a table a staffer edits by hand.

### Notes

Migration `0002_participantspan` is pure expand — one CREATE TABLE, no column
dropped, no row rewritten. A deployment that never turns the provider webhooks
on simply keeps an empty table. `docs/llms.txt` moves to a deliberate
5000-token budget (the stapel-calendar precedent) rather than compressing the
new surface entries into clauses.

## [0.5.1] — 2026-08-16

### Fixed — E009 measured configuration where it meant to measure a hole

0.5.0's new `stapel_video.E009` refused boot for any multi-tenant deployment
still on the shipped `DefaultScopeProvider`. It did not ask the one question
that decides whether that provider decides anything: **is this module's URL
surface mounted here?**

A host that owns its own rooms installs stapel-video for its provider seam and
its subscribers and never mounts the views. `get_scope_provider` has exactly two
call sites — `RoomCreateView.post` and `_should_auto_admit`, reached only from
`services.join_room` via `JoinView` — both behind that surface. With the surface
unmounted, nothing routes to either, and the only way to satisfy the Error is a
provider that provably never runs. A meeting app's sandbox backend spent the
afternoon down on exactly this.

`check_scope_provider` now passes `surface_mounted` to core, which degrades the
finding to `stapel_video.W002` with its own sentence: configured open, consulted
by nothing today, and that changes the day you mount it. Warning rather than
silence, because a URLconf walk cannot see a host calling `services.join_room`
from its own Python.

The asymmetry was inside this file: `E008` was already gating on the same walk
and passing. It now shares the measurement instead of a copy of it.

### Changed — the URLconf walk moves to core; floor raised to 0.30.0

`_video_urls_mounted` delegates to `stapel_core.django.mounts.module_urls_mounted`.
Every module shipping a scope seam asks the same question, so the mechanism
belongs one layer down rather than re-copied per library.

## [0.5.0] — 2026-08-16

### Security — a trusted scope member is not merely an account holder

Admission was decided *after* the `Participant` row was written, so the row the
caller had just created was part of the evidence for letting them in. The row
is not the bug; consulting it first was. Admission is now decided before
anything is written, from the scope seam.

- `ScopeProvider.is_member` answers the third principal state
  (`stapel_core.django.scope`): a registered account holding no mandate
  anywhere is not a member of the room's scope. `MandateUnavailable` (503) is
  the answer for "could not find out" — a lookup that failed is not a
  membership that was proven.
- Participant identities and `scope_key` are gated behind
  `error.403.video_not_room_participant` (`ERR_403_NOT_ROOM_PARTICIPANT`).
  Who else is in the room, and which tenant the room belongs to, were readable
  by anyone who could name the room.
- New system checks for the shipped single-scope default carrying a
  multi-tenant host.

**Breaking**: a host whose provider answered `is_member` permissively, or
returned `False` where it meant "lookup failed", changes behaviour — raise
`MandateUnavailable` for the latter. Guests who could previously join a room
by holding an account are refused.

### Changed — `stapel-core` floor raised to 0.27.0

`django/scope.py` — `MandateScopeMixin` and `check_shipped_scope_provider` —
exists only in 0.27.0.

## [0.4.1] — 2026-08-15

### Changed — `stapel-core` floor raised to 0.26.0

`docs/errors.json` carries an `owner` per entry, and only stapel-core 0.26.0
emits it. The floor lagged behind, so a consumer resolving an older core
regenerated an artifact without `owner` and the drift gate went red — the
field was declared but never required. The floor now matches the artifact
that is committed.

## [0.4.0] — 2026-08-09

The seam a product can adopt without forking the provider, and the reload ghost
nobody ever catches in the act.

0.3.0 made a rename reach a live call — but only for a host that runs *this
module's* rooms, because the subscriber read this module's tables directly. A
product with its own meeting model (invitations, pin codes, calendar series)
could buy the capability and not the calling of it, which is the defect class
this whole path exists to close.

- **`LIVE_ROOMS_PROVIDER`** — new seam (`live_rooms.py`), same §8.1 dotted-path
  shape as `VIDEO_PROVIDER`/`SCOPE_PROVIDER`. Exactly one method,
  `live_rooms_for_user(user_id) -> [provider_room_ref]`; the default reads this
  module's own tables. `actions.handle_profile_changed` queries the seam
  instead of importing the models, so a host with its own rooms writes a
  ~20-line adapter and gets the rename.
- **`stapel_video.E008`** — the seam's own failure mode, closed at boot. If
  `stapel_video` is installed, the seam is at its default, and this module's
  URLs are not mounted, then nothing in that deployment can ever write what the
  default reads: the subscriber answers "no live rooms" for everybody, forever.
  Empty-because-unconfigured is indistinguishable from
  empty-because-nobody-is-on-a-call, so this is a measurement of the wiring,
  not a name check — a hard system-check error naming both remedies. A
  correctly adapted host passes without knowing it exists.
- **Stable connection identity** — `mint_join_token` takes an optional
  `client_session_id`, and the join/create endpoints, their request DTOs and
  serializers carry it end to end. Random-per-connection identity is not
  cosmetic drift: every page reload arrives at the vendor as a stranger, so the
  pre-reload connection sits there as a ghost tile until the vendor's own
  disconnect timeout — for every adopter, on every reload. Reconnecting under
  the same identity makes LiveKit evict the stale connection on sight. Callers
  that send nothing keep the random suffix, so two real devices still get two
  identities.
- **`mint_join_token` takes `user_avatar`** and the LiveKit provider always
  writes participant metadata as JSON, even when the avatar is empty — never
  "sometimes absent". `rename_participant` already echoed metadata back so a
  rename could not erase an avatar; until now nothing could set one.
- **`remove_participant`** on the contract — the kick counterpart of
  `rename_participant`, same ListParticipants + per-identity shape, and both
  now share one matcher (`{user_id}_` prefix, separator included, both identity
  forms). A rename that finds a connection a kick does not is a defect waiting
  to be read side by side.
- **`get_room_metadata` / `update_room_metadata` / `probe_reachable`** on the
  contract, implemented for LiveKit. Every provider capability a product
  actually uses now has an upstream home — which is what makes the fleet ban on
  direct `livekit` imports outside `stapel_video` (SWAP004, `stapel-swap-lint`)
  enforceable rather than aspirational.

Compatibility: `VideoProvider` subclasses outside this repo must widen
`mint_join_token` with the two new optional parameters. Everything else is
additive.

## [0.3.0] — 2026-08-09

A rename now reaches a call that is already running.

The display name travels inside the join token, so it is frozen at the instant
a connection was made. Every other reader of a name re-reads it and is correct
as soon as the write commits; a video tile keeps rendering whatever it was
handed at join. The symptom is not a broken feature — it is one person's tile
showing an old name while everyone else looks right, because everyone else
happened to reconnect after the write.

- `VideoProvider.rename_participant(provider_room_ref, user_id, user_name)` —
  new seam method, the counterpart to `mint_join_token`. Default
  `NotImplementedError` like the egress trio, so a token-only backend stays
  valid.
- `LiveKitProvider` implements it over the RoomService twirp API
  (`ListParticipants` + `UpdateParticipant`): it updates **every** connection
  the user holds in the room (one person on two devices is two identities),
  echoes the participant's metadata back so a rename cannot erase an avatar,
  and is idempotent under at-least-once redelivery.
- The module consumes **`profile.changed`** (published by stapel-profiles on
  every write to the canonical name, including the roster-side correction an
  owner makes through stapel-workspaces) and pushes the new name into every
  live room the person is in. Installing the module is enough — there is no
  host-side wiring to remember.

## [0.2.5] — 2026-08-02

Packaging/docs catch-up, no behavior change:

- CI tests the Python the stand actually runs.
- Contract documents ship in the wheel (`package-data`) (#184).
- Badge canon + Python 3.14 classifier.
- `docs/llms.txt` — the fifth contract artifact (badge-canon §3), emitted
  by `stapel_tools.llms_txt` and checked by the `make contract-check`
  drift gate.

## [0.2.3] — 2026-07-17

Fix-up #2: 0.2.2's regen still baked the old version into
`docs/capabilities.json` (`make contract` ran before the version bump
landed). Re-ran with 0.2.3 already in `pyproject.toml`; verified match,
suite green.

## [0.2.2] — 2026-07-17

Fix-up: 0.2.1's CI/publish failed on contract drift — `docs/capabilities.json`
embeds the package version and wasn't regenerated for the 0.2.1 bump.
Regenerated via `make contract`; no other diff.

## [0.2.1] — 2026-07-17

Fleet follow-up to stapel-core 0.12.0 (legacy shim sweep). No source
changes needed. Full suite green against core 0.12.0.

### Changed
- `stapel-core` dependency ceiling `<0.12` → `<0.13`.

## [0.2.0] — 2026-07-17

### Removed
- Deprecated `default_app_config` marker (and its `__all__` export) from
  `stapel_video/__init__.py` — obsolete since Django 3.2, removed in Django 4.0;
  `VideoConfig` is auto-discovered from `apps.py`.

## [0.1.2] — 2026-07-17

### Changed
- `stapel-core` ceiling raised `>=0.10,<0.11` → `>=0.10,<0.12` (core 0.11
  fleet re-pin: default bus, nav, config-checks, error params/language —
  additive for modules). Contract artifacts regenerated (version bump);
  suite green with `livekit`/`channels` extras installed.

## [0.1.0] — 2026-07-10

Initial alpha.

### Added
- `Room` / `RoomParticipant` models with `abc-defg-hij` join codes, an
  access-level admission model (`public` / `scope_trusted` / `restricted`) and a
  lobby switch.
- `VideoProvider` seam (ABC) with a lazy-loading `LiveKitProvider` behind the
  `[livekit]` extra: mint join token, create room, start/stop recording egress,
  verify webhook.
- REST API: room create/info/join, anchor-paginated participants, host lobby
  admit/deny, and a signed provider webhook ingress.
- Realtime lobby `LobbyConsumer` over Channels (optional `[channels]` extra) on
  the stapel-core JWT channels middleware.
- Recording *seam*: `video.egress_ended` comm emit (no pipeline, no
  stapel-recordings import).
- `SCOPE_PROVIDER` seam (scope_key resolution + `scope_trusted` membership).
- Contract quartet (`docs/{schema,flows,errors,capabilities}.json`) with three
  CTO-facing axes: `VIDEO_PROVIDER`, `DEFAULT_ACCESS_LEVEL`,
  `DEFAULT_ADMIT_REQUIRED`.
- GDPR: `user.deleted` erases created rooms and participations.
