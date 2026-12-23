"""Video provider contract (ABC) — the one seam a video vendor plugs into.

Generalized from a production LiveKit integration. ``mint_join_token`` and
``create_room`` are the mandatory core (every backend must issue join tokens
and name its media room). Everything else — the live-connection pair
(``rename_participant`` / ``remove_participant``), the room-metadata pair, the
health probe, the recording-egress trio and ``parse_webhook`` — has a default
``NotImplementedError`` body rather than being abstract, so a token-only
backend (or a test fake that only exercises admission) stays valid.

The optional half is not decoration. Every method here addresses a LIVE
connection or the running media room, and only the provider can: it invented
the identity convention in ``mint_join_token``. A capability missing from this
contract is a capability the product has to reach the vendor SDK for directly
— which is how a provider layer gets forked in the first place.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


class VideoProviderError(Exception):
    """Provider-side failure (bad response, transport error, bad webhook)."""


#: The key a provider stashes the grant's ``scope_key`` under in whatever
#: per-connection metadata blob it echoes back (LiveKit: the token metadata
#: JSON). Declared on the ABC, not inside one vendor's class, because the
#: WRITER (``mint_join_token``) and the READER (``parse_webhook`` /
#: ``list_participants``) are two methods that must agree on one string —
#: a constant one implementation owns privately is a constant the next
#: implementation gets subtly wrong, and the symptom is a whole tenant's
#: usage silently reading as unscoped.
METADATA_SCOPE_KEY = "stapel_scope_key"

#: The key the token's user id is stated under, in the same blob. The identity
#: carries the id too, but only joined to the session with a separator an id may
#: itself contain.
METADATA_USER_ID = "stapel_user_id"


class InvalidMediaToken(VideoProviderError):
    """The token is not one this deployment signed for a join, or has expired."""


@dataclass(frozen=True)
class MediaGrant:
    """What a verified media token says: who may join which room.

    Attributes:
        room: The room name the token is for.
        identity: The connection identity, as the media server knows it. Opaque.
        user_id: The person, or None for a token that does not state one: minted
            before 0.16.0, or its metadata was overwritten since. Compare with
            :meth:`belongs_to`, which serves both.
        kind: ``standard`` for a connection made with a join token; ``egress``,
            ``ingress``, ``agent``, ``sip`` (a person on a phone) or another name
            for one the media server let in itself.
    """

    room: str
    identity: str
    user_id: str | None = None
    kind: str = "standard"

    def belongs_to(self, user_id) -> bool:
        """Is this grant *user_id*'s?

        Without a stated user the identity is compared with the given id, never
        cut up to guess one. Two ids of which one is the other plus an
        underscore can then both match.
        """
        if self.user_id is not None:
            return self.user_id == str(user_id)
        return identity_belongs_to(self.identity, user_id)

    @property
    def connection_id(self) -> str | None:
        """The session part of the identity; None when no user is stated."""
        if self.user_id is None:
            return None
        return _connection_of(self.identity, self.user_id)


#: The ``kind`` of a connection made with a join token. Only these are judged by the
#: media boundary: the media server or the host's backend let the others in.
STANDARD = "standard"

#: The kinds nobody is behind. Everything else is somebody: a ``sip`` participant
#: is a person on a phone.
NOT_PEOPLE = ("egress", "ingress", "agent")


def is_person(participant: dict | None) -> bool:
    """Is there somebody behind this participant of a webhook or a roster?

    Decides who is metered and whose leaving can end a call. A provider that does
    not report a kind reports people.
    """
    return (participant or {}).get("kind") not in NOT_PEOPLE


def may_name_a_longer_id(identity: str, known: int) -> bool:
    """Could this ``{user_id}_{session}`` belong to a user id of more than
    *known* characters? Never where an id cannot contain the separator (numbers,
    UUIDs)."""
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError

    key = get_user_model()._meta.pk
    head = identity.rpartition("_")[0]
    while len(head) > known:
        try:
            if str(key.to_python(head)) == head:
                return True
        except ValidationError:
            pass
        except Exception:
            return True  # a key of the host's that cannot be asked
        head = head.rpartition("_")[0]
    return False


def identity_belongs_to(identity: str, user_id) -> bool:
    """Was this identity minted for *user_id*? The separator is part of the
    comparison, so user 1 never matches user 12."""
    user_id = str(user_id)
    return identity == user_id or identity.startswith(f"{user_id}_")


def _connection_of(identity: str, user_id: str) -> str:
    return identity if identity == user_id else identity[len(user_id) + 1:]


def stated_user(identity: str, value) -> str | None:
    """The user id a connection's metadata states, if the identity bears it out.

    A participant may be allowed to rewrite its metadata but never its identity,
    so a stated id the identity does not begin with is ignored.
    """
    if not isinstance(value, str) or not value:
        return None
    return value if identity_belongs_to(identity, value) else None


class VideoProvider(ABC):
    """A pluggable video-conferencing backend for rooms."""

    @abstractmethod
    def create_room(self, join_code: str, *, scope_key: str = "") -> str:
        """Provision (or lazily name) the media room for ``join_code``.

        Returns the opaque ``provider_room_ref`` stored on the Room — the
        provider's own room name/id the join token is later scoped to. Raise
        :class:`VideoProviderError` on failure.
        """
        raise NotImplementedError

    @abstractmethod
    def mint_join_token(
        self,
        provider_room_ref: str,
        user_id,
        user_name: str,
        user_avatar: str = "",
        client_session_id: str | None = None,
        scope_key: str | None = None,
        *,
        can_publish: bool = True,
        can_subscribe: bool = True,
        can_publish_data: bool = True,
        can_publish_sources=None,
        can_update_own_metadata: bool = False,
    ) -> str:
        """Return a signed token letting ``user_id`` join ``provider_room_ref``.

        The five keyword-only permissions say what the seat may DO, and they
        are stated rather than inherited from whatever a vendor SDK's grant
        object happens to default to (0.12.0). The defaults are the ordinary
        meeting seat: publish, subscribe, and the data channel an in-call chat
        rides. ``can_update_own_metadata`` defaults to ``False`` because the
        metadata blob is where the avatar and the reporting ``scope_key``
        live — a participant that may rewrite it can re-tag its own airtime.
        ``can_publish_sources`` is the vendor's own source vocabulary (LiveKit:
        ``camera``/``microphone``/``screen_share``/``screen_share_audio``),
        ``None`` meaning "every source this provider allows".

        The name travels INSIDE the token, so it is frozen at mint time. A
        provider that can push a later correction into a room the person is
        already sitting in implements :meth:`rename_participant`; see its
        docstring for why that is not optional in practice.

        ``user_avatar`` is the picture the other clients render next to the
        name. It rides along the same one-way trip the name does, which is why
        :meth:`rename_participant` has to carry it back out untouched — a
        mechanism that guards a field nothing can set is a mechanism guarding
        nothing.

        ``client_session_id``, when the caller supplies one, makes the
        connection identity DETERMINISTIC for that tab or device instead of random.
        The identity is the only handle a provider has on a connection, so a
        fresh random one per connect means a page reload arrives as a
        *stranger*: the pre-reload connection is still seated, and the vendor
        can only reap it on its own disconnect timeout. Meanwhile the tile is
        real, silent and duplicated — for every adopter, on every reload. It
        heals itself a minute later, which is exactly why nobody ever catches
        it in the act. Reconnecting under the SAME identity makes the vendor
        evict the stale connection the instant the new one lands. Callers that
        pass nothing keep the random suffix, so two genuine devices under one
        user id still get two identities.

        ``scope_key`` (0.7.0) is the reporting partition the host wants this
        stay counted under — a workspace id, a tenant, whatever it
        partitions; opaque here. It travels the same one-way trip the name and
        the avatar do, and for the same reason: **the grant is the only place
        the answer is known**. A ``participant_joined`` webhook names a room
        and a person, and nothing in it says which tenant that room belongs
        to; the process that minted the token is the one that knew. So the
        provider carries it in the connection metadata and echoes it back in
        :meth:`parse_webhook` / :meth:`list_participants` under the same key,
        and the presence writer copies it onto the span.

        ``None`` — the default — means "this host partitions nothing", and is
        written to the span as NULL rather than as an empty scope.

        This kwarg is the 0.7.0 breaking change to the contract: an
        out-of-tree provider must accept it (and should echo it) or the
        library's own call site raises ``TypeError``.
        """
        raise NotImplementedError

    def rename_participant(
        self, provider_room_ref: str, user_id, user_name: str
    ) -> int:
        """Push ``user_name`` onto ``user_id``'s LIVE connections in a room.

        The counterpart to :meth:`mint_join_token`, and the reason it exists:
        the display name is a claim inside a signed token, so every connection
        carries the name that was canonical at the instant it was minted. A
        rename that lands while the person is connected reaches the database
        and every REST reader immediately and reaches that person's video tile
        never — until they happen to reconnect. Reconnects are invisible to
        the people watching, which is what makes the defect read as "one
        person's tile is wrong": everyone who reconnected after the write
        looks correct, and whoever held one socket looks stale.

        The provider owns this because the provider owns the identity
        convention it invented in ``mint_join_token`` — a caller cannot
        address a connection it never named. Implementations map ``user_id``
        to their own live connections and return how many they updated; ``0``
        is the ordinary answer for someone who is not in the room, not a
        failure. Raise :class:`VideoProviderError` on transport failure.

        Default ``NotImplementedError``, like the egress trio: a token-only
        backend stays valid. ``actions.handle_profile_changed`` treats it as
        "this provider cannot push renames" and says so once, rather than
        pretending the rename arrived.
        """
        raise NotImplementedError

    def remove_participant(self, provider_room_ref: str, user_id) -> int:
        """Disconnect every live connection ``user_id`` holds in a room.

        The kick counterpart of :meth:`rename_participant`, and it is here for
        the same reason: the caller cannot address a connection it never
        named. One person is N live identities (laptop, phone), so a kick that
        removes one of them is not a kick. Returns how many connections were
        disconnected; ``0`` — nobody of that user was in the room — is an
        ordinary answer, not a failure. Raise :class:`VideoProviderError` on
        transport failure.

        It stores nothing, so somebody disconnected this way may connect again.
        For a room of this module call ``services.remove_participant``. A user id
        never matches a neighbour's that begins the same: compare
        :attr:`MediaGrant.user_id`, not a prefix of the identity.

        Hosts reach this through their own kick/eviction paths (a host
        removing a guest, a membership revoked upstream). It lives on the
        contract rather than in a host helper because a host helper is a fork
        of the provider by another name: the moment it exists, the vendor SDK
        is imported in product code again and the next capability lands there
        too.
        """
        raise NotImplementedError

    # ── 1:1 calls (0.11.0) ─────────────────────────────────────────────

    def ensure_call_room(
        self,
        provider_room_ref: str,
        *,
        max_participants: int = 2,
        empty_timeout_seconds: int = 60,
        metadata: dict | None = None,
    ) -> str:
        """Provision a room that physically cannot hold more than two people.

        The difference from :meth:`create_room` is the cap, which costs a round
        trip where ``create_room`` costs none: a grant can be copied, and the media
        server refuses the third connection. It holds for the room made here. After
        :meth:`delete_room`, a media server that creates rooms on join makes an
        uncapped one.

        ``empty_timeout_seconds`` is how long the provider keeps the room
        alive with nobody in it. It is short on purpose: a call room outlives
        its call by exactly the time it takes the second party to reconnect.

        Returns the ``provider_room_ref`` (normally ``provider_room_ref``
        unchanged). Raise :class:`VideoProviderError` on a transport failure.

        Default ``NotImplementedError``, like the egress trio: a token-only
        backend stays valid, and the caller says once, at warning, that the
        cap is not in force on this deployment rather than discovering it from
        a screenshot with three faces in it.
        """
        raise NotImplementedError

    def delete_room(self, provider_room_ref: str) -> None:
        """Delete a media room, disconnecting whoever is in it.

        Called when a call has ended, inside the request that ended it, so an
        implementation gives up after a few seconds. A room that does not exist is
        a success. Raise :class:`VideoProviderError` on any other failure: the call
        sweep tries again.

        It revokes no token. A provider whose rooms are created by the first join
        gets the room back when somebody uses one.

        Default ``NotImplementedError``: the room then lives until its people
        leave, and the end of each call says so in the log.
        """
        raise NotImplementedError

    def mint_call_token(
        self,
        provider_room_ref: str,
        user_id,
        user_name: str,
        user_avatar: str = "",
        client_session_id: str | None = None,
        scope_key: str | None = None,
        *,
        ttl_seconds: int | None = None,
    ) -> str:
        """A join token for a 1:1 call — with the permissions written down.

        Same identity, name, avatar and ``scope_key`` contract as
        :meth:`mint_join_token`; everything said there applies here. Two
        things differ, and both are the reason this is a separate method
        rather than a kwarg on that one.

        **The grant is explicit.** ``mint_join_token`` asks for ``room_join``
        and lets the vendor's defaults decide the rest, which is a reasonable
        posture for a conference room whose product IS everything a
        participant can do. A call has a smaller, stateable answer —
        publish and subscribe media, and nothing else — and an implementation
        must state it rather than inherit it. In particular it must NOT grant
        data-channel publishing: messaging in a product that has a chat module
        belongs to the chat module, and a data channel is an unpersisted,
        unmoderated, un-erasable message store living inside a media session.
        Denying it in the grant is what makes that a property rather than a
        convention some future front-end code can quietly break.

        **The TTL is the caller's.** ``ttl_seconds`` overrides the provider's
        configured join TTL. Mind what a TTL means here: the token is
        presented AGAIN on every full reconnect and nothing re-mints it, so
        the TTL is a ceiling on reconnecting rather than a limit on the
        credential's blast radius. Short values produce calls that connect,
        run, and then cannot come back from a tunnel.

        Default ``NotImplementedError``: an out-of-tree provider stays valid,
        and the caller falls back to ``mint_join_token`` — saying, once, which
        of the two guarantees above it just lost.
        """
        raise NotImplementedError

    def client_url(self) -> str:
        """Where the BROWSER connects to reach this backend.

        Not where we connect. On a host-networked deployment the server talks
        to the media server at something like
        ``http://host.docker.internal:7880`` while the browser must be sent to
        ``wss://example.com/rtc`` — two addresses that were never
        distinguished here because until 0.11.0 no endpoint of this module
        ever told a client where to dial.

        Returns "" for a provider that has nothing to say, which is a valid
        answer for a host that serves the media address to its front by its
        own means. Raise nothing: a caller that cannot learn the URL still has
        a valid token, and a boot check is where an unconfigured deployment
        should find out.

        Since 0.11.2 the per-request :meth:`client_url_for` is what the call
        endpoints actually ask; this stays the answer for a mint with no
        request in hand, and the one an out-of-tree provider need implement.
        """
        raise NotImplementedError

    def client_url_for(self, request=None) -> str:
        """The browser-facing address for the request being answered.

        One image serving two brand hosts has two browser-facing addresses,
        and a process-wide constant hands half its users the other brand's —
        cookies, CSP and TLS name all crossing a boundary they were scoped
        to. So the question is asked per request.

        The default delegates to :meth:`client_url`, which is exactly right
        for a provider whose answer does not depend on who asked: an
        out-of-tree provider written against 0.11.0 keeps working unchanged
        and answers one address, as it did. Override when the address is a
        function of the host.
        """
        return self.client_url()

    # ── Room metadata ──────────────────────────────────────────────────

    def get_room_metadata(self, provider_room_ref: str) -> dict:
        """Read the room-level metadata blob every connected client sees.

        A parsed dict; ``{}`` both for "no metadata" and for a room the
        provider has not materialized yet (media rooms are typically lazy —
        an empty room does not exist). Raise :class:`VideoProviderError` only
        on a transport/protocol failure.
        """
        raise NotImplementedError

    def update_room_metadata(self, provider_room_ref: str, metadata: dict) -> bool:
        """Write the room-level metadata blob. Returns whether it landed."""
        raise NotImplementedError

    # ── Health ─────────────────────────────────────────────────────────

    def probe_reachable(self) -> bool:
        """Cheapest real call proving the backend answers us right now.

        For a health endpoint (``register_dependency_check``), not for request
        paths. It must exercise the same auth + network path the real calls
        use — a probe that only pings a port answers "reachable" for a
        deployment whose credentials are wrong — and it must not touch any
        room's state. Never raises: an unreachable backend is ``False``.
        """
        raise NotImplementedError

    # ── Recording egress (seam only in v0.1.0) ─────────────────────────

    def start_room_egress(self, provider_room_ref: str, storage_key: str) -> str:
        """Start a room-composite recording writing the media file to
        ``storage_key`` in the recordings object store. Returns the
        provider-side egress id. Raise :class:`VideoProviderError` on failure.
        """
        raise NotImplementedError

    def stop_room_egress(self, egress_id: str) -> None:
        """Stop an active egress. Stopping an already-finished egress must not
        raise (the goal — no active egress — is met either way)."""
        raise NotImplementedError

    def parse_webhook(self, body: bytes, auth_header: str) -> dict:
        """Verify + decode a provider webhook. Returns a normalized dict::

            {"event": str,
             "event_id": str | None,          # the provider's own event id
             "event_ts": datetime | None,     # the PROVIDER's clock, not ours
             "room": {"name": str, "sid": str} | None,
             "participant": {"identity": str, "user_id": str,
                             "connection_id": str, "name": str,
                             "joined_at": datetime | None,
                             "scope_key": str | None,
                             "kind": str | None,
                             "stated_user_id": str | None} | None,
             "egress_id": str | None,
             "status": str | None,
             "storage_key": str | None}

        The four egress keys came first and are unchanged; everything above
        them was added in 0.6.0. Until then this method collapsed EVERY event
        into those four, so ``participant_joined`` / ``participant_left`` /
        ``room_finished`` arrived, verified, and were dropped on the floor —
        the media server is the only witness of a departure that survives a
        client crash, and the normalizer was throwing it away. A provider
        answers with what the event actually carried and ``None`` for the
        rest; a caller reads the keys its handler needs.

        ``event_ts`` and ``participant["joined_at"]`` are **the provider's
        server timestamps**, timezone-aware, never the moment we received the
        POST: webhooks are retried, queued and reordered, so receipt time is a
        measure of our own delivery path and not of anybody's presence.

        ``participant`` carries the raw ``identity`` AND its decomposition,
        because the provider is the one that invented the convention in
        :meth:`mint_join_token` (see :func:`split_identity`). A caller that
        re-parses an identity string is a caller that has forked the provider.

        ``participant["scope_key"]`` is the echo of the grant's ``scope_key``
        (0.7.0), or ``None`` when the grant carried none. Same argument as the
        decomposition: only the provider knows where it stashed the value, so
        only the provider can hand it back.

        ``participant["kind"]`` tells a connection made with a join token
        (``standard``) and a person on a phone (``sip``) from the media server's own
        participants (``egress``, ``ingress``, ``agent``),
        and ``participant["stated_user_id"]`` is the user id read from the
        metadata (:func:`stated_user`). ``None``, or an absent key, means "not
        known": the ``webhook`` media boundary never removes a participant whose
        kind is not known.

        Raise :class:`VideoProviderError` if the signature is invalid or the
        body is malformed — the ingress endpoint turns that into a 400.
        """
        raise NotImplementedError

    def read_token(self, token: str) -> MediaGrant:
        """Verify a media token this provider minted and say what it grants.

        The opposite of :meth:`mint_join_token`, for the media admission check
        (:mod:`stapel_video.admission`). Signature, issuer and validity period
        are checked first; nothing in an unverified token is returned.

        Raise :class:`InvalidMediaToken` for a token that must be refused, and
        anything else when no verdict on it is possible (no key configured).

        Default ``NotImplementedError``: a provider that cannot read its tokens
        stays valid, and the admission endpoint answers 503.
        """
        raise NotImplementedError

    # ── Live roster ────────────────────────────────────────────────────

    def list_participants(self, provider_room_ref: str) -> list[dict] | None:
        """Who the media server says is connected to this room RIGHT NOW.

        Returns one dict per live connection in the same normalized shape
        ``parse_webhook`` puts under ``participant`` (``identity``,
        ``user_id``, ``connection_id``, ``name``, ``joined_at``), or ``None``
        when the room does not exist on the provider — media rooms are
        typically lazy, so "nobody is in there" and "no such room" are the
        same fact and ``None`` says it once. An empty list means the room
        exists and is empty.

        This is on the contract because a webhook stream is at-least-once and
        at-most-eventually: a dropped ``participant_left`` leaves a presence
        record open forever, and only a second, independent reading of the
        room can close it. The repair loop
        (``stapel_video.presence.sweep_open_spans``) is a fleet-level
        capability, so the reading it needs has to be a capability of the
        seam rather than a private method one vendor's class happens to have
        — a private one means the host reaches for the vendor SDK, which is
        how a provider layer gets forked (SWAP004).

        Default ``NotImplementedError``: a token-only backend stays valid and
        the sweeper reports that this provider cannot be reconciled, rather
        than pretending every open span is alive.
        """
        raise NotImplementedError


def split_identity(identity: str) -> tuple[str, str]:
    """Decompose a minted connection identity into ``(user_id, connection_id)``.

    The convention is ``{user_id}_{client_session_id}`` (see
    :meth:`VideoProvider.mint_join_token`): one person on a laptop and a phone
    is one ``user_id`` and two ``connection_id``s, which is exactly the
    granularity presence metering needs — time is unioned per user, but a
    connection is what joins and leaves.

    The separator is part of the split, and only the FIRST one counts: a
    ``client_session_id`` may itself contain underscores, a user id (a UUID)
    does not. An identity minted before the convention existed carries no
    separator at all; it is its own connection, which is what the bare
    equality arm of ``providers.livekit._mine`` already assumes.

    Lives on the base module rather than in the LiveKit class because the
    convention is declared by the ABC, and the ingest path decomposes
    identities that any provider minted.
    """
    identity = str(identity or "")
    user_id, sep, connection_id = identity.partition("_")
    if not sep:
        return identity, identity
    return user_id, connection_id
