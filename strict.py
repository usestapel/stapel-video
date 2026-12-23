"""Asking a host-supplied callable a yes/no question.

The answer authorizes something (a ring, a seat in a call, a tenant's numbers),
so only a literal ``True`` is a yes. A coroutine from an ``async def``, an
instance from a class and a queryset are all truthy while saying nothing about
the person asking.
"""
from __future__ import annotations

import functools
import inspect
import logging

from rest_framework.exceptions import APIException

logger = logging.getLogger(__name__)


def allows(name: str, fn, *args, or_raise=None, **kwargs) -> bool:
    """Did ``fn(*args, **kwargs)`` answer a literal ``True``?

    Any other return value and any exception is a refusal, and is logged unless
    it is a literal ``False``. ``name`` is the setting, for that log line. An
    ``APIException`` passes through: it is how a host answers "could not find
    out" (503) rather than "no". With ``or_raise`` (such an exception class) that
    is also the answer to any other exception.
    """
    try:
        answer = fn(*args, **kwargs)
    except APIException:
        raise
    except Exception:
        logger.exception("video: %s raised; refusing", name)
        if or_raise is not None:
            raise or_raise()
        return False
    if answer is True:
        return True
    if answer is not False:
        logger.error(
            "video: %s answered %s, not a bool; refusing", name, type(answer).__name__
        )
        discard(answer)
    return False


def discard(answer) -> None:
    """Close a coroutine nobody will await, so it does not warn later."""
    if inspect.iscoroutine(answer):
        answer.close()


def why_never_true(fn) -> str | None:
    """Why this callable cannot answer a plain value, or None if it can.

    What a boot check can see: the shape of the callable. A function that
    returns the wrong thing is found by :func:`allows`.
    """
    from asgiref.sync import iscoroutinefunction

    if not callable(fn):
        return "is not callable"
    if inspect.isclass(fn):
        return "is a class, so calling it makes an instance"
    while isinstance(fn, functools.partial):
        fn = fn.func
    for target in (fn, getattr(type(fn), "__call__", None)):
        if iscoroutinefunction(target) or inspect.isasyncgenfunction(target):
            return "is an async function, so calling it only makes a coroutine"
        if inspect.isgeneratorfunction(target):
            return "is a generator function, so calling it only makes a generator"
    return None


__all__ = ["allows", "discard", "why_never_true"]
