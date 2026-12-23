"""The push — the half of ringing that reaches a phone with the screen off.

The socket in :mod:`stapel_video.calls.realtime` rings a browser that is open.
A push rings a phone that is in a pocket, and those are different problems
with different transports. Both fire; neither is a fallback for the other.

The send surface is ``stapel_core.notifications.request_notification`` — the
fleet's only one. It publishes ``notification.requested`` on the bus and
stapel-notifications' push channel fans it to the recipient's device tokens.
No import of stapel-notifications happens here, and none is possible: the
name is on the bus, the delivery is somebody else's process.

**The two types are the HOST's to register.** ``STAPEL_NOTIFICATIONS["TYPES"]``
is a settings dict, and a library cannot write into another module's
namespace. So this module names ``call.incoming`` / ``call.missed`` and the
deployment declares them; an unregistered type is logged and dropped by the
consumer, which is why the names are constants here and repeated in the
fleet's settings rather than being spelled twice by hand.

**The ring push skips a callee who is live, unless the host says otherwise.**
``realtime.is_live`` answers "is this person watching anything at all", and it
is a comm Function because only the process holding the socket knows. It counts
every device of the person together, so one open desktop tab silences the phone
as well. ``CALL_NOTIFY_WHEN_LIVE = True`` pushes on every ring instead and asks
nobody.

**A push cannot be withdrawn.** stapel-notifications has no cancel, so a ring
that ends early is followed by ``call.missed`` rather than taken back. Both
types carry ``call_id`` and ``expires_at``, which is what a client needs to
drop a ring that is over.

**Every uncertainty pushes.** No such Function in this deployment, no route to
it, an exception, a malformed answer — all of them fall through to the
unconditional push that was the behaviour before the oracle existed. The two
failure modes are not symmetric: a redundant banner next to a ringing overlay
is noise, and a suppressed push is a call that never reached a phone in a
pocket, which is the case this whole module exists for. ``call.missed`` is
never gated — by then the person demonstrably was not reachable.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: Notification type for a call that is ringing right now. The host registers
#: it in ``STAPEL_NOTIFICATIONS["TYPES"]``; an unregistered type is dropped by
#: the consumer with a log line, never delivered as a generic message.
TYPE_INCOMING = "call.incoming"

#: Notification type for a call that ended unanswered without the callee
#: refusing it: it rang out, or the caller gave up.
TYPE_MISSED = "call.missed"


def notify_incoming(call) -> bool:
    """Push "X is calling you" to the callee's devices, unless they are watching
    and ``CALL_NOTIFY_WHEN_LIVE`` is off.

    Returns whether a push was requested — False both for a suppressed one and
    for a send the bus refused. :func:`push_ring` tells the two apart.
    """
    return _push_wanted(call) and _request(TYPE_INCOMING, call)


def push_ring(call) -> bool:
    """:func:`notify_incoming`, answering whether the ring is taken care of:
    the bus took the push, or none was wanted.

    Presence may take its time to answer, so whether the call still rings is
    looked up after it.
    """
    from .models import Call, CallState

    if not _push_wanted(call):
        return True
    if not Call.objects.filter(
        pk=call.pk, state=CallState.RINGING, rung_at__isnull=True
    ).exists():
        return True
    return _request(TYPE_INCOMING, call)


def _push_wanted(call) -> bool:
    from ..conf import video_settings

    if not video_settings.CALL_NOTIFY_WHEN_LIVE and _callee_is_live(call):
        logger.debug(
            "video: call %s rings a live callee, skipping the push", call.id
        )
        return False
    return True


def notify_missed(call) -> bool:
    """Push "you missed a call from X" to the callee's devices."""
    return _request(TYPE_MISSED, call)


def _callee_is_live(call) -> bool:
    """Does the callee have a live realtime session right now?

    True only when the fleet's oracle says so in this many words. The Function
    may be absent (a deployment without stapel-realtime installed, or one
    whose transport has no route to it), it may raise, and it may answer
    something without a ``live`` key — each of those is *unknown*, and unknown
    pushes, because an unheard call costs more than a redundant banner.

    Reachability is checked before the call rather than caught after it: on
    the ``inprocess`` transport an unregistered name raises per ring, and a
    deployment that simply does not run presence should not pay an exception
    and a stack trace for every call it places.
    """
    from stapel_core.comm import call as comm_call
    from stapel_core.comm import function_unreachable_reason

    from ..conf import video_settings

    name = (video_settings.CALL_PRESENCE_FUNCTION or "").strip()
    if not name:
        return False
    reason = function_unreachable_reason(name)
    if reason:
        logger.debug("video: %s is unreachable (%s); pushing anyway", name, reason)
        return False
    try:
        answer = comm_call(name, {"user_id": str(call.callee_id)})
    except Exception:
        logger.warning(
            "video: %s did not answer for %s; pushing anyway",
            name,
            call.callee_id,
            exc_info=True,
        )
        return False
    return bool((answer or {}).get("live"))


def _request(notification_type: str, call) -> bool:
    from stapel_core.notifications import request_notification

    if call.callee_id is None:
        return False  # their account is gone
    # A ring may be asked for more than once (see services._ring).
    options = {"dedup_key": str(call.id)} if notification_type == TYPE_INCOMING else {}

    return bool(
        request_notification(
            notification_type,
            user_id=str(call.callee_id),
            variables=_variables(notification_type, call),
            **options,
        )
    )


def _variables(notification_type: str, call) -> dict:
    """What a template and a device get to know about the call.

    ``expires_at`` is the ring's own deadline on both types. Where the host
    set ``CALL_INCOMING_URL`` the ring also carries its link, twice:
    ``push_url`` is the name stapel-notifications turns into the device's
    ``data.url``, ``url`` is for templates. The outcome fields are on
    ``call.missed`` only.
    """
    from .services import ring_deadline

    variables = {
        "call_id": str(call.id),
        "caller_id": str(call.caller_id or ""),
        "caller_name": _caller_name(call),
        "thread_key": call.thread_key,
        "media": call.media,
        "expires_at": ring_deadline(call).isoformat(),
    }
    if notification_type == TYPE_INCOMING:
        url = incoming_url(call)
        if url:
            variables.update(push_url=url, url=url)
    else:
        variables.update(state=call.state, end_reason=call.end_reason)
    return variables


def incoming_url(call) -> str:
    """The incoming-call screen's address, from ``CALL_INCOMING_URL``.

    "" when the setting is empty or unusable: a push without a link still
    rings, a push that was never sent does not.
    """
    from urllib.parse import quote

    from ..conf import video_settings

    target = video_settings.CALL_INCOMING_URL
    if not target:
        return ""
    try:
        if callable(target):
            return str(target(call) or "")
        return str(target).format(
            call_id=quote(str(call.id), safe=""),
            caller_id=quote(str(call.caller_id or ""), safe=""),
            thread_key=quote(call.thread_key, safe=""),
            media=quote(call.media, safe=""),
        )
    except Exception:
        logger.exception("video: CALL_INCOMING_URL is not usable; pushing without a link")
        return ""


def _caller_name(call) -> str:
    """The caller's name as the recipient's phone should show it.

    Read the same duck-typed way ``stapel_video.services._display_name`` reads
    it — this library does not own the user model and will not grow a second
    opinion about where a name lives. An empty answer is fine: the
    notification template decides what to say when there is no name, and a
    template is where copy belongs.
    """
    from ..services import _display_name

    if call.caller_id is None:
        return ""
    try:
        return _display_name(call.caller)
    except Exception:  # pragma: no cover - a name is never worth a failed push
        return ""


__all__ = ["TYPE_INCOMING", "TYPE_MISSED", "incoming_url", "notify_incoming", "notify_missed", "push_ring"]
