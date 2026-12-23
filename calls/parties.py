"""One party of a call goes: an account erased, or merged into another.

A call belongs to two people. Erasing one of them takes their reference, their
device's session id and their client's key off the row and leaves the other
person's record of the call. A call neither party is left in is emptied, and
deleted as soon as its media room is (:func:`stapel_video.calls.media_room.let_go`).
"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.db.models.signals import pre_delete

from .media_room import let_go
from .models import LIVE_STATES, PARTY_COLUMNS, Call, CallEndReason, CallState


def end_live_calls(calls) -> None:
    """Hang up whatever in this queryset is live, and tell both parties."""
    from .services import _announce_ended, _terminate

    for call in calls.filter(state__in=LIVE_STATES):
        if _terminate(
            call, CallState.ENDED, CallEndReason.HANGUP, from_states=LIVE_STATES
        ):
            _announce_ended(call)


def forget_party(user_id) -> int:
    """Take an erased person out of their calls. Returns how many they were in.

    Live calls end first. What is left for the other party: that there was a
    call, in which conversation, when, how long and how it ended.
    """
    mine = Call.objects.filter(Q(caller_id=user_id) | Q(callee_id=user_id))
    ids = list(mine.values_list("pk", flat=True))
    end_live_calls(mine)
    for party, columns in PARTY_COLUMNS.items():
        Call.objects.filter(**{f"{party}_id": user_id}).update(
            **{name: None for name in (party, *columns)}
        )
    let_go(Call.objects.filter(pk__in=ids, caller__isnull=True, callee__isnull=True))
    return len(ids)


def forget_deleted_user(sender, instance, **kwargs) -> None:
    """``pre_delete`` of the user model: :func:`forget_party`, in the deletion's
    transaction. ``on_delete`` cannot end a call: Django also asks it for a
    deletion that is only previewed."""
    forget_party(instance.pk)


def watch_user_model(sender, **kwargs) -> None:
    """Connect :func:`forget_deleted_user` to *sender* if it is the user model, a
    proxy of it or a model derived from it.

    Django sends ``pre_delete`` with the class a row was loaded as. One receiver
    for every sender would do as well, and would take the fast path away from every
    bulk deletion in the host: Django loads the rows of a model that has listeners.
    """
    if issubclass(sender, get_user_model()._meta.concrete_model):
        pre_delete.connect(
            forget_deleted_user, sender=sender,
            dispatch_uid="stapel_video.forget_deleted_user",
        )


def carry_over(guest_id, survivor_id) -> int:
    """Move a merged-away guest's calls to the surviving account.

    Calls between the two go, as if both had left: they are one person now. One person has
    one live call, so the guest's ends if the survivor is in one. A
    ``client_call_id`` both accounts used stays with the survivor's call.
    """
    guests = Call.objects.filter(Q(caller_id=guest_id) | Q(callee_id=guest_id))
    survivors = Q(caller_id=survivor_id) | Q(callee_id=survivor_id)
    between = guests.filter(survivors)
    end_live_calls(between)
    let_go(Call.objects.filter(pk__in=list(between.values_list("pk", flat=True))))
    if Call.objects.filter(survivors, state__in=LIVE_STATES).exists():
        end_live_calls(guests)
    made = Call.objects.filter(caller_id=guest_id)
    used = Call.objects.filter(
        caller_id=survivor_id, client_call_id__isnull=False
    ).values_list("client_call_id", flat=True)
    made.filter(client_call_id__in=list(used)).update(client_call_id=None)
    return made.update(caller_id=survivor_id) + Call.objects.filter(
        callee_id=guest_id
    ).update(callee_id=survivor_id)


__all__ = [
    "carry_over",
    "end_live_calls",
    "forget_deleted_user",
    "forget_party",
    "watch_user_model",
]
