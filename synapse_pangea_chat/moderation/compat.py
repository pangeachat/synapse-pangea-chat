"""Synapse adapters the moderation module and its neighbours share, and the one
rule their fail-open handlers obey (`reraise_if_cancelled`).

`delete_user.py`, `export_user_data.py` and `backfill_l2.py` carry their own
copies of the first two adapters.
"""

from typing import Any, Callable, Optional, Tuple

from twisted.internet import defer


def background_process_args(
    homeserver: Any, desc: str, func: Callable[..., Any]
) -> Tuple[Any, ...]:
    """The leading arguments of `run_as_background_process`, in order.

    Leaving out the server name passes the coroutine function where the server
    name belongs and the first real argument where the callable belongs: a
    `TypeError` that a fail-open handler swallows.
    """
    return (desc, homeserver.hostname, func)


class _SecondsInterval(float):
    """A seconds value `Clock.call_later` accepts.

    Synapse takes a `Duration` there and calls `as_secs()` / `as_millis()` on
    it; this float carries both.
    """

    def as_secs(self) -> float:
        return float(self)

    def as_millis(self) -> int:
        return int(float(self) * 1000)


class _LoopingCallInterval(int):
    """The same idea for `Clock.looping_call`, which counts in milliseconds."""

    def as_secs(self) -> float:
        return int(self) / 1000

    def as_millis(self) -> int:
        return int(self)


def looping_call_interval(interval_seconds: float) -> _LoopingCallInterval:
    return _LoopingCallInterval(int(interval_seconds * 1000))


def register_shutdown_handler(
    homeserver: Any, shutdown_func: Callable[..., Any]
) -> None:
    """Ask the homeserver to call ``shutdown_func`` before the reactor stops.

    Synapse tracks the trigger so it is removed when the homeserver is torn
    down - which matters in tests, where several homeservers come and go in
    one process.

    What this does not give is a guarantee that the reactor WAITS for the
    handler: Synapse's wrapper launches the callback with `run_in_background`
    and returns `None`, so an async handler is fire-and-forget there. The
    drain is written to be correct under that - bounded, and counting what it
    abandons - rather than to depend on being awaited.
    """
    homeserver.register_async_shutdown_handler(
        phase="before",
        eventType="shutdown",
        shutdown_func=shutdown_func,
    )


def reraise_if_cancelled(
    error: BaseException, on_cancel: Optional[Callable[[], None]] = None
) -> None:
    """The one rule every fail-open handler in this module obeys.

    Tier 1 and Tier 2 both fail open by contract: a moderation failure must
    never block a send or kill a background process, so the handlers catch
    `Exception` rather than a list of expected types - an unmapped exception
    escaping into `run_as_background_process` is logged by Synapse in full,
    with whatever it was carrying.

    **But twisted's `CancelledError` is an `Exception`.** So every one of those
    handlers absorbs it by default, and a cancellation means the opposite of a
    moderation failure: somebody is stopping the coroutine, and the coroutine
    carrying on regardless is how a worker ends up running behind a Deferred
    that has already fired, with the pool growing by one every time the
    supervisor notices.

    Two review rounds found those handlers one site at a time. This is the rule
    in one place, named, so the next `except Exception` in this module is
    written with it - and `tests/test_moderation_concurrency.py` enumerates the
    sites and fails when one is added without it.

    Call it as the FIRST statement of every fail-open `except Exception`.
    """
    if not isinstance(error, defer.CancelledError):
        return
    if on_cancel is not None:
        # For the caller that still has something to record about the
        # cancellation on its way past - a drop counter, say. It runs here
        # rather than before the call so that this stays the FIRST statement
        # of every handler, which is what makes the rule checkable.
        on_cancel()
    raise error
